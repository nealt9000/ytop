# Cross-playlist dedup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A video already anywhere in a library is reused (referenced, not re-read or re-downloaded) when another YouTube playlist is added or synced, with review notices for lower quality and for refreshing shared files.

**Architecture:** A per-library media index (`video_id -> file, owner, height, audio, referencing playlists`) annotates probed items. Before an item is processed, a shared copy is turned into an own copy by writing a reference `meta.json` (the helper local playlists already use); from there the existing own-copy logic runs. Any media fetch for a file with other references goes through a new replace-in-place publish with its own crash journal. A per-(library, video) lock stops two jobs fetching one video.

**Tech Stack:** Python 3.12+, FastAPI + Jinja templates, vanilla ES modules, pytest (run with `TMPDIR=<scratch>/tmp uv run pytest`).

**Spec:** `docs/superpowers/specs/2026-12-03-cross-playlist-dedup-design.md`

## Global Constraints

- Scope is one library; never reference across libraries.
- No hard links, no on-disk layout change.
- No YouTube read for a shared video unless the user chose Upgrade, Refresh (not skipped), or it is in an upgrade job below its height.
- Never leave a file referenced-but-missing or delete a file another `meta.json` references.
- `rename-journal.json` format is not changed.
- Review copy (exact): row `already on the stick · in {owner_title} · {height}p`; header `({new} new, {shared} already on the stick)`; Keep/Upgrade labels `Keep the copies on the stick` / `Upgrade them to {tier}`; refresh choices `Refresh all` / `Skip the shared ones`; upgrade-job line `N of these are also in other playlists ({titles}); they get the upgrade too.`
- Commit trailer: `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never push or merge from GitHub (owner merges locally).

## Review Focus

1. **Owner removed between review and download** — the reference step must re-resolve the file (index rebuilt at download start) and fall back to downloading, not write a dangling ref. Test in Task 4.
2. **Same video twice in one playlist listing** (YouTube allows it) — only one entry/meta dir per id, no self-reference loop. Test in Task 4.
3. **Shared file at unknown height** (old meta without `format.height`) — counts as below any tier and Native; never crashes the review. Test in Task 1.
4. **Removing the referencing YouTube playlist (PL2)** leaves PL1's file; removing PL1 hands the file to PL2 — today only tested with local playlists. Test in Task 4.
5. **Upgrade where YouTube offers no taller rendition** — the shared file is kept, no fork, no extra write. Test in Task 5.

---

### Task 1: Media index and quality rule

**Files:**
- Create: `src/ytop/yt/shared.py`
- Test: `tests/test_shared_index.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class SharedCopy:
      video_id: str
      relative_media: str          # files.media ref
      owner_id: str                # playlist whose media folder holds the file
      owner_title: str
      source_dir: Path             # a meta dir referencing it (owner's if it has one)
      height: int | None           # meta["format"]["height"]
      audio_id: str | None         # meta["format"]["audio_id"]
      owner_quality: str | None    # owner playlist options["quality"]
      owner_preserve_audio: bool   # owner playlist options["preserve_audio"]
      playlists: tuple[tuple[str, str], ...]  # (playlist_id, title) of every ref

  class MediaIndex:
      @classmethod
      def build(cls, layout: LibraryLayout) -> "MediaIndex": ...
      def find(self, video_id: str) -> SharedCopy | None: ...

  def below_choice(copy: SharedCopy, policy: str | None, preserve_audio: bool) -> str | None
  ```
- `build` scans `publish.iter_video_metas` once; keeps entries whose `find_media` is a non-empty file; owner = the playlist whose `playlist.json` `folder` equals the ref's first path component.
- `below_choice` returns the reason text or `None`: tier `"<H>p"` → `"{h}p"` when `height is None or height < H`; `"native"` → `"{h}p"` (or `"unknown height"`) when `owner_quality != "native"`; `"efficient"`/`None` → no height reason; when `preserve_audio and not owner_preserve_audio` add `"standard audio"`; join reasons with `", "`.

- [ ] **Step 1: Write failing tests** in `tests/test_shared_index.py` using `factories.make_library` / `add_playlist` (see `tests/test_shared_media.py` for building playlists with media):
  - `test_index_finds_video_with_owner_and_height` — PL1 owns vidS at 480p → `find("vidS").owner_id == "PL1"`, `.height == 480`, `.playlists == (("PL1", "<title>"),)`.
  - `test_index_lists_every_referencing_playlist` — local playlist referencing vidS → two entries in `.playlists`, owner still PL1.
  - `test_index_skips_missing_or_empty_media` — meta whose file is absent or 0 bytes → `find` is `None`.
  - `test_below_choice_rules` — table: (480, "1080p", F) → `"480p"`; (1080, "1080p", F) → `None`; (480, "efficient", F) → `None`; (2160, "native", F) with owner_quality "1080p" → `"2160p"`; owner_quality "native" → `None`; (720, "1080p", T) with owner_preserve_audio False → `"720p, standard audio"`; (1080, "efficient", T) → `"standard audio"`.
  - `test_below_choice_unknown_height` — `height=None`, "720p" → `"unknown height"`; does not raise.
- [ ] **Step 2:** `uv run pytest tests/test_shared_index.py -q` → FAIL (module missing).
- [ ] **Step 3:** Implement `src/ytop/yt/shared.py` per Interfaces.
- [ ] **Step 4:** Tests pass.
- [ ] **Step 5:** Commit `feat(shared): library-wide media index and quality rule`.

### Task 2: Shared reference writer (extracted from local playlists)

**Files:**
- Modify: `src/ytop/yt/shared.py`, `src/ytop/web/library.py:1640-1680` (`_build_playlist`)
- Test: `tests/test_shared_index.py`, existing `tests/test_shared_media.py`

**Interfaces:**
- Produces: `copy_video_meta(source_dir: Path, dest_dir: Path, *, playlist_id: str, playlist_title: str, index: int, share_audio: bool = True) -> dict` — copies the dir ignoring `*.part`, `*.tmp` (and `audio` when `share_audio`), sets `meta["playlist"] = {"id", "title", "index"}`, writes and returns the meta. `files.media` is left as copied.
- `_build_playlist` calls it with `share_audio=not copying`, keeping its own cross-library import handling.

- [ ] **Step 1:** Add `test_copy_video_meta_keeps_ref_and_sets_playlist` (ref unchanged, `meta["playlist"]["id"] == "PL2"`, no `audio/` dir copied).
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement and switch `_build_playlist` to it.
- [ ] **Step 4:** `uv run pytest tests/test_shared_index.py tests/test_shared_media.py -q` → PASS.
- [ ] **Step 5:** Commit `refactor(shared): one helper writes a reference meta`.

### Task 3: Replace-in-place publish with crash journal

**Files:**
- Modify: `src/ytop/publish.py` (`publish_download` :612, `recover_rename_journal` :466, new functions)
- Test: `tests/test_replace_shared.py`

**Interfaces:**
- Produces:
  - `replace_shared_media(layout, owner_id: str, old_relative: str, staged: Path) -> Path` (`@_serialised`): write `<meta_root>/.ytopreplace-<hex8>.json` `{"owner","old","new"}` (fsync) → move `staged` to `<owner folder>/.ytoppublish-<hex8><suffix>` → `_rewrite_refs(layout, {old: new})` → delete old file and its `.srt` siblings → delete journal → `sync_playlist_files(layout, owner_id)`. Returns the final media path.
  - `_finish_replacements(layout) -> int`: for each `.ytopreplace-*.json`: if `new` exists, finish the steps above; else delete the journal. Called first thing in `recover_rename_journal` (before the orphan sweep, so `new` is referenced when swept).
  - `publish_download` change: resolve the video's *current* ref (owned or not); if `_referenced_media(layout, exclude=(playlist_id, video_id))` contains it, delegate to `replace_shared_media` with the playlist owning that ref's folder. Otherwise unchanged.

- [ ] **Step 1:** Write tests:
  - `test_replace_repoints_every_ref_and_removes_old` — PL1 owns `x.webm`, PL2 refs it; replace with staged `.mp4` → both metas point at the same new `.mp4` in PL1's folder; old file and its `.srt` gone; one media file in the library.
  - `test_publish_download_on_shared_file_does_not_fork` — `publish_download(layout, "PL2", vid, staged)` where PL2's ref is PL1's file → single file, both refs equal.
  - `test_recovery_after_crash_before_ref_rewrite` — journal + `new` on disk, refs still old (monkeypatch `_rewrite_refs` to raise once) → `recover_rename_journal` → refs point at `new`, old removed, journal gone.
  - `test_recovery_when_new_never_landed` — journal only → journal dropped, old file and refs untouched.
  - `test_unshared_publish_unchanged` — a sole-ref file still replaced in its own folder as today.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `uv run pytest tests/test_replace_shared.py tests/test_download.py tests/test_shared_media.py -q` → PASS.
- [ ] **Step 5:** Commit `feat(publish): replace a shared media file in place, journalled`.

### Task 4: Download path reuses shared copies (+ in-flight lock)

**Files:**
- Modify: `src/ytop/yt/probe.py:125` (`ProbedItem`), `src/ytop/yt/shared.py`, `src/ytop/yt/download.py` (`media_lookup` :1079, `upgrade_lookup` :1099, `_process_item` :500, `_keep_or_reread_existing` :522, `_process_item_body` :564, `download_probe` :755, `fetch_playlist` :1114)
- Test: `tests/test_cross_playlist_dedup.py` (remove `@GAP` from the five xfails), plus new tests there

**Interfaces:**
- `ProbedItem` new fields: `shared_from: SharedCopy | None = None`, `also_in: tuple[str, ...] = ()` (titles of *other* playlists using the file), `queued_elsewhere: bool = False`, `upgrade_shared: bool = False`.
- `shared.annotate(items: list[ProbedItem], index: MediaIndex, layout, playlist_id: str, *, queued: frozenset[str] = frozenset()) -> None`: sets `shared_from` when the item has no own media but `index.find` hits; sets `also_in` for any hit; sets `queued_elsewhere` for ids in `queued` that have no copy.
- `shared.claim(root: Path, video_id: str) -> ContextManager[bool]`: module-level `{(resolved root, id): Lock}`; yields `True` when it had to wait.
- `media_lookup(layout, queued=frozenset())` / `upgrade_lookup(layout, max_height)`: build one `MediaIndex`; `have` is true for own copy, shared copy, or (media_lookup only) `video_id in queued`; `upgrade_lookup` checks the shared copy's height when there is no own copy.
- `download_probe(..., upgrade_shared: bool = False, refresh_shared: bool = True)`: builds `MediaIndex` at start and calls `annotate`; per item sets `item.upgrade_shared = upgrade_shared and item.shared_from and below_choice(item.shared_from, quality, preserve_audio)` (or, for `upgrade`, leaves the job-level upgrade logic in charge).
- `_process_item` order, inside `with claim(layout.root, item.id) as waited`:
  1. if `waited` or `item.queued_elsewhere`: re-annotate this item from a fresh `MediaIndex`.
  2. if `item.shared_from` and no own media: `copy_video_meta(shared_from.source_dir, vdir, ...)` (title from listing as `_keep_existing`), `refresh_video_quietly`. Now an own copy.
  3. if it was a shared copy and not (`item.upgrade_shared` or `upgrade` or refresh-applies): return `_keep_existing(...)`.
  4. refresh-applies = `refresh_existing and (refresh_shared or not item.also_in)`; this same test replaces `refresh_existing` for own copies in `_keep_or_reread_existing`.
  5. `item.upgrade_shared` rereads like refresh, then `_process_item_body` forces the download only when offered height > stored, or the reason includes standard audio and the selected audio format differs from the stored `audio_id`; otherwise keeps.
  6. a `queued_elsewhere` item still without media after waiting is read and downloaded (the existing "media gone since review" read).
- `fetch_playlist` passes `refresh_shared=True`, `upgrade_shared=False` (CLI: no review).

- [ ] **Step 1:** Remove the `GAP` marker from the five tests; add:
  - `test_shared_copy_meta_has_this_playlists_index` — PL2's vidS meta `playlist == {"id": "PL2", ..., "index": 1}`.
  - `test_owner_removed_after_review_downloads_instead` (Review Focus 1) — annotate, then delete PL1's file before `download_probe` → vidS downloaded into PL2, ref valid.
  - `test_duplicate_id_in_listing` (Review Focus 2) — PL2 = [vidS, vidS] → one entry, one meta dir, no download.
  - `test_remove_owner_youtube_playlist_hands_file_to_referrer` and `test_remove_referrer_keeps_owner_file` (Review Focus 4) — via `ytop.web.library.Library` removal as in `tests/test_shared_media.py`.
  - `test_refresh_skip_shared_does_not_read_them` / `test_refresh_all_reads_shared_without_downloading` — `refresh_existing=True`, `refresh_shared=False/True` → `extracted` excludes/includes vidS; `calls` never includes vidS.
  - `test_concurrent_jobs_download_shared_video_once` — two threads run `fetch_playlist` for PL1 and PL2 (both contain vidS) with `fake_network`'s `on_download` hook blocking vidS on an `Event` → `calls.count("vidS") == 1`, PL2 refs PL1's file.
  - `test_failed_first_download_lets_waiter_download` — first attempt raises → second job downloads vidS.
- [ ] **Step 2:** `uv run pytest tests/test_cross_playlist_dedup.py -q` → FAIL.
- [ ] **Step 3:** Implement per Interfaces.
- [ ] **Step 4:** `uv run pytest tests/test_cross_playlist_dedup.py tests/test_download.py tests/test_shared_media.py -q` → PASS.
- [ ] **Step 5:** Commit `feat(download): reuse media already in the library`.

### Task 5: Upgrades of shared files

**Files:**
- Modify: `src/ytop/yt/download.py` (only if Task 4 left gaps)
- Test: `tests/test_cross_playlist_dedup.py`

**Interfaces:** consumes Tasks 3–4; no new names.

- [ ] **Step 1:** Write tests:
  - `test_upgrade_shared_replaces_the_one_file` — PL1 vidS at 240p; add PL2 with `quality="1080p"`, `upgrade_shared=True`, fake offers 1080 → one vidS file, both refs equal, `format.height == 1080` in both metas' playable file.
  - `test_keep_shared_leaves_low_copy` — same with `upgrade_shared=False` → no read, no download.
  - `test_upgrade_job_on_referrer_does_not_fork` — `fetch_playlist("PL2", upgrade=True, max_height=1080)` after PL2 references PL1's 240p file → one file.
  - `test_upgrade_with_no_taller_offer_keeps_file` (Review Focus 5) — offer 240 → no download, file and refs unchanged.
  - `test_standard_audio_upgrade` — owner without preserve_audio, PL2 with it and `upgrade_shared=True`, selection audio id differs → re-downloaded once, shared.
- [ ] **Step 2:** Run → FAIL where gaps exist.
- [ ] **Step 3:** Fix.
- [ ] **Step 4:** Tests pass (`tests/test_cross_playlist_dedup.py tests/test_download.py`).
- [ ] **Step 5:** Commit `feat(download): upgrades replace shared files in place`.

### Task 6: Review data and job choices

**Files:**
- Modify: `src/ytop/web/jobs.py` (`Job` :236, `_compact_probe` :398, `_media_lookup` :629, probe completion :1643, `start_download` :2085, download call :2545), `src/ytop/web/app.py:2093` (`job_download`)
- Test: `tests/test_jobs.py`

**Interfaces:**
- `Job` new fields: `shared_count: int = 0`, `shared_quality: str = "keep"`, `refresh_shared: bool = False`.
- `_media_lookup(job)` passes `queued=` the ids of items in other jobs on the same library whose status is `queued`/`downloading`.
- After the probe, call `shared.annotate(probe.items, MediaIndex.build(layout), layout, playlist_id, queued=...)` before `_compact_probe`.
- `_compact_probe` item rows add: `"shared": {"owner_title", "height", "reasons": {policy: reason|None for each quality option policy}, "audio_reason": "standard audio"|None} | None`, `"also_in": [titles]`, `"queued_elsewhere": bool`; review dict adds `shared_count` (shared copies + queued) . Shared and queued rows count in `existing_count` and add no size.
- `start_download(..., shared_quality: str = "keep", refresh_shared: bool = False)`; validates `shared_quality in {"keep", "upgrade"}`; passes `upgrade_shared=(shared_quality == "upgrade")`, `refresh_shared=` to `download_probe`. Upgrade jobs ignore `shared_quality`.
- `job_download` reads form `shared_quality` (default `"keep"`) and `refresh_shared == "all"`.

- [ ] **Step 1:** Write tests in `tests/test_jobs.py` (follow existing review tests there):
  - `test_review_marks_shared_copy` — row `shared.owner_title == "List PL1"`, `height == 480`, `size == 0`, `existing_count` includes it, `shared_count == 1`.
  - `test_review_reasons_per_policy` — `shared.reasons["1080p"] == "480p"`, `reasons["efficient"] is None`.
  - `test_review_queued_elsewhere_not_read` — other job on same library queued with vidS → vidS not extracted, row `queued_elsewhere`.
  - `test_start_download_passes_shared_choices` — monkeypatch `download_probe`, assert `upgrade_shared=True, refresh_shared=False` for form `shared_quality=upgrade`.
  - `test_start_download_rejects_bad_shared_quality` → `ValueError`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `uv run pytest tests/test_jobs.py tests/test_web.py -q` → PASS.
- [ ] **Step 5:** Commit `feat(review): shared copies, quality and refresh choices`.

### Task 7: Review page UI

**Files:**
- Modify: `src/ytop/web/templates/add.html:68-200`, `src/ytop/web/static/app.js`
- Create: `src/ytop/web/static/js/review.js`
- Test: `tests/test_web.py`

**Interfaces:** consumes Task 6 row/job fields. `initReviewShared()` exported from `review.js`, called in `app.js` `init()`.

- Rows: shared → `already on the stick · in {owner_title} · {height}p` (height omitted when unknown); queued → `being downloaded by another job`; own copies keep `already downloaded`; any row with `also_in` appends ` · also in {titles}`.
- Header: `({new} new, {shared_count} already on the stick)` when `shared_count`.
- Quality notice (only when some shared row has a non-null reason for some policy): a list of rows carrying `data-reasons` (JSON) and `data-audio-reason`; radio `shared_quality` = `keep` (checked) / `upgrade`; copy per Global Constraints plus `Upgrading replaces the one shared file, so {owner titles} get it too.` JS shows only rows whose reason is non-null for the checked `policy` radio (or whose audio reason applies while `preserve_audio` is ticked), hides the notice when none, and fills `{tier}`. Without JS all candidate rows show with their stored height.
- Refresh notice: shown when the refresh tick is checked and some row has `also_in` or `shared`; radio `refresh_shared` = `skip` (checked) / `all`, labels `Skip the shared ones` / `Refresh all`, with the spec's two-line explanation. JS toggles it with the tick.
- Upgrade job: the `N of these are also in other playlists (...)` line when rows have `also_in`.

- [ ] **Step 1:** Write `tests/test_web.py` tests rendering `/add/{job_id}` for a ready job fixture with shared rows: row text present; quality notice and both radios present with `keep` checked; refresh notice radios with `skip` checked; upgrade-job line present for an upgrade job; no notices when no shared rows.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement template + JS.
- [ ] **Step 4:** Tests pass; then the `run` skill / Playwright MCP against a demo server (set `detect_removable=false` first; never use port 8765) to tick through: switch tier → notice rows update; tick refresh → refresh notice appears.
- [ ] **Step 5:** Commit `feat(review): shared-copy notices on the review page`.

### Task 8: Docs and full suite

**Files:**
- Modify: `docs/web.md` (playlist kinds ~:254, review ~:452, notes ~:738), `README.md:296`

- [ ] **Step 1:** Document: videos anywhere in the library are reused; the review notices; upgrades replace the shared file for every playlist; the `.ytopreplace-*` journal next to the move journals.
- [ ] **Step 2:** `TMPDIR=<scratch>/tmp uv run pytest -q` → all pass, no xfail left in `tests/test_cross_playlist_dedup.py`; `uv run ruff check src tests` clean.
- [ ] **Step 3:** Commit `docs: cross-playlist media reuse`.
