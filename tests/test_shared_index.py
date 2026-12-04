"""The library-wide media index and the quality rule for reusing a copy."""

from __future__ import annotations

from pathlib import Path

import pytest

from factories import add_playlist, make_library
from ytop.layout import LibraryLayout
from ytop.yt.metadata import read_json, write_json
from ytop.yt.shared import MediaIndex, SharedCopy, below_choice, copy_video_meta

PL1 = "PLINDEX0000000000000000000000001"
PL2 = "PLINDEX0000000000000000000000002"


def _set_meta(layout: LibraryLayout, pid: str, vid: str, **fields) -> None:
    path = layout.video_meta_dir(pid, vid) / "meta.json"
    meta = read_json(path) or {}
    meta.update(fields)
    write_json(path, meta)


@pytest.fixture
def layout(tmp_path: Path) -> LibraryLayout:
    layout = make_library(tmp_path / "home", "Laptop")
    add_playlist(layout, PL1, "First", [("vidS", "Shared")])
    _set_meta(layout, PL1, "vidS", format={"height": 480, "audio_id": "140"})
    return layout


def test_index_finds_video_with_owner_and_height(layout: LibraryLayout):
    copy = MediaIndex.build(layout).find("vidS")

    assert copy is not None
    assert copy.owner_id == PL1
    assert copy.owner_title == "First"
    assert copy.height == 480
    assert copy.audio_id == "140"
    assert copy.playlists == ((PL1, "First"),)
    assert copy.source_dir == layout.video_meta_dir(PL1, "vidS")
    assert MediaIndex.build(layout).find("nope") is None


def test_index_lists_every_referencing_playlist(layout: LibraryLayout):
    add_playlist(layout, PL2, "Mix", [("vidS", "Shared")], media=False, folder="Mix")
    ref = read_json(layout.video_meta_dir(PL1, "vidS") / "meta.json")["files"]["media"]
    _set_meta(layout, PL2, "vidS", files={"media": ref})

    copy = MediaIndex.build(layout).find("vidS")

    assert copy is not None
    assert copy.owner_id == PL1
    assert sorted(copy.playlists) == [(PL1, "First"), (PL2, "Mix")]


def test_index_skips_missing_or_empty_media(layout: LibraryLayout):
    add_playlist(layout, PL2, "Empty", [("vidE", "Empty"), ("vidM", "Missing")])
    ref_e = read_json(layout.video_meta_dir(PL2, "vidE") / "meta.json")["files"]["media"]
    ref_m = read_json(layout.video_meta_dir(PL2, "vidM") / "meta.json")["files"]["media"]
    (layout.media_root / ref_e).write_bytes(b"")
    (layout.media_root / ref_m).unlink()

    index = MediaIndex.build(layout)

    assert index.find("vidE") is None
    assert index.find("vidM") is None
    assert index.find("vidS") is not None


def _copy(height, owner_quality=None, owner_preserve_audio=False) -> SharedCopy:
    return SharedCopy(
        video_id="v", relative_media="F/a.webm", owner_id="P", owner_title="T",
        source_dir=Path("."), height=height, audio_id=None,
        owner_quality=owner_quality, owner_preserve_audio=owner_preserve_audio,
        playlists=(("P", "T"),),
    )


@pytest.mark.parametrize(
    "copy, policy, preserve, expected",
    [
        (_copy(480), "1080p", False, "480p"),
        (_copy(1080), "1080p", False, None),
        (_copy(480), "efficient", False, None),
        (_copy(480), None, False, None),
        (_copy(2160, "1080p"), "native", False, "2160p"),
        (_copy(2160, "native"), "native", False, None),
        (_copy(720, None, False), "1080p", True, "720p, standard audio"),
        (_copy(1080), "efficient", True, "standard audio"),
        (_copy(1080, None, True), "efficient", True, None),
    ],
)
def test_below_choice_rules(copy, policy, preserve, expected):
    assert below_choice(copy, policy, preserve) == expected


def test_below_choice_unknown_height():
    assert below_choice(_copy(None), "720p", False) == "unknown height"
    assert below_choice(_copy(None, "1080p"), "native", False) == "unknown height"


def test_copy_video_meta_keeps_ref_and_sets_playlist(layout: LibraryLayout, tmp_path):
    source = layout.video_meta_dir(PL1, "vidS")
    (source / "audio").mkdir()
    (source / "audio" / "x.m4a").write_bytes(b"a")
    (source / "junk.part").write_bytes(b"p")
    before = read_json(source / "meta.json")["files"]["media"]
    dest = tmp_path / "dest"
    meta = copy_video_meta(
        source, dest, playlist_id=PL2, playlist_title="Second", index=3,
    )
    assert meta["files"]["media"] == before
    assert meta["playlist"] == {"id": PL2, "title": "Second", "index": 3}
    assert read_json(dest / "meta.json") == meta
    assert not (dest / "audio").exists()
    assert not (dest / "junk.part").exists()


def test_cached_index_looks_up_only_bumped_videos(layout: LibraryLayout, monkeypatch):
    from ytop.yt import shared

    _, first = shared.cached_index(layout)
    assert shared.cached_index(layout)[1] is first
    add_playlist(layout, PL2, "Second", [("vidN", "New"), ("vidO", "Other")])
    assert shared.cached_index(layout)[1].find("vidN") is None  # no bump yet

    monkeypatch.setattr(shared.MediaIndex, "build", None)  # no rescan from here
    before = shared.generation(layout.root)
    shared.bump(layout.root, "vidN")
    assert shared.generation(layout.root) == before + 1
    assert shared.touched_since(layout.root, "vidN", before)
    assert not shared.touched_since(layout.root, "vidO", before)
    generation, updated = shared.cached_index(layout)
    assert generation == before + 1
    assert updated is first
    assert updated.find("vidN") is not None
    assert updated.find("vidO") is None  # not bumped: not looked at
    assert updated.find("vidS") is not None

    # A bumped video whose media went is dropped.
    ref = read_json(layout.video_meta_dir(PL2, "vidN") / "meta.json")["files"]["media"]
    (layout.media_root / ref).unlink()
    shared.bump(layout.root, "vidN")
    assert shared.cached_index(layout)[1].find("vidN") is None
