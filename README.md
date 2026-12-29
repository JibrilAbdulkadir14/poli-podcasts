# poli sci podcast sync

This repository independently synchronizes the [Politics Spotify playlist](https://open.spotify.com/playlist/47qxeTou9y8CP9mlQOttIZ) using the GitHub Actions workflow at [`.github/workflows/politics-sync.yml`](.github/workflows/politics-sync.yml). The active show list is stored in [`podcast_config.json`](podcast_config.json).

## Schedule (Calgary time, `America/Edmonton`)

- **Sunday morning (`6:00 AM` check, `7:00 AM` live sync):** Lightweight read-only check at **6:00 AM**, followed at **7:00 AM** by the live sync, newest-first sorting pass, and full-history IHIP News reconciliation (`--scheduled-morning`).
- **Routine runs — Mon–Sat mornings & daily evenings (`6:43 AM` / `6:43 PM` check, `7:43 AM` / `7:43 PM` live sync):** Lightweight read-only check followed one hour later by the live sync and newest-first sorting attempt (staggered off `:00`), provided the earlier check succeeded and Spotify is not in cooldown; evening runs use the recent IHIP window.
- **Manual run:** GitHub **Actions → Politics podcast sync → Run workflow**. A push to `main` affecting tracked workflow/code/config files runs offline preflight tests **only**; it does not access Spotify.

GitHub-hosted schedules can be delayed. The workflow uses `America/Edmonton` for the local schedule.

## What the automation does

The live sync scans the playlist and each configured podcast. Routine runs read IHIP News episodes covering at least the past seven days, plus an older boundary page; Sunday morning it attempts its full history. All other configured shows are scanned in full at their existing twice-daily times. This reduces routine requests while preserving a weekly attempt to reconcile older IHIP listening progress. It then:

- Adds playable **unplayed** and **in-progress** episodes that are missing, inserting newly added episodes **newest-first at the top** even while historical sorting remains incomplete. The insertion requires no extra Spotify API calls.
- Removes **fully played** managed episodes and repairs managed duplicates within the scanned scope. Older IHIP episodes are reconciled during full-history runs.
- Leaves unrelated playlist entries alone.
- Reads the playlist again to verify membership after changes.
- Attempts to put episodes **newest first across all podcasts**, not grouped by creator.

For safety and Spotify rate limits, sorting is limited to **20 reorder moves per live sync** (**7:00 AM on Sundays**, **7:43 AM Mon–Sat**, and **7:43 PM daily**). Historical newest-first sorting continues across routine scheduled syncs; **Sunday morning is not the only sorting opportunity**. The Sunday full-history IHIP News scan is for complete membership reconciliation, not a special unlimited sort. When the 20-move limit is reached without finishing the full order, the live sync now exits successfully after verifying the actual reorder moves, but explicitly reports `"ordered": false` and `"sorting_status": "in_progress"`. Only a fully sorted playlist reports `"ordered": true` and `"sorting_status": "complete"`. Genuine Spotify HTTP errors, unsafe snapshot changes, failed audit checks, and inconsistent reorder results continue to fail the workflow. The snapshot-checked membership audit is reused for sorting, avoiding a redundant full playlist read; the finished sort is independently reread and verified. If the audit detects a concurrent playlist change, it retries the **read-only membership audit once** (never repeating episode additions/removals); a second change aborts sorting rather than use stale positions. The extra playlist read happens only when a snapshot changes. A recent-only run reports `scanned_scope_verified` separately and does not claim full membership verification. Treat newest-first sorting as complete only when a completed live run explicitly reports `"ordered": true`, `"full_catalog_scan": true`, and `"verified": true`.

Each successful live sort also reports a `sort_progress` object in its JSON logs and a **Sorting backlog** line in GitHub's Step Summary: `moves_completed` is confirmed by the independent playlist-order read, while `estimated_moves_before`, `estimated_moves_remaining`, `estimated_moves_reduced`, and `trend` describe the local greedy sorting plan. These estimates are computed **in memory from existing playlist reads**, require **no extra Spotify API calls**, and reflect the currently saved playlist; they can increase between scheduled runs if new episodes arrive or existing ones change. `trend` is `shrinking`, `stalled`, `growing`, or `complete`, comparing before and after within a single successful run. The estimate is a planning measure, not a guaranteed count of future requests. Keep `ordered: true` and `verified: true` as the strict live completion criteria.

Unknown playback state, incomplete catalog scans, invalid credentials, and failed verification can stop the run. Spotify-requested cooldowns can safely defer checks and syncs without touching the playlist.

## Configured playlist and shows

The following are the **10** currently configured shows. To change the list, edit `podcast_config.json` (not the README). 
```json
{
  "name": "Politics podcast",
  "playlist_id": "47qxeTou9y8CP9mlQOttIZ",
  "shows": {
    "30CG2yb1mBN9ahkaZUKT69": "Left In The Attic",
    "4gnbg5moE7d882Ag5Yhiz2": "IHIP News",
    "5HYmraLuzUrzy7yX5mzMLB": "I've Had It",
    "2po3b2uU76tfZ59K0Tqm3V": "Seamossgirlies",
    "3aM90v8H0DOqkAQaHsSAY2": "Critical Babe Theory",
    "3tmYU34mCKNjJrpsE2uDcB": "Hasan Minhaj Doesn't Know",
    "3kgamV3lbZIGIHW2H0XUTR": "The Tara Palmeri Show",
    "54XamSLDhv579AvZJzK6Bd": "The Majority Report with Sam Seder",
    "5OGGuJD0txpWV0QOETTcjU": "The Kyle Kulinski Show",
    "487MuxJs1ADDlA1bXiYy90": "Citations Needed"
  }
}
```

## Running a safe test

1. Open [Politics podcast sync in GitHub Actions](https://github.com/JibrilAbdulkadir14/political-podcats/actions/workflows/politics-sync.yml).
2. Choose **Run workflow** on `main`.
3. Keep **`dry_run = true`**, **`verify_only = false`**, and **`check_only = false`** to preview counts, additions/removals, and sorting **without making playlist changes**. Select **`full_history = true`** to include all older IHIP episodes.
4. Review the job summary/logs to verify that all 10 shows were scanned, including The Majority Report with Sam Seder, The Kyle Kulinski Show, and Citations Needed. A green run alone does not confirm a Spotify scan if access was deferred due to cooldown.

For a read-only full membership-and-ordering audit, select `verify_only = true`; it always scans the full history and may fail if sorting is still in progress. Select `check_only = true` for the lightweight read-only check. Uncheck `dry_run` only when intentionally requesting a manual live sync.

## Spotify authorization

The workflow uses repository-secret `SPOTIFY_REFRESH_TOKEN` with the existing dedicated Spotify client ID `08d9092293aa43f398d569b4aec930eb`. It expects scopes `playlist-read-private playlist-read-collaborative playlist-modify-private playlist-modify-public user-read-playback-position`.

**Adding a show to `podcast_config.json` does not require a new Spotify app or a new authorization** if the existing token remains valid. Never commit or share the refresh token. Spotify Premium and API authorization must remain valid; reauthorize only if a run reports invalid/revoked credentials.

## GitHub notifications

In GitHub notification settings, enable **Actions → Email** and leave **Only notify for failed workflows** unchecked to receive applicable workflow completion notifications. Delivery should be checked in the mailbox; a successful workflow status is not proof an email was delivered.

## Local tests

Run `python -m unittest -v` to test the code offline. These tests do not establish that the live Spotify connection works.

## Shared Spotify API cooldown

WTJ, Tech & Life Pods and Politics now check one shared cooldown before
any scheduled or GitHub Actions manual Spotify check/sync. A long HTTP 429
(or exhausted short retry) immediately stops the affected run and records
Spotify's Retry-After deadline in the local cache. A post-run step publishes
only that Unix timestamp as a named GitHub Actions artifact, even when the
Spotify step failed. The next workflow reads the public artifact metadata
from all three repositories and honors the latest active deadline. No extra
Spotify requests, new GitHub secret, credential, or listening data is shared.

During a cooldown, scheduled workflows may still appear in Actions, but their
Spotify steps are skipped with a clear deferred summary. If GitHub cooldown
metadata cannot be checked, the workflow defers rather than risk Spotify
requests. When the deadline has passed, the next normal scheduled read-only
check can run; scheduled writes still require a successful recent check.
The original schedules, short Retry-After handling, playlist audit and sorting
rules remain unchanged. An already-running job cannot be remotely cancelled
by this mechanism; any later invocation checks before starting Spotify access.
Keep the three repositories public for these unauthenticated metadata reads;
if their visibility changes, the guard will safely defer until access is restored.
Push-triggered preflight runs remain offline and do not publish cooldown markers.


## Automatic playlist capacity cleanup

The existing scheduled sync (never the read-only check) retires the oldest 1,000 distinct podcast episodes by release date at 9,000 episodes, preserving all other items in the capacity action. The normal played-episode cleanup and newest-first sync continue separately. If metadata is missing, duplicated or ambiguous, the capacity action defers rather than guessing. Additions are capped at the threshold; a fixed pending batch is saved in the existing workflow cache before deleting and independently verified. Retired episode hashes prevent ordinary catalog scans from re-adding them while the cache is retained. GitHub caches can expire or be deleted; preserve this state and do not manually delete the cache. The report shows usage and free space against the 8,000 target and remaining headroom until 9,000. No credentials or raw episode IDs are logged or committed.
