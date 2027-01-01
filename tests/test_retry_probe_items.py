"""After an automatic yt-dlp update, a playlist video read again keeps
how it was read: ``_retry_probe_items`` copies the fresh read's
``signed_in`` and ``proxy`` onto the item."""

from __future__ import annotations

import threading
from pathlib import Path

from factories import lib_root
from ytop.config import Config
from ytop.web import jobs as jobs_module
from ytop.web.jobs import Job, JobManager
from ytop.yt.formats import Selection
from ytop.yt.probe import ProbedItem, ProbeResult

SIGNATURE = "ERROR: [youtube] abc12345678: Signature extraction failed: Some formats may be missing"
PROXY = "https://us1.example:89"


def video_item(video_id: str, index: int = 1) -> ProbedItem:
    item = ProbedItem(
        index=index,
        id=video_id,
        url=f"https://www.youtube.com/watch?v={video_id}",
        title="Solo Video",
        duration=30.0,
    )
    item.info = {
        "id": video_id, "title": "Solo Video", "duration": 30, "channel": "C",
        "formats": [
            {"format_id": "v", "vcodec": "av01.0.00M.08", "acodec": "none",
             "height": 240, "width": 320, "fps": 15, "ext": "webm"},
            {"format_id": "a", "vcodec": "none", "acodec": "opus",
             "abr": 50, "language": "en", "ext": "webm"},
        ],
    }
    item.selection = Selection(video=item.info["formats"][0], audio=item.info["formats"][1])
    return item


def broken_item(video_id: str, index: int = 1, **fields) -> ProbedItem:
    item = ProbedItem(
        index=index,
        id=video_id,
        url=f"https://www.youtube.com/watch?v={video_id}",
        title="Solo Video",
        duration=30.0,
        error=SIGNATURE,
        error_kind="youtube_changed",
        **fields,
    )
    return item


class FakeAuto:
    """The auto-updater, reduced to what ``_retry_probe_items`` uses."""

    available = True

    def __init__(self):
        self.fixed: list[list[str]] = []

    def fix(self, items, attempt, *, say, cancel=None):
        self.fixed.append([item.id for item in items])
        return [attempt(item) for item in items]


def retry(tmp_path: Path, monkeypatch, probe: ProbeResult, fresh):
    """Run ``_retry_probe_items`` once; the second read returns ``fresh``."""
    auto = FakeAuto()
    calls: list[str] = []

    def probe_video(video_id, config, *, index=1, **kwargs):
        calls.append(video_id)
        return ProbeResult(
            url=f"https://www.youtube.com/watch?v={video_id}",
            playlist={"id": "PL1"},
            items=[fresh],
        )

    monkeypatch.setattr(jobs_module, "probe_video", probe_video)
    manager = JobManager(lib_root(tmp_path), start_workers=False, autoupdate=auto)
    try:
        manager._retry_probe_items(
            "job1", Job(id="job1"), probe,
            Config(target_mb_per_hour=0), threading.Event(),
        )
    finally:
        manager.close()
    return auto, calls


def probe_of(*items: ProbedItem) -> ProbeResult:
    return ProbeResult(url="https://www.youtube.com/playlist?list=PL1",
                       playlist={"id": "PL1", "title": "List"}, items=list(items))


def test_retry_success_keeps_signed_in_and_proxy(tmp_path, monkeypatch):
    item = broken_item("abc12345678")
    fresh = video_item("abc12345678")
    fresh.signed_in = True
    fresh.proxy = PROXY
    auto, calls = retry(tmp_path, monkeypatch, probe_of(item), fresh)
    assert calls == ["abc12345678"] and auto.fixed == [["abc12345678"]]
    assert item.error is None
    assert item.info is fresh.info and item.selection is fresh.selection
    assert item.signed_in is True and item.proxy == PROXY


def test_retry_success_without_signin_or_proxy_clears_them(tmp_path, monkeypatch):
    item = broken_item("abc12345678", signed_in=True, proxy=PROXY)
    fresh = video_item("abc12345678")
    assert fresh.signed_in is False and fresh.proxy is None
    retry(tmp_path, monkeypatch, probe_of(item), fresh)
    assert item.error is None
    assert item.info is fresh.info and item.selection is fresh.selection
    assert item.signed_in is False and item.proxy is None


def test_retry_failure_takes_new_error_and_keeps_how_it_was_read(tmp_path, monkeypatch):
    item = broken_item("abc12345678", signed_in=True, proxy=PROXY, countries=["US"])
    fresh = ProbedItem(index=1, id="abc12345678", url="u",
                       error="Region-blocked: available in DE (no proxies set up)",
                       error_kind="region_blocked", countries=["DE"])
    retry(tmp_path, monkeypatch, probe_of(item), fresh)
    assert item.error == fresh.error
    assert item.error_kind == "region_blocked"
    assert item.countries == ["DE"]
    assert item.info is None and item.selection is None
    assert item.signed_in is True and item.proxy == PROXY


def test_retry_skips_items_that_are_not_fixable(tmp_path, monkeypatch):
    item = ProbedItem(index=1, id="abc12345678", url="u", error="Private video")
    auto, calls = retry(tmp_path, monkeypatch, probe_of(item), video_item("abc12345678"))
    assert calls == [] and auto.fixed == []
    assert item.error == "Private video" and item.info is None
