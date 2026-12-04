"""New media for a file several playlists reference replaces that one file."""

from __future__ import annotations

from pathlib import Path

import pytest

import ytop.publish as publish
from factories import add_playlist, make_library
from ytop.layout import LibraryLayout
from ytop.publish import (
    publish_download,
    recover_rename_journal,
    replace_shared_media,
)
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
