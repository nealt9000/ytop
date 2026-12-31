"""New media for a file several playlists reference replaces that one file."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

import ytop.publish as publish
from factories import add_playlist, make_library
from test_cross_playlist_dedup import (
    _meta,
    _offer,
    _review,
    _video_at,
    two_playlists,  # noqa: F401 - fixture reuse
)
from test_download import fake_network, item  # noqa: F401 - fixture reuse
from ytop.config import Config
from ytop.layout import LibraryLayout
from ytop.publish import (
    publish_download,
    recover_rename_journal,
    replace_shared_media,
)
from ytop.yt import download as download_mod
from ytop.yt.metadata import read_json, write_json

OLD = "Mix/01 - First.webm"


def _stage(tmp_path: Path, name: str, data: bytes) -> Path:
    staged = tmp_path / "staging" / name
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(data)
    return staged


def _media_ref(layout: LibraryLayout, pid: str, vid: str) -> str:
    meta = read_json(layout.video_meta_dir(pid, vid) / "meta.json") or {}
    return meta["files"]["media"]


def _media_files(layout: LibraryLayout) -> list[Path]:
    return sorted(
        p for p in layout.media_root.rglob("*")
        if p.is_file() and p.suffix in (".webm", ".mp4")
    )


def _journals(layout: LibraryLayout) -> list[Path]:
    return sorted(layout.meta_root.glob(".ytopreplace-*.json"))


@pytest.fixture
def shared(tmp_path: Path) -> LibraryLayout:
    """PL1 owns ``Mix/01 - First.webm`` (with a subtitle); PL2 references it."""
    layout = make_library(tmp_path)
    add_playlist(layout, "PL1", "Mix", [("v1", "First")])
    add_playlist(layout, "PL2", "Road trip", [("v1", "First")], media=False)
    meta_path = layout.video_meta_dir("PL2", "v1") / "meta.json"
    meta = read_json(meta_path) or {}
    meta["files"] = {"media": OLD}
    write_json(meta_path, meta)
    (layout.media_root / "Mix" / "01 - First.en.srt").write_text("subs", "utf-8")
    return layout


def test_replace_repoints_every_ref_and_removes_old(shared, tmp_path):
    final = replace_shared_media(
        shared, "PL1", OLD, _stage(tmp_path, "new.mp4", b"new")
    )

    assert final == shared.media_root / "Mix" / "01 - First.mp4"
    assert final.read_bytes() == b"new"
    assert _media_ref(shared, "PL1", "v1") == "Mix/01 - First.mp4"
    assert _media_ref(shared, "PL2", "v1") == "Mix/01 - First.mp4"
    assert not (shared.media_root / OLD).exists()
    assert not (shared.media_root / "Mix" / "01 - First.en.srt").exists()
    assert _media_files(shared) == [final]
    assert _journals(shared) == []


def test_publish_download_on_shared_file_does_not_fork(shared, tmp_path):
    final = publish_download(
        shared, "PL2", "v1", _stage(tmp_path, "new.mp4", b"new")
    )

    assert final == shared.media_root / "Mix" / "01 - First.mp4"
    assert _media_files(shared) == [final]
    assert _media_ref(shared, "PL2", "v1") == _media_ref(shared, "PL1", "v1")


def test_owner_redownload_of_shared_file_does_not_fork(shared, tmp_path):
    final = publish_download(
        shared, "PL1", "v1", _stage(tmp_path, "new.webm", b"new")
    )

    assert final == shared.media_root / OLD
    assert final.read_bytes() == b"new"
    assert _media_files(shared) == [final]
    assert _media_ref(shared, "PL2", "v1") == OLD


def test_recovery_after_crash_before_ref_rewrite(shared, tmp_path, monkeypatch):
    real = publish._rewrite_refs
    calls = {"n": 0}

    def crash_once(layout, mapping):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("stick unplugged")
        return real(layout, mapping)

    monkeypatch.setattr(publish, "_rewrite_refs", crash_once)
    with pytest.raises(OSError):
        replace_shared_media(shared, "PL1", OLD, _stage(tmp_path, "n.mp4", b"new"))

    (journal,) = _journals(shared)
    new = (read_json(journal) or {})["new"]
    assert (shared.media_root / new).read_bytes() == b"new"
    assert _media_ref(shared, "PL2", "v1") == OLD

    recover_rename_journal(shared)

    assert _journals(shared) == []
    final = _media_ref(shared, "PL1", "v1")
    assert final == "Mix/01 - First.mp4"
    assert _media_ref(shared, "PL2", "v1") == final
    assert (shared.media_root / final).read_bytes() == b"new"
    assert not (shared.media_root / OLD).exists()
    assert not (shared.media_root / "Mix" / "01 - First.en.srt").exists()
    assert not (shared.cache_dir / "orphans").exists()


def test_recovery_when_new_never_landed(shared):
    journal = shared.meta_root / ".ytopreplace-0badf00d.json"
    write_json(journal, {
        "owner": "PL1", "old": OLD, "new": "Mix/.ytoppublish-0badf00d.mp4",
    })

    recover_rename_journal(shared)

    assert _journals(shared) == []
    assert (shared.media_root / OLD).exists()
    assert (shared.media_root / "Mix" / "01 - First.en.srt").exists()
    assert _media_ref(shared, "PL1", "v1") == OLD
    assert _media_ref(shared, "PL2", "v1") == OLD


def test_recovery_ignores_a_journal_pointing_outside_the_library(shared):
    journal = shared.meta_root / ".ytopreplace-0badf00d.json"
    write_json(journal, {"owner": "PL1", "old": OLD, "new": "../escape.mp4"})
    (shared.root / "escape.mp4").write_bytes(b"x")

    recover_rename_journal(shared)

    assert _journals(shared) == []
    assert _media_ref(shared, "PL2", "v1") == OLD
    assert (shared.media_root / OLD).exists()


def test_unshared_publish_unchanged(tmp_path):
    layout = make_library(tmp_path)
    add_playlist(layout, "PL1", "Mix", [("v1", "First")])
    add_playlist(layout, "PL2", "Road trip", [("v2", "Other")])

    final = publish_download(layout, "PL1", "v1", _stage(tmp_path, "n.mp4", b"new"))

    assert final == layout.media_root / "Mix" / "01 - First.mp4"
    assert _media_ref(layout, "PL1", "v1") == "Mix/01 - First.mp4"
    assert not (layout.media_root / OLD).exists()
    assert _media_ref(layout, "PL2", "v2") == "Road trip/01 - Other.webm"
    assert _journals(layout) == []


def _pending_replacement(layout: LibraryLayout) -> Path:
    """A replacement interrupted after its new file landed: refs still old."""
    new = "Mix/.ytoppublish-0badf00d.mp4"
    (layout.media_root / new).write_bytes(b"new")
    journal = layout.meta_root / ".ytopreplace-0badf00d.json"
    write_json(journal, {"owner": "PL1", "old": OLD, "new": new})
    return journal


def test_a_pending_replacement_is_finished_before_the_next_publish(
    shared, tmp_path
):
    add_playlist(shared, "PL3", "Other", [("v9", "Nine")], media=False)
    _pending_replacement(shared)

    publish_download(shared, "PL3", "v9", _stage(tmp_path, "nine.webm", b"9"))

    assert _journals(shared) == []
    assert not (shared.media_root / OLD).exists()
    assert _media_ref(shared, "PL1", "v1") == "Mix/01 - First.mp4"
    assert _media_ref(shared, "PL2", "v1") == "Mix/01 - First.mp4"
    assert _media_ref(shared, "PL3", "v9") == "Other/01 - Nine.webm"


def test_a_pending_replacement_is_finished_before_a_sync(shared):
    _pending_replacement(shared)

    publish.sync_playlist_files(shared, "PL2")

    assert _journals(shared) == []
    assert _media_ref(shared, "PL2", "v1") == "Mix/01 - First.mp4"


def test_a_copy_across_drives_cut_short_leaves_old_refs(
    shared, tmp_path, monkeypatch
):
    real_move = shutil.move
    calls = {"n": 0}

    def cut_short(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            Path(dst).write_bytes(b"ne")  # half a copy, then the stick goes
            raise OSError("stick unplugged")
        return real_move(src, dst)

    monkeypatch.setattr(publish, "_same_device", lambda a, b: False)
    monkeypatch.setattr(publish.shutil, "move", cut_short)
    with pytest.raises(OSError):
        replace_shared_media(shared, "PL1", OLD, _stage(tmp_path, "n.mp4", b"new"))

    assert _journals(shared) == []
    assert _media_ref(shared, "PL1", "v1") == OLD
    assert _media_ref(shared, "PL2", "v1") == OLD
    (part,) = (shared.media_root / "Mix").glob(".ytoppublish-*.part")

    recover_rename_journal(shared)

    assert not part.exists()
    assert [p.name for p in (shared.cache_dir / "orphans").iterdir()] == [part.name]
    assert (shared.media_root / OLD).read_bytes().startswith(b"v1")
    assert _media_ref(shared, "PL2", "v1") == OLD


def test_a_copy_across_drives_lands_complete(shared, tmp_path, monkeypatch):
    monkeypatch.setattr(publish, "_same_device", lambda a, b: False)

    final = replace_shared_media(
        shared, "PL1", OLD, _stage(tmp_path, "n.mp4", b"new")
    )

    assert final == shared.media_root / "Mix" / "01 - First.mp4"
    assert final.read_bytes() == b"new"
    assert list((shared.media_root / "Mix").glob(".ytoppublish-*")) == []


# -- which quality a shared upgrade is judged against --------------------------

TALL = {
    "format_id": "399", "vcodec": "av01.0.08M.08", "acodec": "none",
    "height": 1080, "width": 1920, "fps": 30, "ext": "webm",
}


def _destination_240_with_shared_480(tmp_path: Path, two_playlists):
    """PL1 stores vidS at 480p; PL2 has stored quality 240p and reviews vidS
    while YouTube also offers 1080p."""
    calls, state, extracted = two_playlists
    layout = make_library(tmp_path)
    state["pl"] = "PL1"
    state["items"] = [item(1, "vidS")]
    _offer(state, "vidS", _video_at(480))
    download_mod.fetch_playlist("PL1", Config(), library_root=layout.root)
    assert _meta(layout, "PL1", "vidS")["format"]["height"] == 480

    add_playlist(layout, "PL2", "List PL2", [])
    destination = layout.playlist_meta_dir("PL2") / "playlist.json"
    doc = read_json(destination)
    doc["options"] = {"quality": "240p"}
    write_json(destination, doc)

    calls.clear()
    extracted.clear()
    probe = _review(layout.root, state, "PL2", ["vidS"])
    _offer(state, "vidS", TALL)
    return layout, calls, extracted, probe


def _stored_quality(layout, playlist_id: str) -> str | None:
    doc = read_json(layout.playlist_meta_dir(playlist_id) / "playlist.json")
    return (doc.get("options") or {}).get("quality")


def test_shared_upgrade_uses_shared_policy_and_keeps_stored_quality(
    tmp_path: Path, two_playlists,
):
    layout, calls, _, probe = _destination_240_with_shared_480(
        tmp_path, two_playlists,
    )
    download_mod.download_probe(
        probe, Config(), library_root=layout.root,
        max_height=1080, shared_policy="1080p", upgrade_shared=True,
    )

    assert calls == ["vidS"]
    assert len(_media_files(layout)) == 1
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert owner["format"]["height"] == referrer["format"]["height"] == 1080
    assert _stored_quality(layout, "PL2") == "240p"


def test_shared_upgrade_without_shared_policy_uses_stored_quality(
    tmp_path: Path, two_playlists,
):
    layout, calls, _, probe = _destination_240_with_shared_480(
        tmp_path, two_playlists,
    )
    download_mod.download_probe(
        probe, Config(), library_root=layout.root,
        max_height=1080, upgrade_shared=True,
    )

    assert calls == []
    assert len(_media_files(layout)) == 1
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert owner["format"]["height"] == referrer["format"]["height"] == 480
    assert _stored_quality(layout, "PL2") == "240p"


def test_keep_shared_downloads_nothing_even_with_shared_policy(
    tmp_path: Path, two_playlists,
):
    layout, calls, _, probe = _destination_240_with_shared_480(
        tmp_path, two_playlists,
    )
    download_mod.download_probe(
        probe, Config(), library_root=layout.root,
        max_height=1080, shared_policy="1080p", upgrade_shared=False,
    )

    assert calls == []
    assert len(_media_files(layout)) == 1
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert owner["format"]["height"] == referrer["format"]["height"] == 480
    assert _stored_quality(layout, "PL2") == "240p"
