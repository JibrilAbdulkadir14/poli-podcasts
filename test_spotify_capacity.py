import copy
from datetime import date, timedelta
import inspect
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import contextlib
import io

import spotify_capacity as cap
import verified_sync as sync

CONFIG = {"name": "Capacity test", "playlist_id": "test-only", "shows": {"show": "Test"}}

def episode(i):
    return {"uri": f"spotify:episode:fake{i:05d}",
            "release_date": (date(2000, 1, 1) + timedelta(days=i)).isoformat(),
            "resume_point": {"fully_played": False, "resume_position_ms": 0},
            "is_playable": True}

def entries(n):
    return [{"item": episode(i)} for i in reversed(range(n))]

class FakeClient:
    def __init__(self, current, catalog=None):
        self.entries = copy.deepcopy(current)
        self.catalog = copy.deepcopy(catalog or [cap.item(e) for e in current
                                                 if str(cap.uri(e)).startswith(cap.PREFIX)])
        self.rev = 0
        self.deletes = []
        self.posts = []
        self.fail_after = None
        self.drop = False

    def pages(self, path, **params):
        if path.startswith("/playlists/"):
            return iter(copy.deepcopy(self.entries))
        return iter(copy.deepcopy(self.catalog))

    def request(self, method, path, *, body=None, params=None):
        if method == "GET":
            return {"snapshot_id": str(self.rev)}
        if method == "DELETE":
            if self.fail_after is not None and len(self.deletes) >= self.fail_after:
                raise RuntimeError("simulated stop")
            if body.get("snapshot_id") is not None:
                assert body["snapshot_id"] == str(self.rev)
            batch = [r["uri"] for r in body["items"]]
            self.deletes.append(batch)
            if not self.drop:
                self.entries = [e for e in self.entries if cap.uri(e) not in batch]
        elif method == "POST":
            self.posts.append(body["uris"])
            values = {e["uri"]: e for e in self.catalog}
            new = [{"item": values[u]} for u in body["uris"]]
            if body.get("position") == 0:
                self.entries = new + self.entries
            else:
                self.entries.extend(new)
        else:
            raise AssertionError(method)
        self.rev += 1
        return {"snapshot_id": str(self.rev)}

class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state.json"
        self.state.write_text('{"last_check_success": 123}')
        self.env = patch.dict(os.environ, {"SPOTIFY_STATE_FILE": str(self.state)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_sync(self, client, **kwargs):
        if "full_history" in inspect.signature(sync.reconcile).parameters:
            kwargs["full_history"] = True
        with contextlib.redirect_stdout(io.StringIO()):
            return sync.reconcile(client, CONFIG, **kwargs)

    def test_8999_no_capacity_delete(self):
        c = FakeClient(entries(8999))
        result = self.run_sync(c)
        self.assertEqual(result["capacity"]["episodes"], 8999)
        self.assertEqual(c.deletes, [])
        self.assertEqual(c.posts, [])

    def test_exactly_oldest_1000_at_9000_preserve_music_and_no_readd(self):
        music = {"item": {"uri": "spotify:track:keep_music"}}
        c = FakeClient(entries(9000) + [music])
        result = self.run_sync(c)
        expected = {episode(i)["uri"] for i in range(1000)}
        self.assertEqual({u for batch in c.deletes for u in batch}, expected)
        self.assertEqual([len(batch) for batch in c.deletes], [100]*10)
        self.assertEqual(result["capacity"]["episodes"], 8000)
        self.assertEqual(result["capacity"]["removed_this_run"], 1000)
        self.assertIn(music, c.entries)
        self.assertEqual(c.posts, [])
        self.assertEqual({cap.uri(e) for e in c.entries if e != music},
                         {episode(i)["uri"] for i in range(1000, 9000)})
        self.assertTrue(result["verified"])
        c.deletes.clear()
        again = self.run_sync(c)
        self.assertEqual(c.deletes, [])
        self.assertEqual(c.posts, [])
        self.assertEqual(again["capacity"]["episodes"], 8000)
        self.assertEqual(json.loads(self.state.read_text())["last_check_success"], 123)
        self.assertNotIn("spotify:episode:", self.state.read_text())

    def test_crossing_from_8999_and_defer_extra_additions(self):
        # Catalog ordered newest first; represent two new episodes.
        c = FakeClient(entries(8999), [episode(i) for i in reversed(range(9001))])
        result = self.run_sync(c)
        self.assertEqual(result["capacity"]["episodes"], 8000)
        self.assertEqual(result["capacity"]["removed_this_run"], 1000)
        self.assertEqual(result["capacity"]["deferred_additions"], 1)
        self.assertEqual(sum(map(len, c.posts)), 1)
        self.assertEqual({u for b in c.deletes for u in b}, {episode(i)["uri"] for i in range(1000)})
        self.assertTrue(result["verified"])
        next_result = self.run_sync(c)
        self.assertEqual(next_result["capacity"]["episodes"], 8001)
        self.assertEqual(len(c.deletes), 10)

    def test_interrupted_batch_resumes_exactly_same_set(self):
        c = FakeClient(entries(9000))
        c.fail_after = 2
        with self.assertRaisesRegex(RuntimeError, "simulated stop"):
            self.run_sync(c)
        self.assertEqual(len(c.entries), 8800)
        self.assertEqual(len(json.loads(self.state.read_text())["capacity_retention"]["pending"]), 1000)
        c.fail_after = None
        result = self.run_sync(c)
        self.assertEqual(result["capacity"]["episodes"], 8000)
        self.assertEqual({u for b in c.deletes for u in b}, {episode(i)["uri"] for i in range(1000)})
        self.assertEqual(c.posts, [])
        self.assertEqual(json.loads(self.state.read_text())["capacity_retention"]["pending"], [])

    def test_unknown_release_date_defers_without_deleting(self):
        records = entries(9000)
        records[8]["item"].pop("release_date")
        c = FakeClient(records)
        result = self.run_sync(c)
        self.assertEqual(result["capacity"]["status"], "deferred_metadata")
        self.assertEqual(c.deletes, [])
        self.assertEqual(len(c.entries), 9000)

    def test_preview_is_read_only(self):
        c = FakeClient(entries(9000))
        result = self.run_sync(c, dry_run=True)
        self.assertEqual(result["capacity"]["status"], "preview")
        self.assertEqual(c.deletes, [])
        self.assertEqual(c.posts, [])
        self.assertNotIn("capacity_retention", self.state.read_text())

    def test_capacity_verification_rejects_dropped_delete(self):
        c = FakeClient(entries(9000))
        c.drop = True
        with self.assertRaisesRegex(ValueError, "verification failed"):
            self.run_sync(c)
        self.assertEqual(len(c.entries), 9000)
        self.assertEqual(len(json.loads(self.state.read_text())["capacity_retention"]["pending"]), 1000)

    def test_capacity_percentages(self):
        c = cap.capacity_info(4325)
        self.assertEqual(c["used_percent"], 54.06)
        self.assertEqual(c["remaining_percent"], 45.94)
        self.assertEqual(c["remaining_to_target"], 3675)
        self.assertEqual(c["remaining_to_cleanup"], 4675)

    def test_threshold_above_9000_still_only_one_batch(self):
        c = FakeClient(entries(9050))
        result = self.run_sync(c)
        self.assertEqual(result["capacity"]["episodes"], 8050)
        self.assertEqual(len(c.deletes), 10)

    def test_changed_snapshot_never_deletes(self):
        c = FakeClient(entries(9000))
        original = c.request
        def changed(method, path, **kwargs):
            response = original(method, path, **kwargs)
            if method == "GET":
                c.rev += 1
            return response
        c.request = changed
        with self.assertRaisesRegex(ValueError, "changed during capacity scan"):
            self.run_sync(c)
        self.assertEqual(c.deletes, [])

    def test_wrong_playlist_state_never_writes(self):
        self.state.write_text(json.dumps({"capacity_retention": {"playlist": "wrong",
                                     "pending": [], "retired": []}}))
        c = FakeClient(entries(9000))
        with self.assertRaisesRegex(ValueError, "different playlist"):
            self.run_sync(c)
        self.assertEqual(c.deletes, [])
        self.assertEqual(c.posts, [])

    def test_duplicate_candidate_is_not_pruned_by_capacity(self):
        records = entries(9000)
        records.append(copy.deepcopy(records[-1]))
        self.assertIsNone(cap.oldest(records, {}))

if __name__ == "__main__":
    unittest.main()
