"""A video in two YouTube playlists of one library is stored once.

These describe the wanted behaviour and are marked ``xfail(strict=True)``
while ytop still downloads a shared video once per playlist: each failure
documents the gap, and the markers come off with the fix.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from factories import make_library
from test_download import fake_network, item  # noqa: F401 - fixture reuse
from ytop.config import Config
from ytop.yt import download as download_mod

GAP = pytest.mark.xfail(
    strict=True, reason="YouTube playlist downloads do not reuse other playlists' media yet"
)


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


@GAP
def test_shared_video_is_not_downloaded_again(shared):
    _, _, _, calls, _ = shared
    assert calls == ["vidB"]


@GAP
def test_shared_video_is_not_read_from_youtube_again(shared):
    _, _, _, _, extracted = shared
    assert extracted == ["vidB"]


@GAP
def test_shared_video_is_stored_once(shared):
    layout, _, _, _, _ = shared
    names = [p.name for p in _media_files(layout.root)]
    assert len(names) == 3, names  # vidA, vidS, vidB


@GAP
def test_second_playlist_references_the_first_playlists_file(shared):
    _, first, second, _, _ = shared
    owner = json.loads((first.playlist_dir / "videos/vidS/meta.json").read_text())
    meta = json.loads((second.playlist_dir / "videos/vidS/meta.json").read_text())
    assert meta["files"]["media"] == owner["files"]["media"]


@GAP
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

