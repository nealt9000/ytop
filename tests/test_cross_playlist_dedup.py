"""A video in two YouTube playlists of one library is stored once."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from yt_dlp.utils import DownloadError

from factories import library_set, make_library
from test_download import fake_network, item  # noqa: F401 - fixture reuse
from ytop.config import Config
from ytop.layout import LibraryLayout
from ytop.web.library import Library
from ytop.yt import download as download_mod
from ytop.yt import shared as shared_mod
from ytop.yt.metadata import find_media


@pytest.fixture
def two_playlists(monkeypatch, fake_network):  # noqa: F811
    """The real probe over a faked listing whose playlist id is ``state["pl"]``,
    so two playlists can be added to one library."""
    from ytop.yt import probe as probe_mod

    calls, state = fake_network
    extracted: list[str] = []

    def listing(value, config, limit=None, cache_root=None):
        pl = state["pl"]
        entries = [{"id": i.id, "title": i.title, "duration": i.duration}
                   for i in state["items"]]
        return value, {"id": pl, "title": f"List {pl}", "channel": "Channel",
                       "entries": entries}

    def video(video_id, config, cache_root=None, **kwargs):
        extracted.append(video_id)
        return dict(next(i.info for i in state["items"] if i.id == video_id))

    monkeypatch.setattr(download_mod, "probe_playlist", probe_mod.probe_playlist)
    monkeypatch.setattr(probe_mod, "extract_playlist_info", listing)
    monkeypatch.setattr(probe_mod, "extract_video_info", video)
    monkeypatch.setattr(download_mod, "extract_video_info", video)
    return calls, state, extracted


def _add(root: Path, state: dict, pl: str, ids: list[str]):
    state["pl"] = pl
    state["items"] = [item(n, vid) for n, vid in enumerate(ids, 1)]
    return download_mod.fetch_playlist(pl, Config(), library_root=root)


def _media_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.webm") if p.is_file())


@pytest.fixture
def shared(tmp_path: Path, two_playlists):
    """PL1 = [vidA, vidS] downloaded; then PL2 = [vidS, vidB] added."""
    calls, state, extracted = two_playlists
    layout = make_library(tmp_path)
    first = _add(layout.root, state, "PL1", ["vidA", "vidS"])
    calls.clear()
    extracted.clear()
    second = _add(layout.root, state, "PL2", ["vidS", "vidB"])
    return layout, first, second, calls, extracted


def test_shared_video_lists_in_both_playlists(shared):
    """Already true today: each playlist lists the video in its YouTube order."""
    _, _, second, _, _ = shared
    doc = json.loads((second.playlist_dir / "playlist.json").read_text())
    assert [e["id"] for e in doc["entries"]] == ["vidS", "vidB"]


def test_shared_video_is_not_downloaded_again(shared):
    _, _, _, calls, _ = shared
    assert calls == ["vidB"]


def test_shared_video_is_not_read_from_youtube_again(shared):
    _, _, _, _, extracted = shared
    assert extracted == ["vidB"]


def test_shared_video_is_stored_once(shared):
    layout, _, _, _, _ = shared
    names = [p.name for p in _media_files(layout.root)]
    assert len(names) == 3, names  # vidA, vidS, vidB


def test_second_playlist_references_the_first_playlists_file(shared):
    _, first, second, _, _ = shared
    owner = json.loads((first.playlist_dir / "videos/vidS/meta.json").read_text())
    meta = json.loads((second.playlist_dir / "videos/vidS/meta.json").read_text())
    assert meta["files"]["media"] == owner["files"]["media"]


def test_review_counts_a_video_in_another_playlist_as_present(shared):
    layout, _, _, _, _ = shared
    have = download_mod.media_lookup(layout)
    assert have("PL3", "vidS")


def test_another_library_is_not_consulted(tmp_path: Path, two_playlists):
    """Scope is one library: a copy on another library is downloaded anew."""
    calls, state, _ = two_playlists
    one = make_library(tmp_path / "one").root
    two = make_library(tmp_path / "two").root
    _add(one, state, "PL1", ["vidS"])
    calls.clear()
    _add(two, state, "PL2", ["vidS"])
    assert calls == ["vidS"]



def _meta(layout, playlist_id: str, video_id: str) -> dict:
    return json.loads((layout.video_meta_dir(playlist_id, video_id) / "meta.json").read_text())


def _review(root: Path, state: dict, pl: str, ids: list[str]):
    """Probe a playlist the way the web review does (known media not read)."""
    state["pl"] = pl
    state["items"] = [item(n, vid) for n, vid in enumerate(ids, 1)]
    return download_mod.probe_playlist(
        pl, Config(), cache_root=root,
        have=download_mod.media_lookup(LibraryLayout(root)),
    )


def test_shared_copy_meta_has_this_playlists_index(shared):
    layout, _, _, _, _ = shared
    assert _meta(layout, "PL2", "vidS")["playlist"] == {
        "id": "PL2", "title": "List PL2", "index": 1,
    }


def test_owner_removed_after_review_downloads_instead(tmp_path: Path, two_playlists):
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    _add(layout.root, state, "PL1", ["vidA", "vidS"])
    calls.clear()
    probe = _review(layout.root, state, "PL2", ["vidS", "vidB"])
    shared_mod.annotate(probe.items, shared_mod.MediaIndex.build(layout), layout, "PL2")
    assert probe.items[0].shared_from is not None
    owner_file = find_media(layout, layout.video_meta_dir("PL1", "vidS"))
    owner_file.unlink()

    download_mod.download_probe(probe, Config(), library_root=layout.root)

    assert sorted(calls) == ["vidB", "vidS"]
    media = find_media(layout, layout.video_meta_dir("PL2", "vidS"))
    assert media is not None and media.is_file()


def test_duplicate_id_in_listing(tmp_path: Path, two_playlists):
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    _add(layout.root, state, "PL1", ["vidS"])
    calls.clear()

    second = _add(layout.root, state, "PL2", ["vidS", "vidS"])

    assert calls == []
    doc = json.loads((second.playlist_dir / "playlist.json").read_text())
    assert [e["id"] for e in doc["entries"]] == ["vidS"]
    assert [p.name for p in layout.video_meta_dir("PL2", "vidS").parent.iterdir()] == ["vidS"]
    assert len(_media_files(layout.root)) == 1


def test_remove_owner_youtube_playlist_hands_file_to_referrer(shared):
    layout, _, _, _, _ = shared
    owner_file = find_media(layout, layout.video_meta_dir("PL1", "vidS"))
    content = owner_file.read_bytes()

    assert Library(library_set(layout)).remove_playlist("PL1")

    media = find_media(layout, layout.video_meta_dir("PL2", "vidS"))
    assert media is not None and media.read_bytes() == content
    assert not owner_file.exists()
    assert len(_media_files(layout.root)) == 2  # vidS, vidB


def test_remove_referrer_keeps_owner_file(shared):
    layout, _, _, _, _ = shared
    owner_ref = _meta(layout, "PL1", "vidS")["files"]["media"]
    owner_file = find_media(layout, layout.video_meta_dir("PL1", "vidS"))

    assert Library(library_set(layout)).remove_playlist("PL2")

    assert owner_file.is_file()
    assert _meta(layout, "PL1", "vidS")["files"]["media"] == owner_ref


def _refresh_pl2(tmp_path: Path, two_playlists, refresh_shared: bool) -> None:
    calls, state, extracted = two_playlists
    layout = make_library(tmp_path)
    _add(layout.root, state, "PL1", ["vidA", "vidS"])
    calls.clear()
    extracted.clear()
    probe = _review(layout.root, state, "PL2", ["vidS", "vidB"])

    download_mod.download_probe(
        probe, Config(), library_root=layout.root,
        refresh_existing=True, refresh_shared=refresh_shared,
    )

    assert ("vidS" in extracted) is refresh_shared
    assert calls == ["vidB"]
    assert (_meta(layout, "PL2", "vidS")["files"]["media"]
            == _meta(layout, "PL1", "vidS")["files"]["media"])


def test_refresh_skip_shared_does_not_read_them(tmp_path: Path, two_playlists):
    _refresh_pl2(tmp_path, two_playlists, refresh_shared=False)


def test_refresh_all_reads_shared_without_downloading(tmp_path: Path, two_playlists):
    _refresh_pl2(tmp_path, two_playlists, refresh_shared=True)


def _run_two_jobs(tmp_path: Path, two_playlists, monkeypatch, *, fail_first: bool):
    """PL1 = [vidA, vidS] and PL2 = [vidS, vidB] run at once; PL1's download of
    vidS is held until PL2 reaches it (and then fails, with fail_first).
    Whether PL2 then blocks on the claim or finds it free, it must not
    download a copy PL1 published."""
    from ytop.yt import probe as probe_mod

    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    lists = {"PL1": ["vidA", "vidS"], "PL2": ["vidS", "vidB"]}
    state["items"] = [item(n, vid) for n, vid in enumerate(["vidA", "vidS", "vidB"], 1)]

    def listing(value, config, limit=None, cache_root=None):
        entries = [{"id": vid, "title": f"Video {vid}", "duration": 100}
                   for vid in lists[value]]
        return value, {"id": value, "title": f"List {value}", "channel": "Channel",
                       "entries": entries}

    monkeypatch.setattr(probe_mod, "extract_playlist_info", listing)

    in_flight = threading.Event()
    waiting = threading.Event()
    release = threading.Event()
    holder: list[int] = []

    def on_download(video_id, template):
        if video_id != "vidS":
            return
        if not holder:
            holder.append(threading.get_ident())
            in_flight.set()
            assert release.wait(10)
        if fail_first and holder[0] == threading.get_ident():
            raise RuntimeError("network down")

    state["on_download"] = on_download
    real_claim = shared_mod.claim

    def claim(root, video_id, **kwargs):
        if video_id == "vidS" and in_flight.is_set():
            waiting.set()
        return real_claim(root, video_id, **kwargs)

    monkeypatch.setattr(download_mod, "claim", claim)

    results: dict[str, object] = {}

    def job(pl: str) -> None:
        try:
            results[pl] = download_mod.fetch_playlist(pl, Config(), library_root=layout.root)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the asserts
            results[pl] = exc

    first = threading.Thread(target=job, args=("PL1",))
    first.start()
    assert in_flight.wait(10)
    second = threading.Thread(target=job, args=("PL2",))
    second.start()
    assert waiting.wait(10)
    release.set()
    first.join(20)
    second.join(20)
    assert not first.is_alive() and not second.is_alive()
    assert not isinstance(results["PL1"], BaseException), results["PL1"]
    assert not isinstance(results["PL2"], BaseException), results["PL2"]
    return layout, calls, results


def test_concurrent_jobs_download_shared_video_once(tmp_path, two_playlists, monkeypatch):
    layout, calls, _ = _run_two_jobs(tmp_path, two_playlists, monkeypatch, fail_first=False)

    assert calls.count("vidS") == 1
    assert (_meta(layout, "PL2", "vidS")["files"]["media"]
            == _meta(layout, "PL1", "vidS")["files"]["media"])


def test_failed_first_download_lets_waiter_download(tmp_path, two_playlists, monkeypatch):
    layout, calls, results = _run_two_jobs(
        tmp_path, two_playlists, monkeypatch, fail_first=True
    )

    assert calls.count("vidS") == 1
    statuses = {r.id: r.status for r in results["PL1"].items}
    assert statuses["vidS"] == "failed"
    media = find_media(layout, layout.video_meta_dir("PL2", "vidS"))
    assert media is not None and media.is_file()


def test_waiting_for_a_claim_can_be_cancelled(tmp_path: Path):
    from ytop.yt.probe import JobCancelled

    with shared_mod.claim(tmp_path, "vidS") as waited:
        assert waited is False
        with pytest.raises(JobCancelled):
            with shared_mod.claim(tmp_path, "vidS", cancel=lambda: True):
                pass
    with shared_mod.claim(tmp_path, "vidS") as waited:
        assert waited is False
    assert shared_mod._CLAIMS == {}


def test_copy_published_after_job_started_is_referenced(tmp_path: Path, two_playlists):
    """PL2's download has annotated its items when PL1 publishes vidS; PL2
    then reaches vidS without waiting on any claim."""
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    probe = _review(layout.root, state, "PL2", ["vidB", "vidS"])
    assert not any(i.existing for i in probe.items)

    def on_download(video_id, template):
        if video_id == "vidB" and not state.get("pl1_done"):
            state["pl1_done"] = True
            _add(layout.root, state, "PL1", ["vidS"])

    state["on_download"] = on_download
    download_mod.download_probe(probe, Config(), library_root=layout.root, jobs=1)

    assert sorted(calls) == ["vidB", "vidS"]
    assert (_meta(layout, "PL2", "vidS")["files"]["media"]
            == _meta(layout, "PL1", "vidS")["files"]["media"])


def test_owner_gone_when_writing_reference_downloads_instead(
    tmp_path: Path, two_playlists, monkeypatch
):
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    _add(layout.root, state, "PL1", ["vidS"])
    calls.clear()
    probe = _review(layout.root, state, "PL2", ["vidS"])
    real_annotate = download_mod.annotate
    owner_file = find_media(layout, layout.video_meta_dir("PL1", "vidS"))

    def annotate_then_lose_owner(items, *args, **kwargs):
        real_annotate(items, *args, **kwargs)
        if owner_file.exists():
            assert items[0].shared_from is not None
            owner_file.unlink()  # after download_probe looked, before the reference

    monkeypatch.setattr(download_mod, "annotate", annotate_then_lose_owner)
    reached: list[object] = []
    real_write = download_mod._write_reference

    def write_reference(*args, **kwargs):
        reached.append(real_write(*args, **kwargs))
        return reached[-1]

    monkeypatch.setattr(download_mod, "_write_reference", write_reference)

    download_mod.download_probe(probe, Config(), library_root=layout.root)

    assert reached and reached[0] is None
    assert calls == ["vidS"]
    media = find_media(layout, layout.video_meta_dir("PL2", "vidS"))
    assert media is not None and media.is_file()


# --- upgrades of shared files -------------------------------------------------

TALL = {"format_id": "399", "vcodec": "av01.0.08M.08", "acodec": "none",
        "height": 1080, "width": 1920, "fps": 30, "ext": "webm"}
RICH_AUDIO = {"format_id": "251", "vcodec": "none", "acodec": "opus",
              "abr": 160, "language": "en", "ext": "webm"}


def _offer(state: dict, video_id: str, *formats: dict) -> None:
    """YouTube now also offers ``formats`` for ``video_id``."""
    for entry in state["items"]:
        if entry.id == video_id:
            entry.info["formats"] = list(entry.info["formats"]) + list(formats)


def _upgrade_pl2(tmp_path: Path, two_playlists, *, upgrade_shared: bool,
                 offer: tuple[dict, ...] = (TALL,), preserve_audio: bool = False):
    """PL1 = [vidS] at 240p; PL2 = [vidS] is reviewed at 1080p, YouTube
    offering ``offer`` too, and downloaded with the given shared choice."""
    calls, state, extracted = two_playlists
    layout = make_library(tmp_path)
    _add(layout.root, state, "PL1", ["vidS"])
    before = _meta(layout, "PL1", "vidS")["files"]["media"]
    calls.clear()
    extracted.clear()
    probe = _review(layout.root, state, "PL2", ["vidS"])
    _offer(state, "vidS", *offer)
    download_mod.download_probe(
        probe, Config(), library_root=layout.root,
        quality="1080p", max_height=1080, preserve_audio=preserve_audio,
        upgrade_shared=upgrade_shared,
    )
    return layout, calls, extracted, before


def test_upgrade_shared_replaces_the_one_file(tmp_path: Path, two_playlists):
    layout, calls, _, before = _upgrade_pl2(tmp_path, two_playlists, upgrade_shared=True)

    assert calls == ["vidS"]
    assert len(_media_files(layout.root)) == 1
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert owner["format"]["height"] == 1080
    assert referrer["format"]["height"] == 1080
    # Each playlist keeps its own place in its details.
    assert owner["playlist"]["id"] == "PL1"
    assert referrer["playlist"]["id"] == "PL2"
    assert find_media(layout, layout.video_meta_dir("PL1", "vidS")).is_file()


def test_keep_shared_leaves_low_copy(tmp_path: Path, two_playlists):
    layout, calls, extracted, before = _upgrade_pl2(
        tmp_path, two_playlists, upgrade_shared=False
    )

    assert calls == [] and extracted == []
    assert _meta(layout, "PL1", "vidS")["files"]["media"] == before
    assert _meta(layout, "PL2", "vidS")["files"]["media"] == before
    assert _meta(layout, "PL1", "vidS")["format"]["height"] == 240


def test_upgrade_with_no_taller_offer_keeps_file(tmp_path: Path, two_playlists):
    layout, calls, _, before = _upgrade_pl2(
        tmp_path, two_playlists, upgrade_shared=True, offer=()
    )

    assert calls == []
    assert len(_media_files(layout.root)) == 1
    assert _meta(layout, "PL1", "vidS")["files"]["media"] == before
    assert _meta(layout, "PL2", "vidS")["files"]["media"] == before


def test_upgrade_job_on_referrer_does_not_fork(tmp_path: Path, two_playlists):
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    _add(layout.root, state, "PL1", ["vidS"])
    _add(layout.root, state, "PL2", ["vidS"])
    calls.clear()
    _offer(state, "vidS", TALL)

    download_mod.fetch_playlist(
        "PL2", Config(), library_root=layout.root, upgrade=True, max_height=1080
    )

    assert calls == ["vidS"]
    assert len(_media_files(layout.root)) == 1
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert owner["format"]["height"] == referrer["format"]["height"] == 1080


def test_standard_audio_upgrade(tmp_path: Path, two_playlists):
    layout, calls, _, _ = _upgrade_pl2(
        tmp_path, two_playlists, upgrade_shared=True, offer=(RICH_AUDIO,),
        preserve_audio=True,
    )

    assert calls == ["vidS"]
    assert len(_media_files(layout.root)) == 1
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert owner["format"]["audio_id"] == referrer["format"]["audio_id"] == "251"


EN_ORIGINAL = {"format_id": "249-0", "vcodec": "none", "acodec": "opus", "abr": 50,
               "language": "en", "format_note": "English original (default), low",
               "ext": "webm"}
ES_LOW = {"format_id": "249-1", "vcodec": "none", "acodec": "opus", "abr": 50,
          "language": "es", "format_note": "Spanish, low", "ext": "webm"}
ES_MEDIUM = {"format_id": "251-1", "vcodec": "none", "acodec": "opus", "abr": 160,
             "language": "es", "format_note": "Spanish, medium", "ext": "webm"}


def test_referrer_upgrade_keeps_alternate_audio_beside_owner(
    tmp_path: Path, two_playlists
):
    """A shared file's alternate audio lives only beside the owner's meta,
    whichever playlist fetched the new copy."""
    from ytop.web.library import _audio_home

    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    config = Config(audio_language="es")  # the English original + a Spanish track
    entry = item(1, "vidS")
    video_240 = entry.info["formats"][0]
    entry.info["formats"] = [video_240, EN_ORIGINAL, ES_LOW]
    state["items"] = [entry]
    state["pl"] = "PL1"
    download_mod.fetch_playlist("PL1", config, library_root=layout.root)
    state["pl"] = "PL2"
    download_mod.fetch_playlist("PL2", config, library_root=layout.root)
    owner_audio = layout.video_meta_dir("PL1", "vidS") / "audio"
    referrer_audio = layout.video_meta_dir("PL2", "vidS") / "audio"
    assert [p.name for p in owner_audio.iterdir()] == ["249-1.webm"]
    assert not referrer_audio.exists()

    entry.info["formats"] = [video_240, EN_ORIGINAL, ES_MEDIUM, TALL]
    download_mod.fetch_playlist(
        "PL2", config, library_root=layout.root, upgrade=True, max_height=1080
    )

    assert [p.name for p in owner_audio.iterdir()] == ["251-1.webm"]
    assert not referrer_audio.exists()
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    for pid, meta in (("PL1", owner), ("PL2", referrer)):
        vdir = layout.video_meta_dir(pid, "vidS")
        files = [t["file"] for t in meta["audio_tracks"] if t.get("file")]
        assert files == ["audio/251-1.webm"]
        assert (_audio_home(layout, vdir, meta) / files[0]).is_file()


def _es_shared(tmp_path: Path, two_playlists):
    """PL1 owns vidS (English original, Spanish track 249-1); PL2 references
    it.  Returns the layout, the config, the item and its 240p format."""
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    config = Config(audio_language="es")
    entry = item(1, "vidS")
    video_240 = entry.info["formats"][0]
    entry.info["formats"] = [video_240, EN_ORIGINAL, ES_LOW]
    state["items"] = [entry]
    for pl in ("PL1", "PL2"):
        state["pl"] = pl
        download_mod.fetch_playlist(pl, config, library_root=layout.root)
    return layout, config, entry, video_240


def _tracks_resolve(layout, pid: str) -> list[str]:
    from ytop.web.library import _audio_home

    vdir = layout.video_meta_dir(pid, "vidS")
    meta = _meta(layout, pid, "vidS")
    files = [t["file"] for t in meta["audio_tracks"] if t.get("file")]
    for name in files:
        assert (_audio_home(layout, vdir, meta) / name).is_file(), (pid, name)
    return files


def test_failed_referrer_upgrade_keeps_owner_tracks(tmp_path: Path, two_playlists):
    """The media fetch fails: the owner's tracks are not replaced, and every
    track any entry lists is still on disk."""
    layout, config, entry, video_240 = _es_shared(tmp_path, two_playlists)
    _, state, _ = two_playlists
    owner_before = _meta(layout, "PL1", "vidS")
    entry.info["formats"] = [video_240, EN_ORIGINAL, ES_MEDIUM, TALL]

    def fail_media(video_id, template):
        if "/audio/" not in template.replace("\\", "/"):
            raise RuntimeError("network down")

    state["on_download"] = fail_media
    result = download_mod.fetch_playlist(
        "PL2", config, library_root=layout.root, upgrade=True, max_height=1080
    )

    assert [r.status for r in result.items] == ["failed"]
    owner = _meta(layout, "PL1", "vidS")
    assert owner["files"]["media"] == owner_before["files"]["media"]
    assert (layout.video_meta_dir("PL1", "vidS") / "audio" / "249-1.webm").is_file()
    assert _tracks_resolve(layout, "PL1")  # every listed track is on disk
    assert _tracks_resolve(layout, "PL2")
    assert not (layout.video_meta_dir("PL2", "vidS") / "audio").exists()


def test_referrer_refresh_lists_added_tracks_everywhere(tmp_path: Path, two_playlists):
    layout, config, entry, video_240 = _es_shared(tmp_path, two_playlists)
    entry.info["formats"] = [video_240, EN_ORIGINAL, ES_MEDIUM]

    download_mod.fetch_playlist("PL2", config, library_root=layout.root,
                                refresh_existing=True)

    owner_audio = layout.video_meta_dir("PL1", "vidS") / "audio"
    assert sorted(p.name for p in owner_audio.iterdir()) == ["249-1.webm", "251-1.webm"]
    assert not (layout.video_meta_dir("PL2", "vidS") / "audio").exists()
    assert _tracks_resolve(layout, "PL1") == _tracks_resolve(layout, "PL2") == [
        "audio/251-1.webm"
    ]


def test_gather_audio_moves_a_referrers_tracks_to_the_owner(tmp_path: Path):
    owner, referrer = tmp_path / "owner", tmp_path / "referrer"
    owner.mkdir()
    (referrer / "audio").mkdir(parents=True)
    (referrer / "audio" / "249-1.webm").write_bytes(b"es")

    download_mod._gather_audio(referrer, owner)

    assert (owner / "audio" / "249-1.webm").read_bytes() == b"es"
    assert not (referrer / "audio").exists()


def test_gather_audio_merges_into_the_owners_tracks(tmp_path: Path):
    owner, referrer = tmp_path / "owner", tmp_path / "referrer"
    (owner / "audio").mkdir(parents=True)
    (owner / "audio" / "249-1.webm").write_bytes(b"owner es")
    (referrer / "audio").mkdir(parents=True)
    (referrer / "audio" / "249-1.webm").write_bytes(b"referrer es")
    (referrer / "audio" / "250-2.webm").write_bytes(b"fr")
    (referrer / "audio" / "251-3.webm.part").write_bytes(b"half")

    download_mod._gather_audio(referrer, owner)

    assert sorted(p.name for p in (owner / "audio").iterdir()) == [
        "249-1.webm", "250-2.webm",
    ]
    assert (owner / "audio" / "249-1.webm").read_bytes() == b"owner es"
    assert (owner / "audio" / "250-2.webm").read_bytes() == b"fr"
    assert not (referrer / "audio").exists()


# --- final-review fixes -------------------------------------------------------


def _audio_upgrade_at_low_tier(tmp_path: Path, two_playlists, *, still_tall: bool):
    """PL1 = [vidS] stored at 1080p with standard audio; PL2 = [vidS] is
    reviewed at 360p with high-quality audio and "Upgrade", YouTube now
    offering better audio (and 1080p only with ``still_tall``)."""
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    state["pl"] = "PL1"
    entry = item(1, "vidS")
    video_240, audio_low = entry.info["formats"]
    entry.info["formats"] = [video_240, audio_low, TALL]
    state["items"] = [entry]
    download_mod.fetch_playlist("PL1", Config(), library_root=layout.root)
    assert _meta(layout, "PL1", "vidS")["format"]["height"] == 1080
    before = _meta(layout, "PL1", "vidS")["files"]["media"]
    calls.clear()
    probe = _review(layout.root, state, "PL2", ["vidS"])
    state["items"][0].info["formats"] = (
        [video_240, audio_low, RICH_AUDIO] + ([TALL] if still_tall else [])
    )
    download_mod.download_probe(
        probe, Config(), library_root=layout.root,
        quality="360p", max_height=360, preserve_audio=True, upgrade_shared=True,
    )
    return layout, calls, before


def test_audio_upgrade_keeps_the_stored_height(tmp_path: Path, two_playlists):
    layout, calls, _ = _audio_upgrade_at_low_tier(tmp_path, two_playlists,
                                                  still_tall=True)

    assert calls == ["vidS"]
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert owner["format"]["height"] == referrer["format"]["height"] == 1080
    assert owner["format"]["audio_id"] == "251"


def test_audio_upgrade_without_the_stored_height_keeps_the_file(
    tmp_path: Path, two_playlists
):
    layout, calls, before = _audio_upgrade_at_low_tier(tmp_path, two_playlists,
                                                       still_tall=False)

    assert calls == []
    assert len(_media_files(layout.root)) == 1
    for pid in ("PL1", "PL2"):
        meta = _meta(layout, pid, "vidS")
        assert meta["files"]["media"] == before
        assert meta["format"]["height"] == 1080


def _video_at(height: int) -> dict:
    return {"format_id": f"v{height}", "vcodec": "av01.0.08M.08",
            "acodec": "none", "height": height, "width": height * 16 // 9,
            "fps": 30, "ext": "webm"}


def _audio_upgrade_retry(tmp_path, two_playlists, monkeypatch, retry_heights,
                         first_heights=(1080,)):
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    state["pl"] = "PL1"
    entry = item(1, "vidS")
    video_240, audio_low = entry.info["formats"]
    entry.info["formats"] = [video_240, audio_low, TALL]
    state["items"] = [entry]
    download_mod.fetch_playlist("PL1", Config(), library_root=layout.root)
    _add(layout.root, state, "PL2", ["vidS"])
    calls.clear()
    probe = _review(layout.root, state, "PL3", ["vidS"])
    state["items"][0].info["formats"] = [video_240, audio_low, RICH_AUDIO] + [
        _video_at(h) for h in first_heights
    ]
    failed: list[str] = []

    def fail_once(video_id, template):
        if not failed:
            failed.append(video_id)
            Path(template).parent.joinpath("video.webm.part").write_bytes(b"x")
            state["items"][0].info["formats"] = (
                [video_240, audio_low, RICH_AUDIO]
                + [_video_at(h) for h in retry_heights]
            )
            raise DownloadError("HTTP Error 403: Forbidden")

    state["on_download"] = fail_once
    monkeypatch.setattr(download_mod.time, "sleep", lambda s: None)
    owner_before = _meta(layout, "PL1", "vidS")
    referrer_before = _meta(layout, "PL2", "vidS")
    media = find_media(layout, layout.video_meta_dir("PL1", "vidS"))
    assert media is not None
    media_before = media.read_bytes()
    cap = max(first_heights) if max(first_heights) > 1080 else 360
    result = download_mod.download_probe(
        probe, Config(), library_root=layout.root,
        quality=f"{cap}p", max_height=cap, preserve_audio=True, upgrade_shared=True,
    )
    return (layout, calls, failed, result, media, media_before,
            owner_before, referrer_before)


@pytest.mark.parametrize(("retry_heights", "expected"), [
    ((720, 1080, 1440), 1080),
    ((720, 1440, 2160), 1440),  # the nearest taller one, not the native maximum
])
def test_audio_upgrade_retry_respects_stored_height_floor(
    tmp_path, two_playlists, monkeypatch, retry_heights, expected
):
    layout, calls, failed, result, *_ = _audio_upgrade_retry(
        tmp_path, two_playlists, monkeypatch, retry_heights
    )

    assert failed == ["vidS"]
    assert calls == ["vidS"]
    assert result.items[0].status == "downloaded"
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert _meta(layout, "PL3", "vidS")["files"]["media"] == owner["files"]["media"]
    assert owner["format"]["height"] == referrer["format"]["height"] == expected
    assert owner["format"]["audio_id"] == referrer["format"]["audio_id"] == "251"
    assert len(_media_files(layout.root)) == 1


@pytest.mark.parametrize("first_heights", [(1080,), (1440,)])
def test_audio_upgrade_retry_below_stored_height_keeps_file(
    tmp_path, two_playlists, monkeypatch, first_heights
):
    (layout, calls, failed, result, media, media_before, owner_before,
     referrer_before) = _audio_upgrade_retry(
        tmp_path, two_playlists, monkeypatch, (720,), first_heights
    )

    assert failed == ["vidS"]
    assert calls == []
    assert result.items[0].status == "skipped"
    assert result.items[0].error is None
    assert not layout.partial_dir("vidS").exists()
    assert media.read_bytes() == media_before
    assert _meta(layout, "PL1", "vidS") == owner_before
    assert _meta(layout, "PL2", "vidS") == referrer_before
    added = _meta(layout, "PL3", "vidS")
    assert added["files"]["media"] == owner_before["files"]["media"]
    assert added["format"] == owner_before["format"]
    assert len(_media_files(layout.root)) == 1


def test_adding_a_shared_playlist_scans_the_library_a_fixed_number_of_times(
    tmp_path: Path, two_playlists, monkeypatch
):
    """Each reference written must not make the next item rescan every
    meta.json on the (slow, FAT) stick."""
    _, state, _ = two_playlists
    layout = make_library(tmp_path)
    ids = [f"vid{n}" for n in range(8)]
    _add(layout.root, state, "PL1", ids)
    builds: list[int] = []
    real_build = shared_mod.MediaIndex.build.__func__

    def counting_build(cls, layout):
        builds.append(1)
        return real_build(cls, layout)

    monkeypatch.setattr(shared_mod.MediaIndex, "build", classmethod(counting_build))

    _add(layout.root, state, "PL2", ids)

    assert len(builds) <= 2, len(builds)  # the review's scan and the job's
    for vid in ids:
        assert (_meta(layout, "PL2", vid)["files"]["media"]
                == _meta(layout, "PL1", vid)["files"]["media"])


def test_index_build_reads_each_meta_once(tmp_path: Path, two_playlists, monkeypatch):
    from ytop import publish as publish_mod
    from ytop.yt import metadata as metadata_mod

    _, state, _ = two_playlists
    layout = make_library(tmp_path)
    _add(layout.root, state, "PL1", ["vidA", "vidS"])
    reads: list[str] = []
    for module in (publish_mod, metadata_mod, shared_mod):
        real = module.read_json

        def counting(path, _real=real):
            if Path(path).name == "meta.json":
                reads.append(str(path))
            return _real(path)

        monkeypatch.setattr(module, "read_json", counting)

    index = shared_mod.MediaIndex.build(layout)

    assert index.find("vidS") is not None
    assert sorted(reads) == sorted(set(reads)) and len(reads) == 2


def test_forced_fetch_without_alternates_lists_no_missing_tracks(
    tmp_path: Path, two_playlists
):
    """A forced fetch whose new selection keeps no alternate audio removes
    the old tracks: no entry may still list them."""
    layout, config, entry, _ = _es_shared(tmp_path, two_playlists)
    assert _tracks_resolve(layout, "PL1") == ["audio/249-1.webm"]
    entry.info["formats"] = [
        {"format_id": "18", "vcodec": "avc1.42001E", "acodec": "mp4a.40.2",
         "height": 360, "width": 640, "fps": 30, "ext": "mp4"},
    ]

    download_mod.fetch_playlist("PL2", config, library_root=layout.root, force=True)

    assert (_meta(layout, "PL1", "vidS")["files"]["media"]
            == _meta(layout, "PL2", "vidS")["files"]["media"])
    _tracks_resolve(layout, "PL1")
    _tracks_resolve(layout, "PL2")


def _video_only_upgrade_retry(tmp_path, two_playlists, monkeypatch, retry_heights,
                              first_heights=(720,)):
    """PL1 owns vidS at 240p and PL2 references it; a third playlist is
    reviewed at the first heights, the first download fails, and the retry
    offers ``retry_heights`` only."""
    calls, state, _ = two_playlists
    layout = make_library(tmp_path)
    state["pl"] = "PL1"
    entry = item(1, "vidS")
    video_240, audio_low = entry.info["formats"]
    state["items"] = [entry]
    download_mod.fetch_playlist("PL1", Config(), library_root=layout.root)
    _add(layout.root, state, "PL2", ["vidS"])
    calls.clear()
    probe = _review(layout.root, state, "PL3", ["vidS"])
    state["items"][0].info["formats"] = [video_240, audio_low] + [
        _video_at(h) for h in first_heights
    ]
    failed: list[str] = []

    def fail_once(video_id, template):
        if not failed:
            failed.append(video_id)
            state["items"][0].info["formats"] = [video_240, audio_low] + [
                _video_at(h) for h in retry_heights
            ]
            raise DownloadError("HTTP Error 403: Forbidden")

    state["on_download"] = fail_once
    monkeypatch.setattr(download_mod.time, "sleep", lambda s: None)
    owner_before = _meta(layout, "PL1", "vidS")
    referrer_before = _meta(layout, "PL2", "vidS")
    media = find_media(layout, layout.video_meta_dir("PL1", "vidS"))
    assert media is not None
    media_before = media.read_bytes()
    cap = max(first_heights)
    result = download_mod.download_probe(
        probe, Config(), library_root=layout.root,
        quality=f"{cap}p", max_height=cap, upgrade_shared=True,
    )
    return (layout, calls, failed, result, media, media_before,
            owner_before, referrer_before)


def test_video_only_shared_upgrade_retry_below_stored_keeps_file(
    tmp_path, two_playlists, monkeypatch
):
    (layout, calls, failed, result, media, media_before, owner_before,
     referrer_before) = _video_only_upgrade_retry(
        tmp_path, two_playlists, monkeypatch, (144,)
    )

    assert failed == ["vidS"]
    assert calls == []
    assert result.items[0].status == "skipped"
    assert result.items[0].error is None
    assert not layout.partial_dir("vidS").exists()
    assert media.read_bytes() == media_before
    assert _meta(layout, "PL1", "vidS") == owner_before
    assert _meta(layout, "PL2", "vidS") == referrer_before
    added = _meta(layout, "PL3", "vidS")
    assert added["files"]["media"] == owner_before["files"]["media"]
    assert added["format"] == owner_before["format"]
    assert len(_media_files(layout.root)) == 1


def test_video_only_shared_upgrade_retry_between_stored_and_first_downloads(
    tmp_path, two_playlists, monkeypatch
):
    (layout, calls, failed, result, media, media_before, owner_before,
     referrer_before) = _video_only_upgrade_retry(
        tmp_path, two_playlists, monkeypatch, (480,)
    )

    assert failed == ["vidS"]
    assert calls == ["vidS"]
    assert result.items[0].status == "downloaded"
    owner, referrer = _meta(layout, "PL1", "vidS"), _meta(layout, "PL2", "vidS")
    assert owner["files"]["media"] == referrer["files"]["media"]
    assert owner["format"]["height"] == referrer["format"]["height"] == 480
    assert _meta(layout, "PL3", "vidS")["format"]["height"] == 480
    assert len(_media_files(layout.root)) == 1
