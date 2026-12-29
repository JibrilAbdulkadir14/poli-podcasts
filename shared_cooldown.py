"""Share 12-hour Spotify rate-limit cooldowns across all three podcast workflows.

Only public GitHub artifact/run metadata and optional SPOTIFY_COOLDOWN_UNTIL
are read. Artifact content contains only an epoch timestamp. No Spotify API
call, token, listening data, or extra secret is required.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PEERS = {
    "JibrilAbdulkadir14/WTJplaylistsync": 1434828649,
    "JibrilAbdulkadir14/general-podcast-automation": 1436382583,
    "JibrilAbdulkadir14/poli-podcasts": 1436390132,
}
COOLDOWN_HOURS = 12
COOLDOWN_SECONDS = COOLDOWN_HOURS * 3600
ROLLOUT_UNTIL = 1797664465
STATE_PATH = Path(".spotify-run-state.json")
MARKER_FILE = "spotify-cooldown-marker.json"
PREFIX = "spotify-cooldown-v1-until-"
MARKER_NAME = re.compile(r"spotify-cooldown-v1-until-([0-9]+)-[0-9]+-[0-9]+")
PAGE_SIZE = 100


class CooldownStateError(Exception):
    pass


def epoch(value):
    if type(value) is not int or value < 0:
        raise CooldownStateError("invalid cooldown or check timestamp")
    return value


def parse_env_cooldown(raw):
    """Parse optional SPOTIFY_COOLDOWN_UNTIL (epoch seconds or ISO-8601 UTC)."""
    if not raw or not isinstance(raw, str):
        return 0
    cleaned = raw.strip()
    if not cleaned:
        return 0
    if cleaned.isdigit():
        return int(cleaned)
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise CooldownStateError("invalid SPOTIFY_COOLDOWN_UNTIL timestamp") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, math.ceil(dt.timestamp()))


def read_state(path):
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    state = json.loads(raw)
    if not isinstance(state, dict):
        raise CooldownStateError("invalid local cooldown state")
    return state


def write_json(path, obj):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(obj), encoding="utf-8")
    temp.replace(path)


def save_local_deadline(path, until):
    state = read_state(path)
    state["cooldown_until"] = max(epoch(state.get("cooldown_until", 0)), until)
    write_json(path, state)
    return state["cooldown_until"]


def record_rate_limit(wait, state_path):
    """Record a unified 12-hour shared cooldown on terminal HTTP 429."""
    if not state_path:
        return
    path = Path(state_path)
    now = time.time()
    # Cap Spotify's Retry-After to 12 hours and enforce a 12-hour recovery window
    # across all three podcast repositories (matching collection sync repos).
    bounded_wait = COOLDOWN_SECONDS if wait <= 0 else min(max(wait, COOLDOWN_SECONDS), COOLDOWN_SECONDS)
    until = math.ceil(now + bounded_wait)
    max_until = math.ceil(now + COOLDOWN_SECONDS)
    marker = path.with_name(MARKER_FILE)
    try:
        prev_marker = min(epoch(read_state(marker).get("cooldown_until", 0)), max_until)
        until = max(until, prev_marker)
        write_json(marker, {"cooldown_until": until})
    except (OSError, ValueError, CooldownStateError):
        print("WARNING: Could not save the Spotify cooldown publication marker.", file=sys.stderr)
    try:
        state = read_state(path)
        prev_state = min(epoch(state.get("cooldown_until", 0)), max_until)
        state["cooldown_until"] = max(prev_state, until)
        write_json(path, state)
    except (OSError, ValueError, CooldownStateError):
        print("WARNING: Could not persist local Spotify cooldown; publication will use its marker.", file=sys.stderr)


def _github_get_json(url):
    token = (os.environ.get("GH_COOLDOWN_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    base_headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
        "User-Agent": "podcast-shared-cooldown",
        "Cache-Control": "no-cache",
    }
    modes = [True, False] if token else [False]
    last_exc = None
    for use_token in modes:
        headers = dict(base_headers)
        if use_token:
            headers["Authorization"] = f"Bearer {token}"
        for attempt in range(3):
            request = Request(url, headers=headers)
            try:
                with urlopen(request, timeout=15) as response:
                    return json.load(response)
            except HTTPError as exc:
                last_exc = exc
                if use_token and exc.code in (401, 403):
                    break
                if exc.code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep(1 + attempt)
                    continue
                raise
            except URLError as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1 + attempt)
                    continue
                raise
    if last_exc is not None:
        raise last_exc
    raise CooldownStateError("GitHub metadata request failed")


def fetch_page(repo, page):
    url = f"https://api.github.com/repos/{repo}/actions/artifacts?per_page={PAGE_SIZE}&page={page}"
    return _github_get_json(url)


def fetch_active_runs(repo):
    url = f"https://api.github.com/repos/{repo}/actions/runs?status=in_progress&per_page=5"
    return _github_get_json(url)


def active_peer_run(current_repo, fetch_runs=fetch_active_runs):
    """Return sibling repo name if another podcast sync is currently running."""
    current_norm = (current_repo or "").strip().lower()
    for repo, repo_id in PEERS.items():
        if repo.lower() == current_norm:
            continue
        try:
            payload = fetch_runs(repo)
        except (OSError, URLError, ValueError):
            continue
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            continue
        for run in runs:
            if not isinstance(run, dict):
                continue
            if run.get("event") not in ("schedule", "workflow_dispatch"):
                continue
            if run.get("head_branch") != "main":
                continue
            head_repo = run.get("head_repository")
            if isinstance(head_repo, dict) and head_repo.get("id") not in (None, repo_id):
                continue
            return repo
    return ""


def peer_deadline(repo, repo_id, fetch):
    """Read all artifact pages. Incomplete/unavailable data cannot allow Spotify."""
    page = 1
    total = None
    seen = set()
    until = 0
    while True:
        payload = fetch(repo, page)
        if not isinstance(payload, dict) or type(payload.get("total_count")) is not int:
            raise CooldownStateError("invalid GitHub artifact list")
        count = payload["total_count"]
        artifacts = payload.get("artifacts")
        if count < 0 or not isinstance(artifacts, list) or len(artifacts) > PAGE_SIZE:
            raise CooldownStateError("invalid GitHub artifact page")
        if total is None:
            total = count
        elif total != count:
            raise CooldownStateError("GitHub artifacts changed during pagination")
        for artifact in artifacts:
            if not isinstance(artifact, dict) or type(artifact.get("id")) is not int:
                raise CooldownStateError("invalid GitHub artifact metadata")
            aid = artifact["id"]
            if aid in seen:
                raise CooldownStateError("duplicate GitHub artifact page")
            seen.add(aid)
            name = artifact.get("name")
            if not isinstance(name, str):
                raise CooldownStateError("invalid GitHub artifact name")
            if not name.startswith(PREFIX):
                continue
            run = artifact.get("workflow_run")
            if not isinstance(run, dict):
                raise CooldownStateError("cooldown artifact lacks origin metadata")
            if (run.get("repository_id") != repo_id or run.get("head_repository_id") != repo_id
                    or run.get("head_branch") != "main"):
                continue
            match = MARKER_NAME.fullmatch(name)
            if not match:
                raise CooldownStateError("invalid trusted cooldown artifact name")
            until = max(until, epoch(int(match.group(1))))
        if len(seen) == total:
            return until
        if len(seen) > total or len(artifacts) != PAGE_SIZE:
            raise CooldownStateError("incomplete GitHub artifact list")
        page += 1


def shared_deadline(fetch=fetch_page):
    return max(peer_deadline(repo, rid, fetch) for repo, rid in PEERS.items())


def cap_auto_deadline(deadline, now):
    """Cap automatic HTTP 429 cooldowns to 12 hours instead of 24+ hours."""
    if deadline <= now:
        return deadline
    return min(deadline, now + COOLDOWN_SECONDS)


def decision(phase, event, state_path=STATE_PATH, now=None, fetch=fetch_page,
             current_repo=None, fetch_runs=None):
    """Return a reason to skip, or empty string to permit the Spotify phase."""
    if phase == "preflight":
        return "Code validation only: a push never automatically makes Spotify requests."
    if phase not in ("check", "sync") or event not in ("schedule", "workflow_dispatch"):
        return "Unknown workflow phase or event; refusing to access Spotify."
    if event == "workflow_dispatch" and os.environ.get("IGNORE_COOLDOWN", "").lower() == "true":
        return ""
    now = int(time.time()) if now is None else now
    try:
        env_until = parse_env_cooldown(os.environ.get("SPOTIFY_COOLDOWN_UNTIL", ""))
        if env_until > now:
            end = datetime.fromtimestamp(env_until, timezone.utc).isoformat()
            return f"Configured SPOTIFY_COOLDOWN_UNTIL active until {end} ({env_until - now} seconds remaining)."

        state = read_state(state_path)
        local = cap_auto_deadline(epoch(state.get("cooldown_until", 0)), now)
        last_check = epoch(state.get("last_check_success", 0))
        until = max(local, ROLLOUT_UNTIL)
        if until <= now:
            peer_max = cap_auto_deadline(shared_deadline(fetch), now)
            until = max(until, peer_max)
        if until > now:
            save_local_deadline(state_path, until)
            end = datetime.fromtimestamp(until, timezone.utc).isoformat()
            return f"Shared 12h Spotify cooldown until {end} ({until - now} seconds remaining)."

        if event == "schedule":
            repo_name = current_repo if current_repo is not None else os.environ.get("GITHUB_REPOSITORY", "")
            runs_fn = fetch_runs if fetch_runs is not None else (fetch_active_runs if fetch is fetch_page else None)
            if repo_name and runs_fn is not None:
                busy_peer = active_peer_run(repo_name, runs_fn)
                if busy_peer:
                    return f"Sibling podcast repository {busy_peer} currently has a sync in progress; deferring safely."

        if phase == "sync" and event == "schedule" and not (0 <= now - last_check <= 7200):
            return "No successful Spotify check in the preceding two hours; skipping this sync safely."
    except (OSError, URLError, ValueError, OverflowError, CooldownStateError) as exc:
        return f"Shared Spotify cooldown could not be verified ({type(exc).__name__}); skipping safely."
    return ""


def append_output(key, value):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"{key}={value}\n")


def gate():
    reason = decision(os.environ["PHASE"], os.environ["EVENT_NAME"])
    append_output("skip", "true" if reason else "false")
    if reason:
        print("SYNC DEFERRED:", reason)
        if "could not be verified" in reason:
            print("::warning::Shared Spotify cooldown lookup was unavailable; no Spotify access.")
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write("## Spotify access deferred\n\n" + reason
                      + "\nNo Spotify requests or playlist writes were made during this phase.\n")


def prepare_publication(state_path=STATE_PATH, now=None):
    """Publish only an active 12h-capped deadline, never the cached file or last check."""
    marker = state_path.with_name(MARKER_FILE)
    now = int(time.time()) if now is None else now
    deadlines = []
    errors = []
    for path in (marker, state_path):
        try:
            deadlines.append(epoch(read_state(path).get("cooldown_until", 0)))
        except (OSError, ValueError, CooldownStateError) as exc:
            errors.append(exc)
    until = cap_auto_deadline(max(deadlines, default=0), now)
    if until <= now:
        if errors:
            raise CooldownStateError("could not read cooldown for publication") from errors[0]
        return 0
    write_json(marker, {"cooldown_until": until})
    return until


def publish():
    until = prepare_publication()
    append_output("until", str(until))
    append_output("publish", "true" if until else "false")
    if until:
        print(f"Publishing shared 12h Spotify cooldown deadline: {until}")


if __name__ == "__main__":
    commands = {"gate": gate, "publish": publish}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise SystemExit("Usage: python shared_cooldown.py {gate|publish}")
    commands[sys.argv[1]]()
