"""Quiet-flush reflushes (#74) and a hanging flush must not block idle exit (#75).

The clock is a list the test moves; ``idle_check_s`` is tiny, so no test
waits in real time for more than a fraction of a second.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from factories import add_playlist, library_set, make_library
from ytop.web import app as app_module
from ytop.web.app import create_app
from ytop.web.jobs import Job

HOME_PLAYLIST = "PLHOME000000000000000000000000001"


def _app(tmp_path: Path, **kwargs):
    home = make_library(tmp_path / "home", "Laptop")
    add_playlist(home, HOME_PLAYLIST, "Laptop shows", [("vid1", "Video One")])
    libs = library_set(home)
    app = create_app(home.root, libraries=libs, **kwargs)
    app.state.server = SimpleNamespace(should_exit=False)
    return app, home, libs


def _add_job(app, library_id: str, status: str = "running") -> Job:
    job = Job(id=f"job-{status}-{library_id[:6]}", status=status,
              library_id=library_id, kind="playlist", playlist_id="PLX")
    manager = app.state.jobs
    with manager._lock:
        manager._jobs[job.id] = job
    return job


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _portable(tmp_path, monkeypatch, now, **kwargs):
    syncs: list[bool] = []
    monkeypatch.setattr(app_module, "_sync_filesystems", lambda: syncs.append(True))
    kwargs.setdefault("idle_timeout_s", 10_800.0)
    kwargs.setdefault("closed_grace_s", 90.0)
    kwargs.setdefault("quiet_flush_s", 10.0)
    kwargs.setdefault("quiet_reflush_s", 20.0)
    app, _home, libs = _app(
        tmp_path, portable=True, clock=lambda: now[0], idle_check_s=0.01, **kwargs,
    )
    return app, libs, syncs


def test_quiet_flush_reflushes_while_still_quiet(tmp_path, monkeypatch):
    assert app_module.QUIET_REFLUSH_S == 600.0
    now = [0.0]
    app, _libs, _syncs = _portable(tmp_path, monkeypatch, now)
    with TestClient(app) as client:
        client.post("/api/heartbeat")
        now[0] = 11.0  # quiet for quiet_flush_s: first flush
        assert _wait_for(lambda: app.state.quiet_flushes == 1)
        now[0] = 30.0  # 19 s after it started: just before the reflush
        time.sleep(0.1)
        assert app.state.quiet_flushes == 1
        now[0] = 32.0  # 21 s after it started: second flush
        assert _wait_for(lambda: app.state.quiet_flushes == 2)
        now[0] = 53.0  # 21 s after the second started: third flush
        assert _wait_for(lambda: app.state.quiet_flushes == 3)
        assert app.state.server.should_exit is False


def test_beat_between_flushes_resets_the_quiet_spell(tmp_path, monkeypatch):
    now = [0.0]
    app, _libs, _syncs = _portable(tmp_path, monkeypatch, now)
    with TestClient(app) as client:
        client.post("/api/heartbeat")
        now[0] = 11.0
        assert _wait_for(lambda: app.state.quiet_flushes == 1)
        now[0] = 25.0
        client.post("/api/heartbeat")
        time.sleep(0.1)
        # The reflush would be due now on the old start, but the beat
        # reset the spell: only 7 s of new silence.
        now[0] = 32.0
        time.sleep(0.1)
        assert app.state.quiet_flushes == 1
        now[0] = 36.0  # 11 s of new silence: flush again
        assert _wait_for(lambda: app.state.quiet_flushes == 2)


def test_running_job_blocks_quiet_flush_until_it_ends(tmp_path, monkeypatch):
    now = [0.0]
    app, libs, _syncs = _portable(tmp_path, monkeypatch, now)
    with TestClient(app) as client:
        client.post("/api/heartbeat")
        job = _add_job(app, libs.default().id)
        now[0] = 11.0
        time.sleep(0.1)
        assert app.state.quiet_flushes == 0
        now[0] = 100.0  # however long the job runs, no flush
        time.sleep(0.1)
        assert app.state.quiet_flushes == 0
        with app.state.jobs._lock:
            app.state.jobs._jobs[job.id].status = "done"
        assert _wait_for(lambda: app.state.quiet_flushes == 1)


def test_hanging_quiet_flush_does_not_block_idle_exit(tmp_path, monkeypatch):
    now = [0.0]
    app, _libs, _syncs = _portable(
        tmp_path, monkeypatch, now, idle_timeout_s=100.0,
    )
    calls: list[bool] = []
    release = threading.Event()

    def fake_sync():
        calls.append(True)
        if len(calls) == 1:  # hang only on the quiet flush's call;
            release.wait(10.0)  # Quit calls _sync_filesystems too

    monkeypatch.setattr(app_module, "_sync_filesystems", fake_sync)
    try:
        with TestClient(app) as client:
            client.post("/api/heartbeat")
            now[0] = 11.0
            assert _wait_for(lambda: len(calls) >= 1)
            now[0] = 101.0  # idle timeout passes while the flush hangs
            assert _wait_for(lambda: app.state.server.should_exit is True)
            release.set()
            assert _wait_for(lambda: app.state.quiet_flushes == 1)
    finally:
        release.set()


def test_only_one_quiet_flush_runs_at_a_time(tmp_path, monkeypatch):
    now = [0.0]
    app, _libs, _syncs = _portable(tmp_path, monkeypatch, now)
    calls: list[bool] = []
    release = threading.Event()

    def fake_sync():
        calls.append(True)
        if len(calls) == 1:
            release.wait(10.0)

    monkeypatch.setattr(app_module, "_sync_filesystems", fake_sync)
    try:
        with TestClient(app) as client:
            client.post("/api/heartbeat")
            now[0] = 11.0
            assert _wait_for(lambda: len(calls) >= 1)
            for due in (32.0, 52.0, 72.0):  # reflush due several times
                now[0] = due
                time.sleep(0.1)
                assert len(calls) == 1
                assert app.state.quiet_flushes == 0
            release.set()
            # Released: the overdue flush starts at the next check.
            assert _wait_for(lambda: app.state.quiet_flushes == 2)
    finally:
        release.set()


def test_failed_quiet_flush_is_logged_and_next_still_happens(
    tmp_path, monkeypatch, caplog,
):
    now = [0.0]
    app, _libs, _syncs = _portable(tmp_path, monkeypatch, now)
    calls: list[bool] = []

    def fake_sync():
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("drive gone")

    monkeypatch.setattr(app_module, "_sync_filesystems", fake_sync)
    with caplog.at_level(logging.WARNING, logger="ytop.web.app"):
        with TestClient(app) as client:
            client.post("/api/heartbeat")
            now[0] = 11.0
            assert _wait_for(lambda: app.state.quiet_flushes == 1)
            assert "flushing while quiet failed" in caplog.text
            now[0] = 32.0
            assert _wait_for(lambda: app.state.quiet_flushes == 2)
