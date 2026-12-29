"""Bounded playlist retention; no credentials or raw episode IDs in state/logs."""
from collections import Counter
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import re

from shared_cooldown import read_state, write_json

TARGET = 8000
TRIGGER = 9000
BATCH = 1000
PREFIX = "spotify:episode:"


def item(entry):
    if not isinstance(entry, dict):
        return {}
    value = entry.get("item") or entry.get("track") or {}
    return value if isinstance(value, dict) else {}


def uri(entry):
    return item(entry).get("uri")


def episode_count(entries):
    return sum(isinstance(uri(e), str) and uri(e).startswith(PREFIX) for e in entries)


def capacity_info(total):
    return {"episodes": total, "target": TARGET, "trigger": TRIGGER,
            "used_percent": round(total / TARGET * 100, 2),
            "remaining_percent": round(max(0, TARGET-total) / TARGET * 100, 2),
            "remaining_to_target": max(0, TARGET-total),
            "remaining_to_cleanup": max(0, TRIGGER-total)}


def capacity_line(total):
    c = capacity_info(total)
    return (f"Capacity: {total:,}/{TARGET:,} ({c['used_percent']:.2f}% used; "
            f"{c['remaining_percent']:.2f}% remaining to target; "
            f"{c['remaining_to_target']:,} episode slots to target; "
            f"{c['remaining_to_cleanup']:,} until the {TRIGGER:,} cleanup trigger).")


def digest(value):
    return sha256(value.encode()).hexdigest()


def snapshot(client, playlist):
    value = client.request("GET", f"/playlists/{playlist}").get("snapshot_id")
    if not isinstance(value, str) or not value:
        raise ValueError("Capacity cleanup requires a valid playlist snapshot.")
    return value


def stable_read(client, playlist):
    first = snapshot(client, playlist)
    entries = list(client.pages(f"/playlists/{playlist}/items", additional_types="track,episode"))
    if snapshot(client, playlist) != first:
        raise ValueError("Playlist changed during capacity scan; no capacity deletion performed.")
    return entries, first


def date_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def oldest(entries, catalogs):
    """Only a full, unambiguous list of distinct, dated episodes can be pruned."""
    meta = {u: e for episodes in catalogs.values() for u, e in episodes.items()}
    found = {}
    for entry in entries:
        u = uri(entry)
        if not isinstance(u, str):
            return None  # Unknown placeholder could be older than any known episode.
        if not u.startswith(PREFIX):
            continue
        if u in found:
            return None  # URI-based deletion could remove multiple copies.
        first = date_key(item(entry).get("release_date"))
        second = date_key(meta.get(u, {}).get("release_date"))
        if first and second and first != second:
            return None
        release = first or second
        if release is None:
            return None
        found[u] = release
    if len(found) < TRIGGER:
        return None
    return sorted(found, key=lambda u: (found[u], u))[:BATCH]


class Retention:
    def __init__(self, path, playlist):
        self.path = Path(path) if path else None
        self.playlist = playlist
        self.retired = set()
        self.pending = set()
        if self.path:
            obj = read_state(self.path).get("capacity_retention")
            if obj is not None:
                if not isinstance(obj, dict) or obj.get("playlist") != digest(playlist):
                    raise ValueError("Capacity state belongs to a different playlist.")
                for key in ("retired", "pending"):
                    values = obj.get(key)
                    if (not isinstance(values, list) or len(values) != len(set(values))
                            or any(not isinstance(v, str) or not re.fullmatch(r"[a-f0-9]{64}", v) for v in values)):
                        raise ValueError("Capacity state is invalid; refusing playlist writes.")
                    setattr(self, key, set(values))
                if not self.pending <= self.retired or len(self.pending) not in (0, BATCH):
                    raise ValueError("Capacity state has an invalid pending batch.")

    @classmethod
    def from_env(cls, playlist):
        return cls(os.environ.get("SPOTIFY_STATE_FILE"), playlist)

    def save(self):
        state = read_state(self.path)
        state["capacity_retention"] = {"playlist": digest(self.playlist),
                                       "retired": sorted(self.retired), "pending": sorted(self.pending)}
        write_json(self.path, state)

    def suppressed(self, value):
        return digest(value) in self.retired

    def due(self, entries):
        return self.path is not None and (bool(self.pending) or episode_count(entries) >= TRIGGER)

    def cleanup(self, client, entries, catalogs, *, preview=False):
        """Retire precisely one fixed batch; restart the same batch if interrupted."""
        if not self.due(entries):
            return entries, None, 0, "not_due"
        if preview:
            selection = oldest(entries, catalogs) if not self.pending else None
            return entries, None, 0, ("pending" if self.pending else "preview" if selection else "deferred_metadata")
        entries, current_snapshot = stable_read(client, self.playlist)
        if not self.pending:
            selection = oldest(entries, catalogs)
            if not selection:
                return entries, current_snapshot, 0, "deferred_metadata"
            self.pending = {digest(u) for u in selection}
            self.retired.update(self.pending)
            self.save()  # Persist fixed batch before first write.
        requested = [u for e in entries if isinstance((u := uri(e)), str) and digest(u) in self.pending]
        if any(not u.startswith(PREFIX) for u in requested) or len(requested) != len(set(requested)):
            raise ValueError("Capacity batch has duplicate or non-episode entries; refusing deletion.")
        expected = Counter(uri(e) for e in entries)
        for u in requested:
            expected[u] -= 1
            if not expected[u]:
                del expected[u]
        if snapshot(client, self.playlist) != current_snapshot:
            raise ValueError("Playlist changed before capacity deletion; fixed batch retained for later retry.")
        for offset in range(0, len(requested), 100):
            resp = client.request("DELETE", f"/playlists/{self.playlist}/items",
                                  body={"items": [{"uri": u} for u in requested[offset:offset+100]],
                                        "snapshot_id": current_snapshot})
            current_snapshot = resp.get("snapshot_id") if isinstance(resp, dict) else None
            if not isinstance(current_snapshot, str) or not current_snapshot:
                raise ValueError("Capacity deletion did not return a snapshot; fixed batch retained for verification.")
        after, final_snapshot = stable_read(client, self.playlist)
        if Counter(uri(e) for e in after) != expected:
            raise ValueError("Capacity cleanup verification failed; fixed batch retained, no new batch selected.")
        self.pending.clear()
        self.save()
        return after, final_snapshot, len(requested), "completed"


def limit_additions(plan, entries, retention, catalogs, *, already_cleaned=False):
    # Cap the normal additions at the threshold, allowing a crossing cleanup.
    # After a cleanup, reserve any further threshold crossing for another run.
    if not retention.path:
        return 0
    removing = set(plan["remove"])
    remaining = sum(isinstance(uri(e), str) and uri(e).startswith(PREFIX)
                    and uri(e) not in removing for e in entries)
    ceiling = TARGET if already_cleaned else TRIGGER
    budget = max(0, ceiling - remaining, sum(u in plan["duplicates"] for u in plan["add"]))
    if len(plan["add"]) <= budget:
        return 0
    # If constrained, repair duplicates first, then prioritize newest releases globally.
    meta = {u: e for episodes in catalogs.values() for u, e in episodes.items()}
    add = sorted(plan["add"], key=lambda u: (u in plan["duplicates"],
                 date_key(meta.get(u, {}).get("release_date")) or date.min, u), reverse=True)
    deferred = add[budget:]
    plan["add"] = add[:budget]
    plan["desired"].difference_update(deferred)
    return len(deferred)
