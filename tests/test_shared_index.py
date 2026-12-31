"""The library-wide media index and the quality rule for reusing a copy."""

from __future__ import annotations

from pathlib import Path

import pytest

from factories import add_playlist, library_set, make_library
from ytop.layout import LibraryLayout
from ytop.publish import iter_video_metas
from ytop.web.library import Library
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


def _record_playlist_reads(monkeypatch) -> list[Path]:
    from ytop import publish
    from ytop.yt import shared

    reads: list[Path] = []
    real = publish.read_json

    def spy(path, *args, **kwargs):
        if Path(path).name == "playlist.json":
            reads.append(Path(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(publish, "read_json", spy)
    monkeypatch.setattr(shared, "read_json", spy)
    return reads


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


def test_refresh_reads_only_touched_playlists_file(layout: LibraryLayout, monkeypatch):
    from ytop.yt import shared

    for index in range(10):
        add_playlist(
            layout,
            f"PLUNRELATED{index}",
            f"Unrelated {index}",
            [(f"vidU{index}", f"Unrelated {index}")],
        )
    reads = _record_playlist_reads(monkeypatch)
    _, _ = shared.cached_index(layout)
    reads.clear()

    _set_meta(layout, PL1, "vidS", format={"height": 720, "audio_id": "140"})
    shared.bump(layout.root, "vidS")
    monkeypatch.setattr(shared.MediaIndex, "build", None)
    _, updated = shared.cached_index(layout)

    assert set(reads) == {layout.playlist_meta_dir(PL1) / "playlist.json"}
    copy = updated.find("vidS")
    assert copy is not None
    assert copy.height == 720


def test_refresh_reads_renamed_playlist_title(layout: LibraryLayout, monkeypatch):
    from ytop.yt import shared

    _, first = shared.cached_index(layout)
    assert first.find("vidS").owner_title == "First"
    path = layout.playlist_meta_dir(PL1) / "playlist.json"
    doc = read_json(path) or {}
    doc["title"] = "Renamed"
    write_json(path, doc)

    shared.bump(layout.root, "vidS")
    monkeypatch.setattr(shared.MediaIndex, "build", None)
    _, updated = shared.cached_index(layout)

    copy = updated.find("vidS")
    assert copy is not None
    assert copy.owner_title == "Renamed"
    assert copy.playlists == ((PL1, "Renamed"),)


def test_refresh_keeps_owner_when_reference_is_in_another_folder(
    layout: LibraryLayout, monkeypatch
):
    from ytop.yt import shared

    add_playlist(layout, PL2, "Mix", [("vidS", "Shared")], media=False, folder="Mix")
    ref = read_json(layout.video_meta_dir(PL1, "vidS") / "meta.json")["files"]["media"]
    _set_meta(layout, PL2, "vidS", files={"media": ref})
    _, first = shared.cached_index(layout)
    assert first.find("vidS").owner_id == PL1

    shared.bump(layout.root, "vidS")
    monkeypatch.setattr(shared.MediaIndex, "build", None)
    _, updated = shared.cached_index(layout)

    copy = updated.find("vidS")
    assert copy is not None
    assert copy.owner_id == PL1
    assert sorted(copy.playlists) == sorted([(PL1, "First"), (PL2, "Mix")])


def test_iter_video_metas_without_playlist_file_uses_folder_name(
    layout: LibraryLayout,
):
    folder = layout.playlist_meta_dir("PLNOFILE")
    (folder / "videos" / "vidX").mkdir(parents=True)
    write_json(folder / "videos" / "vidX" / "meta.json", {"id": "vidX"})

    row = next(row for row in iter_video_metas(layout) if row[1] == "vidX")

    assert row[0] == "PLNOFILE"
    assert row[2] == folder / "videos" / "vidX" / "meta.json"
    assert row[3] == {"id": "vidX"}


def test_iter_video_metas_all_videos_in_sorted_order(layout: LibraryLayout):
    add_playlist(layout, PL2, "Second", [("vidB", "B"), ("vidA", "A")])
    add_playlist(layout, "PL0", "Zeroth", [("vidZ", "Z")])

    rows = [(pid, vid) for pid, vid, _, _ in iter_video_metas(layout)]

    assert rows == [
        ("PL0", "vidZ"),
        (PL1, "vidS"),
        (PL2, "vidA"),
        (PL2, "vidB"),
    ]


def test_iter_video_metas_missing_wanted_id_reads_no_playlist_file(
    layout: LibraryLayout, monkeypatch
):
    reads = _record_playlist_reads(monkeypatch)

    assert list(iter_video_metas(layout, ["vidMissing"])) == []
    assert reads == []


def test_create_playlist_bumps_new_references(layout: LibraryLayout, monkeypatch):
    from ytop.yt import shared

    library = Library(library_set(layout))
    _, first = shared.cached_index(layout)
    assert first.find("vidS").playlists == ((PL1, "First"),)

    monkeypatch.setattr(shared.MediaIndex, "build", None)  # no full rescan
    local_id = library.create_playlist("Mix", [(PL1, "vidS")])
    assert local_id is not None

    copy = shared.cached_index(layout)[1].find("vidS")
    assert copy is not None
    assert copy.owner_id == PL1
    assert sorted(copy.playlists) == sorted([(PL1, "First"), (local_id, "Mix")])


def test_remove_reference_playlist_bumps_its_videos(
    layout: LibraryLayout, monkeypatch
):
    from ytop.yt import shared

    library = Library(library_set(layout))
    local_id = library.create_playlist("Mix", [(PL1, "vidS")])
    assert local_id is not None
    _, cached = shared.cached_index(layout)
    assert sorted(cached.find("vidS").playlists) == sorted(
        [(PL1, "First"), (local_id, "Mix")]
    )

    monkeypatch.setattr(shared.MediaIndex, "build", None)
    assert library.remove_playlist(local_id)

    copy = shared.cached_index(layout)[1].find("vidS")
    assert copy is not None
    assert copy.owner_id == PL1
    assert copy.playlists == ((PL1, "First"),)


def test_remove_owner_playlist_bumps_transferred_media(
    layout: LibraryLayout, monkeypatch
):
    from ytop.yt import shared

    library = Library(library_set(layout))
    local_id = library.create_playlist("Mix", [(PL1, "vidS")])
    assert local_id is not None
    _, cached = shared.cached_index(layout)
    old_ref = cached.find("vidS").relative_media

    monkeypatch.setattr(shared.MediaIndex, "build", None)
    assert library.remove_playlist(PL1)

    copy = shared.cached_index(layout)[1].find("vidS")
    assert copy is not None
    assert copy.owner_id == local_id
    assert copy.owner_title == "Mix"
    assert copy.relative_media != old_ref
    assert (layout.media_root / copy.relative_media).is_file()
    assert copy.playlists == ((local_id, "Mix"),)


def test_remove_owner_video_bumps_transferred_media(
    layout: LibraryLayout, monkeypatch
):
    from ytop.yt import shared

    library = Library(library_set(layout))
    local_id = library.create_playlist("Mix", [(PL1, "vidS")])
    assert local_id is not None
    _, cached = shared.cached_index(layout)
    old_ref = cached.find("vidS").relative_media

    monkeypatch.setattr(shared.MediaIndex, "build", None)
    assert library.remove_video(PL1, "vidS")

    copy = shared.cached_index(layout)[1].find("vidS")
    assert copy is not None
    assert copy.owner_id == local_id
    assert copy.relative_media != old_ref
    assert copy.playlists == ((local_id, "Mix"),)


def test_reorder_video_bumps_renamed_media(tmp_path: Path, monkeypatch):
    from ytop.yt import shared

    layout = make_library(tmp_path / "home", "Laptop")
    add_playlist(
        layout, PL1, "First", [("vidA", "Video A"), ("vidB", "Video B")]
    )
    _, cached = shared.cached_index(layout)
    before = {
        vid: cached.find(vid).relative_media for vid in ("vidA", "vidB")
    }

    monkeypatch.setattr(shared.MediaIndex, "build", None)
    assert Library(library_set(layout)).reorder_video(PL1, "vidB", "up")

    updated = shared.cached_index(layout)[1]
    for vid in ("vidA", "vidB"):
        meta = read_json(layout.video_meta_dir(PL1, vid) / "meta.json")
        copy = updated.find(vid)
        assert copy is not None
        assert copy.relative_media == meta["files"]["media"]
        assert copy.relative_media != before[vid]


def _two_libraries(tmp_path: Path):
    """PL1 = [vidS] on the default library, another library holding nothing."""
    from ytop.layout import init_library
    from ytop.libraries import LibrarySet

    home = make_library(tmp_path / "home", "Laptop")
    add_playlist(home, PL1, "First", [("vidS", "Shared")])
    usb_root = tmp_path / "usb" / "YTOP"
    init_library(usb_root, "Blue stick")
    libs = LibrarySet(home.root, detect=False)
    return home, LibraryLayout(usb_root), Library(libs), libs.add_folder(usb_root, "Blue stick")


def _cached_owner(layout: LibraryLayout, monkeypatch, video_id: str = "vidS"):
    """The cached index's owner of ``video_id``, without a full rescan."""
    from ytop.yt import shared

    with monkeypatch.context() as patch:
        patch.setattr(shared.MediaIndex, "build", None)
        copy = shared.cached_index(layout)[1].find(video_id)
    return None if copy is None else copy.owner_id


@pytest.mark.parametrize("same_device", [True, False])
def test_move_bumps_source_and_destination(
    tmp_path: Path, monkeypatch, same_device: bool,
):
    from ytop.web import fsops
    from ytop.yt import shared

    monkeypatch.setattr(fsops, "_same_device", lambda first, second: same_device)
    home, usb, library, usb_ref = _two_libraries(tmp_path)
    assert shared.cached_index(home)[1].find("vidS") is not None
    assert shared.cached_index(usb)[1].find("vidS") is None

    fsops.move_playlist(library, PL1, usb_ref.id, lambda update: None)

    assert _cached_owner(home, monkeypatch) is None
    assert _cached_owner(usb, monkeypatch) == PL1


@pytest.mark.parametrize(
    ("same_device", "broken"),
    [(True, "_place_staged"), (True, "sync_playlist_files"),
     (False, "sync_playlist_files")],
)
def test_move_that_fails_to_finish_still_bumps(
    tmp_path: Path, monkeypatch, same_device: bool, broken: str,
):
    from ytop.web import fsops
    from ytop.yt import shared

    def fail(*args):
        raise OSError("stick yanked")

    monkeypatch.setattr(fsops, "_same_device", lambda first, second: same_device)
    home, usb, library, usb_ref = _two_libraries(tmp_path)
    assert shared.cached_index(home)[1].find("vidS") is not None
    assert shared.cached_index(usb)[1].find("vidS") is None
    monkeypatch.setattr(fsops, broken, fail)

    with pytest.raises(fsops.PublishedError):
        fsops.move_playlist(library, PL1, usb_ref.id, lambda update: None)

    if same_device:
        assert _cached_owner(home, monkeypatch) is None
    if broken == "sync_playlist_files":
        assert _cached_owner(usb, monkeypatch) == PL1


def test_create_from_another_library_bumps_when_an_import_fails(
    tmp_path: Path, monkeypatch,
):
    """The playlist is already live when its copied media is published."""
    from ytop.web import library as library_mod
    from ytop.yt import shared

    home, usb, library, usb_ref = _two_libraries(tmp_path)
    add_playlist(usb, "PL2", "Second", [("vidL", "Local")])
    assert shared.cached_index(usb)[1].find("vidL") is not None

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(library_mod, "publish_download", fail)
    with pytest.raises(OSError, match="disk full"):
        library.create_playlist(
            "Mix", [("PL2", "vidL"), (PL1, "vidS")], usb_ref.id
        )

    monkeypatch.setattr(shared.MediaIndex, "build", None)
    copy = shared.cached_index(usb)[1].find("vidL")
    assert "Mix" in [title for _, title in copy.playlists]


def test_removal_that_fails_part_way_still_bumps(
    layout: LibraryLayout, monkeypatch
):
    from ytop.web import library as library_mod
    from ytop.yt import shared

    library = Library(library_set(layout))
    assert shared.cached_index(layout)[1].find("vidS") is not None
    real = library_mod.shutil.rmtree

    def delete_then_fail(path, *args, **kwargs):
        real(path, *args, **kwargs)
        raise OSError("stick yanked")

    with monkeypatch.context() as patch:
        patch.setattr(library_mod.shutil, "rmtree", delete_then_fail)
        with pytest.raises(OSError):
            library.remove_video(PL1, "vidS")

    assert _cached_owner(layout, monkeypatch) is None


@pytest.mark.parametrize("crash", ["media renamed", "meta renamed"])
def test_reconciled_move_bumps_the_source(
    tmp_path: Path, monkeypatch, crash: str,
):
    """A stick seen again in the same process, with a cached index from during
    (media renamed back) or before (meta renamed) the interrupted move."""
    import os

    from ytop.web import fsops
    from ytop.yt import shared

    monkeypatch.setattr(fsops, "_same_device", lambda first, second: True)
    home, usb, library, usb_ref = _two_libraries(tmp_path)
    assert shared.cached_index(home)[1].find("vidS") is not None
    source = home.playlist_meta_dir(PL1)
    target = usb.playlist_meta_dir(PL1)
    staged: list[Path] = []
    rename = os.rename

    def power_cut(src, dst):
        if crash == "media renamed" and Path(src) == source:
            raise SystemExit("power cut")
        rename(src, dst)
        if crash == "meta renamed" and Path(src) == source:
            raise SystemExit("power cut")

    write = fsops._write_journal

    def record(spec):
        staged.append(spec.staging)
        write(spec)

    with monkeypatch.context() as patch:
        patch.setattr(fsops, "_write_journal", record)
        patch.setattr(os, "rename", power_cut)
        with pytest.raises(SystemExit):
            fsops.move_playlist(library, PL1, usb_ref.id, lambda update: None)
    if crash == "media renamed":
        shared.bump(home.root, "vidS")  # looked up during the half move
        shared.cached_index(home)

    fsops.reconcile_move(source=source, target=target, staging=staged[0])

    assert _cached_owner(home, monkeypatch) == (
        PL1 if crash == "media renamed" else None
    )
