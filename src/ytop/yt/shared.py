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
from ytop.publish import folder_owner, iter_video_metas
from ytop.yt.metadata import (
    find_media,
    media_of,
    read_json,
    video_directory,
    write_json,
)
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


class _Playlists:
    """``playlist.json`` documents, each read once, and which playlist's media
    folder is which."""

    def __init__(self, layout: LibraryLayout):
        self._layout = layout
        self._docs: dict[str, dict] = {}
        self.owner_by_folder: dict[str, str] = {}

    def get(self, pid: str) -> dict:
        if pid not in self._docs:
            doc = read_json(self._layout.playlist_meta_dir(pid) / "playlist.json") or {}
            self._docs[pid] = doc
            if doc.get("folder"):
                self.owner_by_folder.setdefault(str(doc["folder"]), pid)
        return self._docs[pid]


# video id -> media ref -> [(playlist_id, meta dir, meta)]
_Found = dict[str, dict[str, list[tuple[str, Path, dict]]]]


def _gather(
    layout: LibraryLayout, playlists: _Playlists, video_ids: list[str] | None = None
) -> _Found:
    """The entries whose media is on disk, by video id and media ref."""
    found: _Found = {}
    for pid, vid, meta_path, meta in iter_video_metas(layout, video_ids):
        playlists.get(pid)
        if video_ids is not None and vid not in video_ids:
            continue
        if media_of(layout, meta) is None:  # the meta in hand: no second read
            continue
        ref = meta["files"]["media"]
        found.setdefault(vid, {}).setdefault(ref, []).append((pid, meta_path.parent, meta))
    return found


def _shared_copy(
    vid: str,
    by_ref: dict[str, list[tuple[str, Path, dict]]],
    playlists: _Playlists,
    owner_of: Callable[[str], str | None],
) -> SharedCopy:
    chosen = None  # prefer a ref whose owner playlist references it
    for ref, entries in by_ref.items():
        owner = owner_of(ref)
        owned = next((e for e in entries if e[0] == owner), None)
        if owned is not None:
            chosen = (ref, entries, owner, owned)
            break
    if chosen is None:
        ref, entries = next(iter(by_ref.items()))
        owner = owner_of(ref) or entries[0][0]
        chosen = (ref, entries, owner, entries[0])
    ref, entries, owner, source = chosen
    doc = playlists.get(owner)
    options = doc.get("options") if isinstance(doc.get("options"), dict) else {}
    fmt = source[2].get("format")
    fmt = fmt if isinstance(fmt, dict) else {}
    height = fmt.get("height")
    quality = options.get("quality")
    audio_id = fmt.get("audio_id")
    return SharedCopy(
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
            (pid, str(playlists.get(pid).get("title") or pid))
            for pid, _, _ in entries
        ),
    )


class MediaIndex:
    def __init__(self, copies: dict[str, SharedCopy]):
        self._copies = copies

    @classmethod
    def build(cls, layout: LibraryLayout) -> "MediaIndex":
        playlists = _Playlists(layout)
        found = _gather(layout, playlists)

        def owner_of(ref: str) -> str | None:
            return playlists.owner_by_folder.get(_first_component(ref))

        return cls({
            vid: _shared_copy(vid, by_ref, playlists, owner_of)
            for vid, by_ref in found.items()
        })

    def refresh(self, layout: LibraryLayout, video_ids: list[str]) -> None:
        """Look ``video_ids`` up again on disk (their folders only, not the
        whole library) and update their entries in place."""
        if not video_ids:
            return
        playlists = _Playlists(layout)
        found = _gather(layout, playlists, video_ids)
        owners: dict[str, str | None] = {}

        def owner_of(ref: str) -> str | None:
            folder = _first_component(ref)
            if folder in playlists.owner_by_folder:
                return playlists.owner_by_folder[folder]
            if folder not in owners:  # a playlist without these videos
                owners[folder] = folder_owner(layout, ref)
            return owners[folder]

        for vid in video_ids:
            by_ref = found.get(vid)
            if by_ref:
                self._copies[vid] = _shared_copy(vid, by_ref, playlists, owner_of)
            else:
                self._copies.pop(vid, None)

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
# downloads, the count at which each video id was last touched, and the media
# index as of a given count.  A cached index is brought up to date by looking
# up again only the ids touched since, never by rescanning the library.
_GENERATIONS: dict[str, int] = {}
_TOUCHED: dict[str, dict[str, int]] = {}
_INDEXES: dict[str, tuple[int, MediaIndex]] = {}
_GENERATION_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()


def generation(root: Path) -> int:
    with _GENERATION_LOCK:
        return _GENERATIONS.get(_root_key(root), 0)


def bump(root: Path, video_id: str) -> None:
    """Note that ``video_id``'s media was published or a reference to it
    written in ``root``'s library, so it is looked up again."""
    key = _root_key(root)
    with _GENERATION_LOCK:
        count = _GENERATIONS.get(key, 0) + 1
        _GENERATIONS[key] = count
        _TOUCHED.setdefault(key, {})[video_id] = count


def touched_since(root: Path, video_id: str, since: int) -> bool:
    """Whether ``video_id`` was bumped after generation ``since``."""
    with _GENERATION_LOCK:
        return _TOUCHED.get(_root_key(root), {}).get(video_id, 0) > since


def fresh_index(layout: LibraryLayout) -> tuple[int, MediaIndex]:
    """A newly scanned index (cached for :func:`cached_index`) and the
    generation it was built at."""
    key = _root_key(layout.root)
    built_at = generation(layout.root)  # read first: a later bump is redone
    index = MediaIndex.build(layout)
    with _GENERATION_LOCK:
        current = _INDEXES.get(key)
        if current is None or current[0] <= built_at:
            _INDEXES[key] = (built_at, index)
    return built_at, index


def cached_index(layout: LibraryLayout) -> tuple[int, MediaIndex]:
    """The library's index: the cached one with the videos touched since it
    was made looked up again, or a full scan when there is none yet."""
    key = _root_key(layout.root)
    with _REFRESH_LOCK:
        with _GENERATION_LOCK:
            current = _INDEXES.get(key)
            now = _GENERATIONS.get(key, 0)
            if current is not None and current[0] == now:
                return current
            stale = None if current is None else [
                vid for vid, count in _TOUCHED.get(key, {}).items()
                if count > current[0]
            ]
        if current is None or stale is None:
            return fresh_index(layout)
        index = current[1]
        index.refresh(layout, stale)
        with _GENERATION_LOCK:
            if _INDEXES.get(key) is current:
                _INDEXES[key] = (now, index)
        return now, index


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
