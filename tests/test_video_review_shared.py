"""The review page of a single video shows its shared or queued place."""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from factories import lib_root, library_set
from ytop.web import jobs as jobs_module
from ytop.web.app import create_app
from ytop.yt.formats import Selection
from ytop.yt.probe import ProbedItem, ProbeResult

_SHARED_480 = {
    "owner_title": "Road trip", "height": 480,
    "reasons": {"efficient": None, "480p": None, "720p": "480p",
                "1080p": "480p", "native": "480p"},
    "audio_reason": "standard audio",
}


def _fake_probe_video(video_id, config, *, playlist=None, on_item=None,
                      on_item_start=None, **kwargs):
    target = playlist or {"id": "un-grouped", "title": "Un-grouped"}
    item = ProbedItem(
        index=1, id=video_id,
        url=f"https://www.youtube.com/watch?v={video_id}",
        title="Solo Video", duration=30.0,
    )
    item.info = {
        "id": video_id, "title": "Solo Video", "duration": 30,
        "channel": "Solo Channel",
        "formats": [
            {"format_id": "v", "vcodec": "av01.0.00M.08", "acodec": "none",
             "height": 240, "width": 320, "fps": 15, "ext": "webm"},
            {"format_id": "a", "vcodec": "none", "acodec": "opus",
             "abr": 50, "language": "en", "ext": "webm"},
        ],
    }
    item.selection = Selection(
        video=item.info["formats"][0], audio=item.info["formats"][1]
    )
    if on_item_start:
        on_item_start(item)
    if on_item:
        on_item(item)
    return ProbeResult(url=item.url, playlist=target, items=[item])


@pytest.fixture
def client(tmp_path: Path):
    root = lib_root(tmp_path)
    client = TestClient(create_app(root, libraries=library_set(root)))
    yield client
    client.app.state.jobs.close()


def _ready_video_job(client: TestClient, monkeypatch, rows: list[dict],
                     **fields) -> str:
    monkeypatch.setattr(jobs_module, "probe_video", _fake_probe_video)
    job = client.app.state.jobs.create_video_probe("abc12345678")
    deadline = time.time() + 5
    ready = None
    while time.time() < deadline:
        ready = client.app.state.jobs.get(job.id)
        if ready is not None and ready.status == "ready":
            break
        time.sleep(0.02)
    assert ready is not None and ready.status == "ready"
    live = client.app.state.jobs._jobs[job.id]  # get() hands out a copy
    live.items = [
        {"index": n, "id": f"s{n}", "title": f"Song {n}", "duration": 60,
         "duration_label": "1:00", "error": None, "size": 0, "native_size": 0,
         "existing": False, "shared": None, "also_in": [],
         "queued_elsewhere": False, **row}
        for n, row in enumerate(rows, start=1)
    ]
    for name, value in fields.items():
        setattr(live, name, value)
    return job.id


def test_video_review_shared_row_shows_stick_text_and_choices(
    client: TestClient, monkeypatch,
):
    job_id = _ready_video_job(
        client, monkeypatch, [{"shared": _SHARED_480}],
    )
    page = client.get(f"/add/{job_id}").text
    assert "already on the stick · in Road trip · 480p" in page
    assert "Keep the copies on the stick" in page
    assert re.search(r'name="shared_quality" value="keep" checked', page)
    assert 'name="shared_quality" value="upgrade"' in page
    assert "Upgrade them" in page


def test_video_review_queued_elsewhere_shows_another_job_text(
    client: TestClient, monkeypatch,
):
    job_id = _ready_video_job(
        client, monkeypatch, [{"queued_elsewhere": True}],
    )
    page = client.get(f"/add/{job_id}").text
    assert "being downloaded by another job" in page
    assert "already on the stick" not in page


def test_video_review_without_shared_place_shows_the_format(
    client: TestClient, monkeypatch,
):
    job_id = _ready_video_job(
        client, monkeypatch,
        [{
            "height": 240, "video_codec": "av01", "fps": 15,
            "container": "webm", "audio_detail": "Opus 50k",
        }],
    )
    page = client.get(f"/add/{job_id}").text
    assert "240p av01 15fps · webm · Opus 50k" in page
    assert "already on the stick" not in page
    assert "being downloaded by another job" not in page
