# Idle exit that survives paused tabs, and a theater mode — design

Date: 2026-12-09 · Size: small change (two independent parts)

## Why

1. **Idle exit.** In portable (stick) mode the server exits after 5 min
   without a page heartbeat (`web/app.py` `watch_idle`, `IDLE_TIMEOUT_S`).
   Browsers pause long-idle tabs (laptop sleep, background-tab freezing), the
   heartbeats stop, and the server exits although the watch page is still
   open. Recovering means starting ytop from a terminal again. The owner
   wants it to survive long idle periods, and cares that the stick's content
   is never damaged — today Quit and idle exit both flush and sync before
   stopping, and that guarantee must hold.
2. **Theater mode.** On the watch page the playlist sits to the right of the
   player; a wide mode should move it below so the player uses the window
   width.

## Goals / non-goals / anti-goals

- Goal: an open-but-paused tab no longer causes an exit; a genuinely closed
  tab still leads to a prompt, safe exit.
- Goal: if the server did stop, the page says so plainly.
- Goal: a theater toggle on the watch page, remembered across visits.
- Non-goal: the browser relaunching the server (browsers cannot start
  programs; a resident helper was considered and rejected — see Approaches).
- Anti-goal: anything that makes pulling the stick less safe than today.
- Non-portable `ytop serve` is unchanged (it has no idle exit).

## Approaches (idle exit)

- **A. Smarter idle exit — chosen.** Tell "tab closed" apart from "tab
  paused"; flush whenever quiet. Fixes the cause; no extra process.
- B. Resident stub that holds the port and relaunches the server on the
  next request. Closest to the original ask, but keeps a process around
  permanently, adds moving parts, and the first click waits for a full start
  from a slow stick.
- C. Just raise the timeout. Trivial, but closing the tab leaves the server
  running for hours.

Owner picked A.

## Design — idle exit (A)

- **Close signal.** On `pagehide` (not when the page enters the
  back/forward cache) the page sends `POST /api/page-closed` with
  `fetch(..., {keepalive: true})` and the CSRF header, like the heartbeat.
  The server records the time.
- **Exit rule** (still only with no active job, still not forced):
  - if a close signal arrived *after* the last heartbeat and nothing has
    beaten for `CLOSED_GRACE_S` (90 s — covers reloads and navigating between
    ytop pages, since the next page beats at once) → exit;
  - otherwise exit only after `IDLE_TIMEOUT_S`, raised from 5 min to
    **3 h** (a paused tab).
  - Several tabs: any tab's heartbeat after a close signal cancels it, so
    closing one of two tabs never stops the server.
- **Flush when quiet.** Once heartbeats have been silent for 60 s and no job
  is active, flush every writable library and sync, once per quiet spell
  (re-armed by the next heartbeat or job). Pulling the stick while the
  server waits is then as safe as after Quit.
- **Stopped notice.** When a heartbeat fails with a network error (the
  server is gone) — including the immediate beat on `visibilitychange` when
  you return to the tab — the page shows a banner: "ytop has stopped. Start
  it from the stick again, then reload this page." Shown once; cleared if a
  later beat succeeds.

## Design — theater mode

- A "Theater" toggle button in the watch page's action row and the `t` key
  (ignored while typing in an input/textarea or with modifiers).
- It toggles a class on the watch layout that uses the existing one-column
  rules (`app.css` narrow-window block): player full width, playlist below,
  not sticky. Player height capped to the viewport so a very wide window
  doesn't push the controls off-screen.
- Remembered via the existing `core.js` localStorage helpers; applied before
  first paint (class set from the template-side script early) to avoid a
  layout jump.

## Left to the builder

Exact names of constants/endpoint, banner placement and styling (reuse the
existing banner styles), button icon/label, tests (server exit-rule tests
with the injected `clock`; JS behaviour checked in the browser).
