# Cross-playlist dedup for YouTube downloads — design

Date: 2026-12-03 · Branch: `feat/cross-playlist-dedup`

## Intent

A video that sits in several of the owner's YouTube playlists should be stored
on the stick **once** and listed in **every** playlist it came from, in that
playlist's YouTube order. Adding or syncing a playlist whose video is already
in the library must point at the file already on the stick, not read it from
YouTube or download it again.

Why: sticks are small and slow (FAT writes are the cost), and every extra
YouTube read raises the bot-flag risk the project has already hit.

## Current state (verified)

- Local playlists (`/playlist/new`) already share media: a video's
  `meta.json` `files.media` may point into another playlist's folder. The
  playlist whose folder holds the file *owns* it. Removing the owner hands the
  file to a referencing playlist; moves, renames and orphan cleanup respect
  references; alternate audio lives beside the owner's `meta.json` and is
  found through the shared ref (`_audio_home`); `.srt` files sit beside the
  media. See `tests/test_shared_media.py`, `src/ytop/web/library.py:608-640`,
  `src/ytop/publish.py:392,612,656`.
- YouTube playlist downloads never use this. Every "already have it?" check is
  keyed by `(playlist_id, video_id)`:
  `media_lookup` (`src/ytop/yt/download.py:1079`), `_download_media`
  (`download.py:225`), `_keep_or_reread_existing` (`download.py:542`).
- `tests/test_cross_playlist_dedup.py` pins this: with PL1 = [vidA, vidS] and
  then PL2 = [vidS, vidB], vidS is read and downloaded again, stored twice,
  and PL2 references its own copy. Five tests are `xfail(strict=True)` and
  must pass (markers removed) when this lands; two already pass (PL2 lists
  vidS in order; another library is not consulted).

## Goals

1. Within one library, a video already present in any playlist is not read
   from YouTube nor downloaded when another YouTube playlist is added or
   synced; the new playlist's entry references the existing file.
2. The review shows such videos as already on the stick, naming the playlist
   that holds them and the stored height, and leaves them out of the size
   estimates.
3. **Quality (owner decision):** when a shared copy is below the quality the
   user chooses, the review says so and lets the user **upgrade** or **keep
   as-is**.
4. **Refresh (owner decision):** a refresh may re-read shared videos, but the
   review calls them out first and lets the user **refresh all** or **skip
   the shared ones**.
5. Concurrent jobs never download the same video into one library twice.

## Non-goals

- Cross-library reuse (owner decision: scope is one library). A second library
  still downloads its own copy.
- Merging duplicates already on existing sticks (a separate clean-up feature;
  could be offered later).
- Changing the local-playlist flow, the on-disk layout, or adding hard links.
- Single-video adds (`add_video`) — see "Left to the builder".

## Anti-goals (a failure even if it "works")

- Any extra YouTube read for a shared video the user did not ask to upgrade or
  refresh.
- A shared file deleted, orphaned, or left with a dangling ref by any path
  (remove playlist, remove video, move, upgrade, crash mid-publish).
- Silently replacing or degrading a file another playlist uses without the
  user having seen it in the review.

## Approaches considered

1. **Reference at review time (chosen).** Library-wide lookup by video id in
   the probe and at download time; matches become references written like a
   local playlist's. No extra reads; reuses the existing shared-media rules.
2. **Download, then merge duplicates.** Simple, but still reads and downloads
   every shared video — the bandwidth and bot-flag cost this exists to avoid.
3. **Central content store** (`media/by-id/...`). Cleanest model, but needs a
   layout migration of every stick and rewrites the folder view. Too much for
   the gain.

## Design

### Terms

- **Own copy:** the video is already in *this* playlist (today's "already
  downloaded").
- **Shared copy:** the video is not in this playlist but its media exists in
  another playlist of the same library. Its **source** is the playlist whose
  folder holds the file (the owner), found through the ref.
- **Shared file:** any media file referenced by more than one `meta.json`,
  whether it got that way through this feature or a local playlist. An own
  copy can be a shared file (e.g. PL2's entry after its first add). The
  **refresh** and **replace** rules below apply to every shared file. The
  **quality group** lists only shared copies (videos new to this playlist):
  own copies keep today's rule that only an upgrade job raises their
  quality, so a sync never flags a 480p own copy just because it is shared. The media index therefore records each file's reference
  count, and the review rows carry "also in *X*, *Y*" for any shared file.

### 1. Library-wide lookup

A per-job **media index** built once from `iter_video_metas(layout)`:
`video_id -> (owner_playlist_id, relative_media, stored_height)`, keeping only
entries whose `find_media` resolves to a non-empty file. When several
`meta.json` files reference the same file, any of them works as the source
(they share one ref); the owner is the playlist whose media folder holds the
file. It is built when the probe starts (one scan, as `_reference_map`
already does) and consulted again at download time (see §5).

`media_lookup(layout)` keeps its `have(playlist_id, video_id)` signature but
answers True for own **and** shared copies. The probe marks shared items
`existing = True` plus a new `ProbedItem.shared_from` (owner playlist id and
title, stored height); own copies leave it empty. `upgrade_lookup` uses the
same index, so an upgrade pass reads shared copies stored below its height.

### 2. Review

- Shared copies are counted like own copies in `existing_count` and left out
  of size estimates; the item row reads **"already on the stick · in
  *Playlist A* · 480p"** (own copies keep "already downloaded").
- The header count reads e.g. "12 videos (9 new, 3 already on the stick)".
- **Quality group.** When the user's tier would want more than a shared copy
  has, a notice appears above the Download button listing those videos:

  ```
  3 videos are already on the stick at lower quality than 1080p:
    • Song A — 480p (in Road trip)
    • Song B — 720p (in Road trip)
    • Talk C — 360p (in Watch later)
  (•) Keep the copies on the stick   ( ) Upgrade them to 1080p
  Upgrading replaces the one shared file, so Road trip and Watch later get it too.
  ```

  "Lower than the chosen tier" is:
  - tier `<H>p`: stored height `< H`;
  - **Efficient:** never (Efficient is the floor);
  - **Native:** the owner playlist's `options["quality"]` is not `"native"`
    (knowing more would need a YouTube read).
  **Audio (owner decision):** when "Keep high-quality audio" is ticked and a
  shared file was stored without it (the owner playlist's
  `options["preserve_audio"]` is false, or the stored audio format is below
  what preserve-audio selects), the video joins the same group, its row
  naming the reason ("720p, standard audio" / "standard audio"). Upgrade
  re-downloads it with the better audio under the §4 replace-in-place rules.
  The tier is chosen on the same page, so the group updates as the tier
  changes (client-side from the stored heights already in the review data;
  the server re-derives it on submit). Default is **Keep**. The choice
  applies to the whole group.
- **Refresh group.** When the "Also refresh the N videos already downloaded"
  tick is on and some of those N are shared files (shared copies *or* own
  copies other playlists also use — so the notice shows on every later sync,
  not just the first add), a notice lists them:

  ```
  4 of these are shared with other playlists. Refreshing re-reads them from
  YouTube and updates their details everywhere they appear.
  [Refresh all]  [Skip the shared ones]
  ```

  These replace the single Download button while the notice is shown (or are
  a radio pair beside it — builder's call on the control). Skipping still
  creates the references, using the stored details.
- An **upgrade job** (`create_probe(upgrade_height=...)`) is an explicit
  upgrade, so it needs no Keep/Upgrade choice; but its review adds a line for
  shared files below the height: "N of these are also in other playlists
  (*X*, *Y*); they get the upgrade too." *(Design call: keeps the anti-goal
  "never replace a shared file unseen" without adding a control.)*

### 3. Writing a reference (no upgrade, no refresh)

For a shared copy, the download step creates the new playlist's video dir the
way `Library.create_playlist` does for a same-library reference
(`library.py:1640-1700`): copy the source video dir without `audio/`, `*.part`,
`*.tmp`; set `meta["playlist"]` to the new playlist id/title/index; keep
`files.media` pointing at the owner's file; take a changed title from the
listing as `_keep_existing` does. Result status `skipped` with the existing
size (so the job's "already on disk" total includes them), entry
`available=True`. Index refresh as for any new video.

This is shared code, not a copy: extract one helper used by both
`create_playlist` and the download path.

### 4. Upgrading, re-downloading or refreshing a shared file

**Refresh never re-downloads media** (as today for own copies): a refreshed
shared copy re-reads details and is then written as a reference (§3) with the
fresh details; no media is fetched. Only an **upgrade** (quality group
"Upgrade", an upgrade job) or a **forced re-download** fetches media.

When new media is fetched for a **shared file** — from any playlist, owner or
not, shared copy or own copy — it replaces **the one shared file**. This is
a general publish path for any file with more than one reference, not only
for the first add; `publish_download` routes there whenever the old file has
other references (today it would fork a second copy):

- the staged file is published into the **owner's** folder (as if the owner
  downloaded it), the owner's `files.media` updated;
- every other `meta.json` with the old ref is repointed to the new ref in the
  same journalled batch (the extension may change, e.g. `.webm` → `.mp4`);
  the old file and its `.srt` siblings are then removed;
- the downloading playlist's own entry is written as a reference (§3) with
  the fresh details.

A refresh of a shared file updates the metadata (description, thumbnail,
transcripts, extra audio) of the **downloading** playlist's entry; transcripts
(`.srt` beside the media) and alternate audio (beside the owner's
`meta.json`) are shared by nature, so they update for every playlist. Other
playlists' per-entry details (description, thumbnail) are left as they are.

`publish_download`'s current "delete previous unless referenced" rule stays
for own copies; the shared path must not leave the old file referenced nor
delete it while still referenced.

### 5. Concurrency

Two jobs on one library can reach the same video id (e.g. adding PL2 while
PL1 is still downloading). A per-library, per-video-id in-flight registry
(held for the download + publish of one video):

- the second job, finding the id in flight, waits for it to finish, then
  re-checks the media index and writes a reference (§3);
- if the first attempt failed, the waiting job downloads it itself.

**At review time** too: a video queued or downloading in another job on the
same library is not read from YouTube; the review lists it as "being
downloaded by another job", counts it like an existing copy, and the download
step then waits and references it as above. The registry therefore holds the
queued video ids of every active job on the library, not just the one in
flight. *(Design call: honours "no extra reads for shared videos" in the
PL1-still-downloading case.)*

The download-time re-check also covers a video that arrived in the library
after the review was made. The partial dir is already keyed by video id
(`layout.partial_dir(item.id)`), so this also removes a latent clash between
two jobs writing the same partial.

### 6. Removal, moves, sync

No new rules: the existing owner hand-off, move and orphan logic already scan
all `meta.json` refs regardless of playlist kind. A later sync of the new
playlist finds its entry through `find_media` on the ref and treats it as an
own copy. Tests must still cover these with YouTube-kind playlists (see
below), since today they are only tested with local playlists.

## Tests (beyond the existing xfails)

- review: shared copy listed with source playlist and height, excluded from
  sizes, counted in `existing_count`;
- quality group per tier (`<H>p`, Efficient, Native rule), Keep vs Upgrade;
  Upgrade replaces the owner's file in place, repoints all refs, removes the
  old file, both playlists play the new file;
- refresh group: Refresh all re-reads shared ones; Skip leaves them unread
  but referenced;
- upgrade job (`upgrade_height`) reads a shared copy below the height;
- removing PL1 (owner) after PL2 referenced its file hands the file to PL2;
  removing PL2 leaves PL1's file;
- concurrency: two jobs, one video id — one download, one reference;
  first fails → second downloads;
- crash between publish and ref rewrite recovers on next start.

### Crash safety *(design call)*

Renames alone cannot express "point every ref at a new file with a different
extension" (a rename moves the old file to where the refs go). So the
replace-in-place publish keeps `rename-journal.json` untouched and writes its
own small journal, `<meta_root>/.ytopreplace-<id>.json` (`{owner, old, new}`),
in the pattern of the move journals. Recovery: if `new` exists, repoint
`old -> new` everywhere and delete the old file; else drop the journal. An
older ytop ignores the file (dot-names are skipped), so its worst case is two
referenced copies — wasted space, never a lost or dangling file.

## Docs

Update `docs/web.md` (playlist kinds §, review §, shared-media notes) and the
README's "Videos already downloaded" line to say videos already anywhere in
the library are reused.

## Left to the builder

- Exact control for the refresh choice (button pair vs radio) and the quality
  choice wording, within the behaviour above.
- How the media index is cached per job (built once in the probe, refreshed
  at download start vs per item).
- Whether single-video adds (`add_video`) also reuse a shared copy — the same
  helper makes it cheap; include it if it falls out naturally, otherwise
  leave a follow-up issue.
- Where the in-flight registry lives (`JobManager` vs a module-level map keyed
  by library id).
