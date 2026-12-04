"""Library-wide index of downloaded media, so a video already anywhere in the
library is reused instead of downloaded again."""

from __future__ import annotations

import re
import shutil
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ytop.layout import LibraryLayout
from ytop.publish import iter_video_metas
from ytop.yt.metadata import find_media, read_json, video_directory, write_json
from ytop.yt.probe import JobCancelled, ProbedItem

_TIER = re.compile(r"^(\d+)p$")


@dataclass(frozen=True)
class SharedCopy:
    video_id: str
    relative_media: str  # files.media ref
    owner_id: str  # playlist whose media folder holds the file
    owner_title: str
    source_dir: Path  # a meta dir referencing it (owner's if it has one)
    height: int | None  # meta["format"]["height"]
    audio_id: str | None  # meta["format"]["audio_id"]
    owner_quality: str | None  # owner playlist options["quality"]
    owner_preserve_audio: bool  # owner playlist options["preserve_audio"]
    playlists: tuple[tuple[str, str], ...]  # (playlist_id, title) of every ref


def _first_component(ref: str) -> str:
    return ref.replace("\\", "/").split("/", 1)[0]


class MediaIndex:
    def __init__(self, copies: dict[str, SharedCopy]):
        self._copies = copies

    @classmethod
    def build(cls, layout: LibraryLayout) -> "MediaIndex":
        playlists: dict[str, dict] = {}
        owner_by_folder: dict[str, str] = {}

        def playlist(pid: str) -> dict:
            if pid not in playlists:
                doc = read_json(layout.playlist_meta_dir(pid) / "playlist.json") or {}
                playlists[pid] = doc
                if doc.get("folder"):
                    owner_by_folder.setdefault(str(doc["folder"]), pid)
            return playlists[pid]

        # video id -> media ref -> [(playlist_id, meta dir, meta)]
        found: dict[str, dict[str, list[tuple[str, Path, dict]]]] = {}
        for pid, vid, meta_path, meta in iter_video_metas(layout):
            playlist(pid)
            video_dir = meta_path.parent
            if find_media(layout, video_dir) is None:
                continue
            ref = meta["files"]["media"]
            found.setdefault(vid, {}).setdefault(ref, []).append((pid, video_dir, meta))

        copies: dict[str, SharedCopy] = {}
        for vid, by_ref in found.items():
            chosen = None  # prefer a ref whose owner playlist references it
            for ref, entries in by_ref.items():
                owner = owner_by_folder.get(_first_component(ref))
                owned = next((e for e in entries if e[0] == owner), None)
                if owned is not None:
                    chosen = (ref, entries, owner, owned)
                    break
            if chosen is None:
                ref, entries = next(iter(by_ref.items()))
                owner = owner_by_folder.get(_first_component(ref)) or entries[0][0]
                chosen = (ref, entries, owner, entries[0])
            ref, entries, owner, source = chosen
            doc = playlist(owner)
            options = doc.get("options") if isinstance(doc.get("options"), dict) else {}
            fmt = source[2].get("format")
            fmt = fmt if isinstance(fmt, dict) else {}
            height = fmt.get("height")
            quality = options.get("quality")
            audio_id = fmt.get("audio_id")
            copies[vid] = SharedCopy(
                video_id=vid,
                relative_media=ref,
                owner_id=owner,
                owner_title=str(doc.get("title") or owner),
                source_dir=source[1],
                height=height if isinstance(height, int) else None,
                audio_id=str(audio_id) if audio_id else None,
                owner_quality=str(quality) if quality else None,
                owner_preserve_audio=bool(options.get("preserve_audio")),
                playlists=tuple(
                    (pid, str(playlist(pid).get("title") or pid))
                    for pid, _, _ in entries
                ),
            )
        return cls(copies)

    def find(self, video_id: str) -> SharedCopy | None:
        return self._copies.get(video_id)


def own_media(layout: LibraryLayout, playlist_id: str, video_id: str) -> Path | None:
    """The video's media in this playlist, or None (also for unusable ids)."""
    try:
        return find_media(layout, video_directory(layout, playlist_id, video_id))
    except (OSError, ValueError):
        return None


def _root_key(root: Path) -> str:
    return str(Path(root).expanduser().resolve())


# Per library: a count of media publishes and references written by
# downloads, and the media index built at a given count.  A cached index is
# reused until the count moves.
_GENERATIONS: dict[str, int] = {}
_INDEXES: dict[str, tuple[int, MediaIndex]] = {}
_GENERATION_LOCK = threading.Lock()


def generation(root: Path) -> int:
    with _GENERATION_LOCK:
        return _GENERATIONS.get(_root_key(root), 0)


def bump(root: Path) -> None:
    """Note that media was published or a reference written in ``root``'s
    library, so cached indexes are rebuilt."""
    key = _root_key(root)
    with _GENERATION_LOCK:
        _GENERATIONS[key] = _GENERATIONS.get(key, 0) + 1


def fresh_index(layout: LibraryLayout) -> tuple[int, MediaIndex]:
    """A newly scanned index (cached for :func:`cached_index`) and the
    generation it was built at."""
    key = _root_key(layout.root)
    built_at = generation(layout.root)  # read first: a later bump rebuilds
    index = MediaIndex.build(layout)
    with _GENERATION_LOCK:
        current = _INDEXES.get(key)
        if current is None or current[0] <= built_at:
            _INDEXES[key] = (built_at, index)
    return built_at, index


def cached_index(layout: LibraryLayout) -> tuple[int, MediaIndex]:
    """The library's index, rescanned only if media was published or a
    reference written since the cached one was built."""
    with _GENERATION_LOCK:
        key = _root_key(layout.root)
        current = _INDEXES.get(key)
        if current is not None and current[0] == _GENERATIONS.get(key, 0):
            return current
    return fresh_index(layout)


def annotate(
    items: list[ProbedItem],
    index: MediaIndex,
    layout: LibraryLayout,
    playlist_id: str,
    *,
    queued: frozenset[str] = frozenset(),
) -> None:
    """Mark each item's place in the library: ``shared_from`` when its media
    is only in other playlists, ``also_in`` naming the other playlists using
    its file, ``queued_elsewhere`` when another job will fetch it."""
    for item in items:
        copy = index.find(item.id)
        own = own_media(layout, playlist_id, item.id) is not None
        item.shared_from = copy if copy is not None and not own else None
        item.also_in = tuple(
            title for pid, title in copy.playlists if pid != playlist_id
        ) if copy is not None else ()
        item.queued_elsewhere = item.id in queued and copy is None and not own


# (resolved library root, video id) -> [lock, holders]: one download and
# publish of a video at a time per library, across jobs.
_CLAIMS: dict[tuple[str, str], list] = {}
_CLAIMS_LOCK = threading.Lock()


@contextmanager
def claim(
    root: Path,
    video_id: str,
    *,
    cancel: Callable[[], bool] | None = None,
) -> Iterator[bool]:
    """Hold ``video_id`` of the library at ``root`` while it is fetched and
    published; yields True when another job held it first (its result
    should then be looked for before fetching)."""
    key = (str(Path(root).expanduser().resolve()), video_id)
    with _CLAIMS_LOCK:
        entry = _CLAIMS.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    lock: threading.Lock = entry[0]
    try:
        waited = not lock.acquire(blocking=False)
        while waited and not lock.acquire(timeout=0.5):
            if cancel is not None and cancel():
                raise JobCancelled("cancelled by the user")
        try:
            yield waited
        finally:
            lock.release()
    finally:
        with _CLAIMS_LOCK:
            entry[1] -= 1
            if entry[1] == 0:
                _CLAIMS.pop(key, None)


def below_choice(copy: SharedCopy, policy: str | None, preserve_audio: bool) -> str | None:
    """Why ``copy`` falls short of the wanted quality, or ``None`` if it is fine."""
    reasons: list[str] = []
    shown = f"{copy.height}p" if copy.height is not None else "unknown height"
    tier = _TIER.match(policy or "")
    if tier:
        if copy.height is None or copy.height < int(tier.group(1)):
            reasons.append(shown)
    elif policy == "native" and copy.owner_quality != "native":
        reasons.append(shown)
    if preserve_audio and not copy.owner_preserve_audio:
        reasons.append("standard audio")
    return ", ".join(reasons) or None


def copy_video_meta(
    source_dir: Path,
    dest_dir: Path,
    *,
    playlist_id: str,
    playlist_title: str,
    index: int,
    share_audio: bool = True,
) -> dict:
    """Copy a video's meta folder and point its playlist at the destination.

    Partial files are skipped; with share_audio the alternate audio folder is
    skipped too (a reference uses the owner's). files.media is left as copied.
    """
    skip = ["*.part", "*.tmp"] + (["audio"] if share_audio else [])
    shutil.copytree(source_dir, dest_dir, ignore=shutil.ignore_patterns(*skip))
    meta = read_json(dest_dir / "meta.json") or {}
    meta["playlist"] = {
        "id": playlist_id,
        "title": playlist_title,
        "index": index,
    }
    write_json(dest_dir / "meta.json", meta)
    return meta
