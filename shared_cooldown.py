"""Share terminal Spotify rate-limit deadlines across the three podcast workflows.

Only public GitHub artifact metadata is read. Artifact content contains only
an epoch timestamp. No Spotify API call, token, listening data, or extra secret.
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
from urllib.error import URLError
from urllib.request import Request, urlopen

PEERS = {
    "JibrilAbdulkadir14/WTJplaylistsync": 1434828649,
    "JibrilAbdulkadir14/general-podcast-automation": 1436382583,
    "JibrilAbdulkadir14/poli-podcasts": 1436390132,
}
# The last three observed Spotify Retry-After deadlines at rollout were
# 2026-12-19 07:14:22 UTC. Protect even a manual run during migration.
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
    """Record an aborting 429 before returning control to the workflow."""
    if not state_path:
        return
    path = Path(state_path)
    # Round upward; never resume before Spotify's requested time.
    until = math.ceil(time.time() + wait) + 1
    marker = path.with_name(MARKER_FILE)
    # An independent marker survives a malformed/unwritable local state file.
    try:
        until = max(until, epoch(read_state(marker).get("cooldown_until", 0)))
        write_json(marker, {"cooldown_until": until})
    except (OSError, ValueError, CooldownStateError):
        print("WARNING: Could not save the Spotify cooldown publication marker.", file=sys.stderr)
    try:
        save_local_deadline(path, until)
    except (OSError, ValueError, CooldownStateError):
        print("WARNING: Could not persist local Spotify cooldown; publication will use its marker.", file=sys.stderr)


def fetch_page(repo, page):
    url = f"https://api.github.com/repos/{repo}/actions/artifacts?per_page={PAGE_SIZE}&page={page}"
    request = Request(url, headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
        "User-Agent": "podcast-shared-cooldown",
        "Cache-Control": "no-cache",
    })
    with urlopen(request, timeout=15) as response:
        return json.load(response)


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
            # Exclude fork/PR/other-branch artifacts; trust only the known repo's main.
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


def decision(phase, event, state_path=STATE_PATH, now=None, fetch=fetch_page):
    """Return a reason to skip, or empty string to permit the Spotify phase."""
    if phase == "preflight":
        return "Code validation only: a push never automatically makes Spotify requests."
    if phase not in ("check", "sync") or event not in ("schedule", "workflow_dispatch"):
        return "Unknown workflow phase or event; refusing to access Spotify."
    now = int(time.time()) if now is None else now
    try:
        state = read_state(state_path)
        local = epoch(state.get("cooldown_until", 0))
        last_check = epoch(state.get("last_check_success", 0))
        # A known active deadline already suffices to block access. If it expires,
        # the next invocation must still read all three peers before allowing Spotify.
        until = max(local, ROLLOUT_UNTIL)
        if until <= now:
            until = max(until, shared_deadline(fetch))
        if until > now:
            save_local_deadline(state_path, until)
            end = datetime.fromtimestamp(until, timezone.utc).isoformat()
            return f"Shared Spotify cooldown until {end} ({until - now} seconds remaining)."
        if phase == "sync" and event == "schedule" and not (0 <= now - last_check <= 7200):
            return "No successful Spotify check in the preceding two hours; skipping this sync safely."
    except (OSError, URLError, ValueError, OverflowError, CooldownStateError) as exc:
        # Type only; no response body, URL parameters, or secrets exposed.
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
    """Publish only an active deadline, never the cached file or last check."""
    marker = state_path.with_name(MARKER_FILE)
    now = int(time.time()) if now is None else now
    deadlines = []
    errors = []
    for path in (marker, state_path):
        try:
            deadlines.append(epoch(read_state(path).get("cooldown_until", 0)))
        except (OSError, ValueError, CooldownStateError) as exc:
            errors.append(exc)
    until = max(deadlines, default=0)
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
        print(f"Publishing shared Spotify cooldown deadline: {until}")


if __name__ == "__main__":
    commands = {"gate": gate, "publish": publish}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        raise SystemExit("Usage: python shared_cooldown.py {gate|publish}")
    commands[sys.argv[1]]()
