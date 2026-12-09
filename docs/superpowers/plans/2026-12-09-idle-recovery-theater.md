# Idle exit that survives paused tabs + theater mode Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Portable mode stops exiting under a paused-but-open tab (exits promptly only after a real close), keeps the stick flushed while it waits, tells a returning tab when the server is gone; the watch page gets a remembered theater toggle.

**Architecture:** The idle watcher in `create_app` (`src/ytop/web/app.py`, `watch_idle`) gains a close-signal timestamp, a short grace for closed tabs, a 3 h timeout for silent tabs and a once-per-quiet-spell flush. `lifecycle.js` sends the close signal on `pagehide` and shows a base-template banner when a beat fails. Theater mode is a class on `.watch-layout` toggled by a button and `t`, stored in localStorage and applied by an inline script before first paint.

**Tech Stack:** Python 3.12, FastAPI, Jinja2, vanilla ES modules, pytest (JS behaviour is pinned by source-text tests in the existing style plus a Playwright check).

**Spec:** `docs/superpowers/specs/2026-12-09-idle-recovery-theater-design.md`

## Global Constraints

- Run tests with `TMPDIR=/home/neal/Projects/ytop/.tools/tmp uv run pytest ...` (`/tmp` is a small tmpfs).
- Values: `IDLE_TIMEOUT_S = 3 * 3600.0` (was 300.0); `CLOSED_GRACE_S = 90.0`; `QUIET_FLUSH_S = 60.0`; `IDLE_CHECK_S` stays 30.0.
- Idle exit stays non-forced (`quit_now(force=False)`) and never happens with an active job or during an app install (`releases.busy`) — existing tests must still pass.
- Non-portable `serve` unchanged: no idle thread.
- Banner copy (exact, with `{{ product_name }}`): "{{ product_name }} has stopped. Start it from the stick again, then reload this page."
- Never touch the owner's live stick (`/run/media/neal/USB321FD`) or the owner's server on port 8765 during testing; demo servers must set `detect_removable=false` (see memory "Demo server finds sticks").
- `ruff check src tests` and `uv run mypy src` clean before each commit.

## Review Focus

1. Reload / clicking to another ytop page: the old page's close signal arrives, then the new page beats → must NOT exit. (Task 1 test `test_close_then_new_page_beat_cancels_close`.)
2. Two tabs, one closed: the other tab keeps beating → no exit. Covered by the same rule (any beat after the close cancels); Task 1 test `test_close_signal_with_another_tab_beating`.
3. Back/forward cache: `pagehide` with `event.persisted === true` must not send the close signal (page may come back). Task 2 source test.
4. Quiet flush must re-arm after a download ends while still silent (data written since the last flush). Task 1 test `test_quiet_flush_rearms_after_a_job`.
5. `t` pressed while typing in the notes/search box must not toggle theater. Task 3 source test + Playwright check.

---

### Task 1: Server — close signal, grace, long timeout, quiet flush

**Files:**
- Modify: `src/ytop/web/app.py` (constants near line 155; `create_app` signature ~330; `app.state` init ~610; `watch_idle` ~730; new endpoint beside `/api/heartbeat` ~2215; docstring of `create_app`)
- Modify: `README.md:168` ("about five minutes after the last browser tab closes" → "a minute or two after the last browser tab closes (a tab the browser has paused keeps it running for up to three hours)")
- Test: `tests/test_lifecycle.py`

**Interfaces:**
- Produces: `POST /api/page-closed` → 204, sets `app.state.page_closed_at = clock()`; CSRF-guarded like `/api/heartbeat` (same router/guard, no body).
- Produces: `create_app(..., closed_grace_s: float = CLOSED_GRACE_S, quiet_flush_s: float = QUIET_FLUSH_S)` keyword-only, next to `idle_timeout_s`.
- Produces: `app.state.page_closed_at: float | None` (None at start); `app.state.quiet_flushes: int` (count of quiet flushes done; for tests and logging).

Exit/flush rule, evaluated each `idle_check_s` tick after the existing `stopping` / `releases.busy` branches:

```python
silent = clock() - app.state.last_heartbeat
active = active_job_count()
if active:
    quiet_flushed = False          # data may be written; flush again once quiet
closed = (app.state.page_closed_at is not None
          and app.state.page_closed_at >= app.state.last_heartbeat)
limit = closed_grace_s if closed else idle_timeout_s
if silent > limit and active == 0:
    if quit_now(force=False): log...; return
elif silent > quiet_flush_s and active == 0 and not quiet_flushed:
    flush every writable library (_flush_library) + _sync_filesystems(); 
    quiet_flushed = True; app.state.quiet_flushes += 1
```
`quiet_flushed` also resets to False when a heartbeat arrives (compare against the last-seen `last_heartbeat` value inside the loop; no endpoint change needed). Wrap the flush in `try/except Exception: log.exception(...)` like the existing flushes.

- [ ] **Step 1: Write the failing tests** (use `_app(tmp_path, portable=True, clock=lambda: now[0], idle_check_s=0.01, ...)` and `_wait_for` as the existing idle tests do)

```python
def test_page_closed_endpoint(tmp_path):
    now = [1000.0]
    app, *_ = _app(tmp_path, clock=lambda: now[0])
    with TestClient(app) as client:
        assert app.state.page_closed_at is None
        now[0] = 1500.0
        assert client.post("/api/page-closed").status_code == 204
        assert app.state.page_closed_at == 1500.0

def test_exit_soon_after_page_closed(tmp_path):
    # idle_timeout_s=10800, closed_grace_s=90
    client.post("/api/heartbeat"); now[0] = 10.0; client.post("/api/page-closed")
    now[0] = 95.0; sleep 0.1 → should_exit is False   # 85 s silent < 90
    now[0] = 101.0 → _wait_for(should_exit is True)

def test_close_then_new_page_beat_cancels_close(tmp_path):
    beat at 0; page-closed at 10; beat at 11 (the next page)
    now[0] = 11 + 200 → sleep 0.1 → should_exit is False   # beyond grace, below 3 h
    now[0] = 11 + 10801 → _wait_for(should_exit is True)

def test_close_signal_with_another_tab_beating(tmp_path):
    page-closed at 10, then beats every 30 s up to 300 → should_exit False throughout

def test_paused_tab_survives_until_long_timeout(tmp_path):
    # default constants: assert app_module.IDLE_TIMEOUT_S == 10800.0
    beat at 0; now[0] = 3600 → should_exit False; now[0] = 10801 → exits

def test_quiet_flush_once_per_quiet_spell(tmp_path, monkeypatch):
    count calls via monkeypatch.setattr(app_module, "_sync_filesystems", ...)
    beat at 0; now 30 → quiet_flushes == 0; now 61 → _wait_for(quiet_flushes == 1);
    more ticks → still 1; beat at 70, now 140 → _wait_for(quiet_flushes == 2);
    should_exit stays False

def test_quiet_flush_rearms_after_a_job(tmp_path, monkeypatch):
    beat at 0; now 61 → quiet_flushes == 1; _add_job(running) → tick;
    mark job done → _wait_for(quiet_flushes == 2) with no new heartbeat
```

Update `test_idle_exit_after_no_heartbeat` and `test_no_idle_exit_while_an_app_update_installs` only if they break (they pass `idle_timeout_s=300.0` explicitly; they should not need changes — monkeypatch `_sync_filesystems` there if the quiet flush makes them slow).

- [ ] **Step 2: Run to verify they fail**

Run: `TMPDIR=/home/neal/Projects/ytop/.tools/tmp uv run pytest tests/test_lifecycle.py -k "page_closed or close or paused or quiet_flush" -v`
Expected: FAIL (404 on `/api/page-closed`, unexpected keyword `closed_grace_s`, missing `quiet_flushes`).

- [ ] **Step 3: Implement** constants, signature, state, endpoint, rule above; update the `create_app` docstring and README line.

- [ ] **Step 4: Run the whole lifecycle file plus the suite**

Run: `TMPDIR=/home/neal/Projects/ytop/.tools/tmp uv run pytest tests/test_lifecycle.py -v && TMPDIR=/home/neal/Projects/ytop/.tools/tmp uv run pytest -q`
Expected: all pass.

- [ ] **Step 5: Commit** — `feat(portable): tell a closed tab from a paused one before idle exit`

---

### Task 2: Page — close signal on pagehide, stopped banner

**Files:**
- Modify: `src/ytop/web/static/js/lifecycle.js`
- Modify: `src/ytop/web/templates/base.html` (banner inside `{% if portable %}`, right after the `app_offer` block, before `<main>`)
- Modify: `src/ytop/web/static/app.css` (only if `offer-switch` needs a `[hidden]` rule / variant `server-stopped`)
- Test: `tests/test_lifecycle.py`

**Interfaces:**
- Consumes: `POST /api/page-closed` (Task 1).
- Produces: `<div class="offer-switch server-stopped" id="server-stopped" role="alert" hidden>` with the exact banner copy from Global Constraints.

Behaviour (inside `initLifecycle`, portable only, as today):
- `window.addEventListener("pagehide", (event) => { if (event.persisted) return; fetch("/api/page-closed", {method: "POST", headers: {"X-CSRF-Token": csrfToken()}, keepalive: true}).catch(() => {}); })`.
- In `heartbeat()`: on success (any response) set `#server-stopped` hidden; in `.catch` (network failure = server gone) un-hide it. Do not reload. Skip both while the page is unloading (set a `leaving` flag in the pagehide handler, before the fetch) so a beat aborted by navigation never flashes the banner.

- [ ] **Step 1: Failing tests**

```python
def test_page_sends_close_signal_except_into_bfcache():
    js = (app_module.STATIC_DIR / "js" / "lifecycle.js").read_text()
    assert 'addEventListener("pagehide"' in js
    assert "event.persisted" in js
    assert '"/api/page-closed"' in js
    assert js.count("keepalive: true") >= 2

def test_failed_heartbeat_shows_stopped_banner(tmp_path):
    js = ...read_text()
    assert "#server-stopped" in js
    app, *_ = _app(tmp_path, portable=True)
    with TestClient(app) as client:
        html = client.get("/").text
    assert 'id="server-stopped"' in html and " hidden" in html
    assert "has stopped. Start it from the stick again, then reload this page." in html

def test_no_stopped_banner_outside_portable(tmp_path):
    GET / without portable → 'id="server-stopped"' not in html
```
Existing `test_heartbeat_ignores_visibility_and_quit_text_is_honest` must keep passing (no `visibilityState`).

- [ ] **Step 2: Run** `... pytest tests/test_lifecycle.py -k "close_signal or stopped_banner" -v` → FAIL.
- [ ] **Step 3: Implement** as above.
- [ ] **Step 4: Run** `... pytest tests/test_lifecycle.py -q` → PASS.
- [ ] **Step 5: Browser check (Playwright MCP)** — start a throwaway portable demo server on a free port with an isolated HOME and a temp library (`detect_removable=false`; never port 8765). Open `/`, confirm banner hidden; stop the server process; trigger `visibilitychange` or wait 30 s → banner visible with the exact copy. Navigate between two pages on a running server and check the server log/state did not exit within 90 s.
- [ ] **Step 6: Commit** — `feat(portable): send a close signal and show when the server has stopped`

---

### Task 3: Theater mode on the watch page

**Files:**
- Modify: `src/ytop/web/templates/watch.html` (button in `.watch-actions` after the autoplay toggle; inline script right after `<div class="watch-layout">` opens)
- Modify: `src/ytop/web/static/js/player.js` (button wiring; `t` in the existing keydown handler at ~821)
- Modify: `src/ytop/web/static/app.css` (`.watch-layout.theater` rules beside the Watch section)
- Test: `tests/test_web.py` (or whichever file renders `/watch/...` today — find with `grep -ln "/watch/" tests`)

**Interfaces:**
- Produces: storage key `"ytop-theater"` with values `"1"` / `"0"`; class `theater` on `.watch-layout`; button `#theater-toggle` with `aria-pressed`.
- Consumes: `storageGet` / `storageSet` from `core.js`.

Details:
- Button: `<button type="button" class="btn ghost" id="theater-toggle" aria-pressed="false" title="Theater mode (t)">Theater</button>`; JS syncs `aria-pressed` with the class on load and on toggle.
- Pre-paint: inline `<script>` right after the opening `.watch-layout` tag: `try { if (localStorage.getItem("ytop-theater") === "1") document.currentScript.parentElement.classList.add("theater"); } catch (e) {}`. Check the page's CSP (grep `Content-Security-Policy` in `app.py`); if inline scripts are blocked, render the class server-side from a `ytop-theater` cookie set by the toggle instead, and note that in the commit.
- Key: in player.js keydown, `else if (event.key === "t" && !event.ctrlKey && !event.metaKey && !event.altKey) toggleTheater();` — the handler's existing input/textarea/select guard covers typing.
- CSS: `.watch-layout.theater { grid-template-columns: 1fr; } .watch-layout.theater .watch-side { position: static; } .watch-layout.theater .queue { max-height: 420px; }` and cap the player: `.watch-layout.theater video { max-height: calc(100vh - 160px); }` (adjust the selector to the actual player element in `watch.html`; keep the aspect ratio, letterbox on black).

- [ ] **Step 1: Failing tests**

```python
def test_watch_page_has_theater_toggle(client_with_video):
    html = client.get(watch_url).text
    assert 'id="theater-toggle"' in html and 'aria-pressed="false"' in html
    assert 'localStorage.getItem("ytop-theater")' in html

def test_theater_key_and_storage_in_player_js():
    js = (app_module.STATIC_DIR / "js" / "player.js").read_text()
    assert 'event.key === "t"' in js
    assert '"ytop-theater"' in js
    css = (app_module.STATIC_DIR / "app.css").read_text()
    assert ".watch-layout.theater" in css
```
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `... pytest -q` → PASS.
- [ ] **Step 5: Browser check (Playwright MCP, same throwaway server)** at 1600×900: toggle → playlist below the player, player full width with controls visible; reload → still theater, no visible jump; press `t` → back; focus a text input, press `t` → no change. Screenshot both states for the owner.
- [ ] **Step 6: Commit** — `feat(watch): theater mode puts the playlist below a full-width player`
