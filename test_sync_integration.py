import contextlib
import copy
from datetime import date, timedelta
import io
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

import spotify_http as http
import verified_sync as sync
from test_playlist_sort import FakeSpotify, episode, entry, display


class RateLimitTests(unittest.TestCase):
    def test_retry_after_is_honored_even_for_quota_response(self):
        error = HTTPError("https://api.spotify.com/v1/example", 429, "limited", {"Retry-After": "75"}, io.BytesIO(b'{"error":{"reason":"QUOTA_EXCEEDED"}}'))
        with patch.object(http, "urlopen", side_effect=[error, io.BytesIO(b'{"ok":true}')]) as send, patch.object(http.time, "sleep") as sleep, patch.object(http.time, "monotonic", return_value=1000000), contextlib.redirect_stdout(io.StringIO()):
            http._last_request = 0
            result = http.send_json(Request("https://api.spotify.com/v1/example"), "GET /example", sync.SyncError)
            self.assertTrue(result["ok"])
            self.assertEqual(send.call_count, 2)
            sleep.assert_any_call(75)

    def test_long_limit_stops_without_retrying_early(self):
        error = HTTPError("https://api.spotify.com/v1/example", 429, "limited", {"Retry-After": "3600"}, io.BytesIO(b"{}"))
        with patch.object(http, "urlopen", side_effect=error) as send, patch.object(http.time, "sleep"), patch.object(http.time, "monotonic", return_value=1000000):
            http._last_request = 0
            with self.assertRaisesRegex(sync.SyncError, "Retry-After=3600"):
                http.send_json(Request("https://api.spotify.com/v1/example"), "GET /example", sync.SyncError)
            self.assertEqual(send.call_count, 1)

    def test_lost_write_is_not_automatically_repeated(self):
        with patch.object(http, "urlopen", side_effect=URLError("lost")) as send, patch.object(http.time, "sleep"), patch.object(http.time, "monotonic", return_value=1000000):
            http._last_request = 0
            with self.assertRaises(sync.SyncError):
                http.send_json(Request("https://api.spotify.com/v1/example", method="POST", data=b"{}"), "POST /example", sync.SyncError)
            self.assertEqual(send.call_count, 1)

    def test_requests_are_paced(self):
        with patch.object(http, "urlopen", return_value=io.BytesIO(b"{}")), patch.object(http.time, "sleep") as sleep, patch.object(http.time, "monotonic", return_value=100):
            http._last_request = 100
            http.send_json(Request("https://api.spotify.com/v1/example"), "GET /example", sync.SyncError)
            sleep.assert_called_once_with(http.MIN_INTERVAL)


class IntegratedTests(unittest.TestCase):
    def test_sync_and_sort_reuse_single_complete_catalog_and_preserve_other_content(self):
        config = {"name": "Test", "playlist_id": "test", "shows": {"z": "Zoo", "a": "Alpha"}}
        catalogs = {"z": [episode("z-old", "2020-02-01"), episode("z-new", "2026-01-01")], "a": [episode("a-old", "2020-01-01"), episode("a-new", "2026-02-01"), episode("done", "2025", True)]}
        class Client(FakeSpotify):
            def __init__(self):
                super().__init__([entry("z-old"), entry("a-old"), entry("done"), {"item": {"uri": "spotify:track:unrelated"}}], catalogs)
                self.scanned = []
            def pages(self, path, **kwargs):
                if path.startswith("/shows/"):
                    self.scanned.append(path)
                return super().pages(path, **kwargs)
            def request(self, method, path, *, body=None, params=None):
                if method == "DELETE":
                    removes = {item["uri"] for item in body["items"]}
                    self.entries = [e for e in self.entries if sync.item_from_entry(e).get("uri") not in removes]
                    self.snapshot += 1
                    return {"snapshot_id": str(self.snapshot)}
                if method == "POST":
                    added = [{"item": {"uri": u}} for u in body["uris"]]
                    if body.get("position") == 0:
                        self.entries[:0] = added
                    else:
                        self.entries.extend(added)
                    self.snapshot += 1
                    return {"snapshot_id": str(self.snapshot)}
                return super().request(method, path, body=body, params=params)
        client = Client()
        with contextlib.redirect_stdout(io.StringIO()):
            result = sync.reconcile(client, config, sort_playlist=True)
        self.assertTrue(result["verified"])
        self.assertTrue(result["ordered"])
        self.assertEqual(client.scanned, ["/shows/z/episodes", "/shows/a/episodes"])
        self.assertEqual([display(e) for e in client.entries], ["a-new", "z-new", "z-old", "a-old", "spotify:track:unrelated"])
        moves = len(client.moves)
        with contextlib.redirect_stdout(io.StringIO()):
            sync.reconcile(client, config, sort_playlist=True)
        self.assertEqual(len(client.moves), moves)

    def test_sort_dry_run_and_verify_only_never_move_items(self):
        config = {"name": "Test", "playlist_id": "test", "shows": {"a": "Alpha"}}
        fake = FakeSpotify([entry("old"), entry("new")], {"a": [episode("old", "2020"), episode("new", "2026")]})
        preview = sync.reconcile(fake, config, dry_run=True, sort_playlist=True)
        self.assertFalse(preview["ordered"])
        with self.assertRaisesRegex(sync.SyncError, "order needs repair"):
            sync.reconcile(fake, config, verify_only=True, sort_playlist=True)
        self.assertEqual(fake.moves, [])

    def test_change_during_membership_audit_recovers_once_then_sorts(self):
        class ChangedDuringAudit(FakeSpotify):
            reads = 0
            def pages(self, path, **kwargs):
                if path == "/playlists/test/items":
                    self.reads += 1
                    if self.reads == 2:
                        self.snapshot += 1
                return super().pages(path, **kwargs)
        config = {"name": "Test", "playlist_id": "test", "shows": {"a": "Alpha"}}
        fake = ChangedDuringAudit([entry("old"), entry("new")],
                                 {"a": [episode("old", "2020"), episode("new", "2026")]})
        with contextlib.redirect_stdout(io.StringIO()):
            result = sync.reconcile(fake, config, sort_playlist=True)
        self.assertTrue(result["verified"])
        self.assertTrue(result["ordered"])
        self.assertEqual(result["audit_read_attempts"], 2)
        self.assertEqual(fake.reads, 4)  # Baseline, two audits, final sort validation.
        self.assertEqual(len(fake.moves), 1)
        self.assertEqual([display(e) for e in fake.entries], ["new", "old"])

    def test_repeated_snapshot_changes_stop_without_reordering(self):
        class ContinuallyChanging(FakeSpotify):
            reads = 0
            def pages(self, path, **kwargs):
                if path == "/playlists/test/items":
                    self.reads += 1
                    if self.reads >= 2:
                        self.snapshot += 1
                return super().pages(path, **kwargs)
        config = {"name": "Test", "playlist_id": "test", "shows": {"a": "Alpha"}}
        fake = ContinuallyChanging([entry("old"), entry("new")],
                                   {"a": [episode("old", "2020"), episode("new", "2026")]})
        with self.assertRaisesRegex(sync.SyncError, "kept changing during both"):
            sync.reconcile(fake, config, sort_playlist=True)
        self.assertEqual(fake.reads, 3)  # No unlimited retry loops.
        self.assertEqual(fake.moves, [])

    def test_audit_retry_never_repeats_episode_writes(self):
        from test_verified_sync import Client, episode as state_episode
        class ChangedAfterInsertion(Client):
            audit_reads = 0
            def pages(self, path, **kwargs):
                if path == "/playlists/test/items":
                    self.audit_reads += 1
                    if self.audit_reads == 2:
                        self.snapshot += 1
                return super().pages(path, **kwargs)
        config = {"name": "Test", "playlist_id": "test", "shows": {"managed": "Managed"}}
        fake = ChangedAfterInsertion(
            [{"item": state_episode("old", release_date="2020-01-01")}],
            [state_episode("old", release_date="2020-01-01"),
             state_episode("fresh", release_date="2026-11-17")])
        with contextlib.redirect_stdout(io.StringIO()):
            result = sync.reconcile(fake, config, sort_playlist=True)
        self.assertTrue(result["ordered"])
        self.assertEqual(result["audit_read_attempts"], 2)
        self.assertEqual(fake.audit_reads, 3)
        self.assertEqual([kind for kind, _ in fake.writes], ["POST"])
        self.assertEqual(fake.writes[0][1]["position"], 0)

    def test_stale_metadata_snapshot_immediately_after_write_does_not_double_read_playlist(self):
        config = {"name": "Test", "playlist_id": "test", "shows": {"a": "Alpha"}}
        catalogs = {"a": [episode("old", "2020-01-01"), episode("new", "2026-02-01")]}
        class StaleImmediateMetadataClient(FakeSpotify):
            def __init__(self):
                super().__init__([entry("old")], catalogs)
                self.playlist_reads = 0
                self.post_done = False
                self.audit_finished = False
            def pages(self, path, **kwargs):
                if path == "/playlists/test/items":
                    self.playlist_reads += 1
                    if self.post_done:
                        self.audit_finished = True
                return super().pages(path, **kwargs)
            def request(self, method, path, *, body=None, params=None):
                if method == "POST":
                    self.entries[:0] = [{"item": {"uri": u}} for u in body["uris"]]
                    self.snapshot += 1
                    self.post_done = True
                    return {"snapshot_id": str(self.snapshot)}
                if method == "GET" and path == "/playlists/test" and self.post_done and not self.audit_finished:
                    # Simulate Spotify returning pre-POST cached snapshot_id right after POST.
                    return {"snapshot_id": str(self.snapshot - 1)}
                return super().request(method, path, body=body, params=params)
        fake = StaleImmediateMetadataClient()
        with contextlib.redirect_stdout(io.StringIO()):
            result = sync.reconcile(fake, config, sort_playlist=True)
        self.assertTrue(result["verified"])
        self.assertTrue(result["ordered"])
        self.assertEqual(result["audit_read_attempts"], 1)
        self.assertEqual(fake.playlist_reads, 2)  # Baseline read + single audit read (0 moves needed).

    def test_prolonged_post_write_metadata_cache_lag_settles_without_re_reading_pages(self):
        config = {"name": "Test", "playlist_id": "test", "shows": {"a": "Alpha"}}
        catalogs = {"a": [episode("old", "2020-01-01"), episode("new", "2026-02-01")]}

        class ProlongedStaleMetadataClient(FakeSpotify):
            def __init__(self):
                super().__init__([entry("old")], catalogs)
                self.playlist_reads = 0
                self.stale_polls_remaining = 0

            def pages(self, path, **kwargs):
                if path == "/playlists/test/items":
                    self.playlist_reads += 1
                return super().pages(path, **kwargs)

            def request(self, method, path, *, body=None, params=None):
                if method == "POST":
                    self.entries[:0] = [{"item": {"uri": u}} for u in body["uris"]]
                    self.snapshot += 1
                    self.stale_polls_remaining = 4
                    return {"snapshot_id": str(self.snapshot)}
                if method == "GET" and path == "/playlists/test" and self.stale_polls_remaining > 0:
                    self.stale_polls_remaining -= 1
                    return {"snapshot_id": str(self.snapshot - 1)}
                return super().request(method, path, body=body, params=params)

        fake = ProlongedStaleMetadataClient()
        with patch.object(sync.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()):
            result = sync.reconcile(fake, config, sort_playlist=True)
        self.assertTrue(result["verified"])
        self.assertTrue(result["ordered"])
        self.assertEqual(result["audit_read_attempts"], 1)
        self.assertEqual(fake.playlist_reads, 2)
        self.assertEqual(sleep.call_count, 4)

    def test_change_after_membership_audit_stops_before_sorting(self):
        class ChangedAfterAudit(FakeSpotify):
            snapshot_reads = 0
            def request(self, method, path, *, params=None, body=None):
                if method == "GET" and path == "/playlists/test":
                    self.snapshot_reads += 1
                    if self.snapshot_reads == 3:
                        self.snapshot += 1
                return super().request(method, path, params=params, body=body)
        config = {"name": "Test", "playlist_id": "test", "shows": {"a": "Alpha"}}
        fake = ChangedAfterAudit([entry("old"), entry("new")],
                                {"a": [episode("old", "2020"), episode("new", "2026")]})
        with self.assertRaisesRegex(sync.SortError, "changed after membership verification"):
            sync.reconcile(fake, config, sort_playlist=True)
        self.assertEqual(fake.moves, [])

    def test_large_sort_makes_bounded_progress_and_eventually_verifies(self):
        config = {"name": "Test", "playlist_id": "test", "shows": {"a": "Alpha"}}
        catalog = [episode(f"ep{i}", (date(2025, 1, 1) + timedelta(days=i)).isoformat()) for i in range(65)]
        fake = FakeSpotify([entry(f"ep{i}") for i in range(65)], {"a": catalog})
        with contextlib.redirect_stdout(io.StringIO()) as output:
            for run in range(3):
                result = sync.reconcile(fake, config, sort_playlist=True)
                self.assertTrue(result["verified"])
                self.assertTrue(result["scanned_scope_verified"])
                self.assertFalse(result["ordered"])
                self.assertEqual(result["sorting_status"], "in_progress")
                self.assertEqual(result["sort_progress"]["moves_completed"], 20)
                self.assertEqual(result["sort_progress"]["estimated_moves_remaining"], 44 - 20 * run)
                self.assertEqual(result["sort_progress"]["trend"], "shrinking")
                self.assertEqual(len(fake.moves), 20 * (run + 1))
            result = sync.reconcile(fake, config, sort_playlist=True)
        self.assertIn("SORT PROGRESS:", output.getvalue())
        self.assertIn("SYNC PROGRESS:", output.getvalue())
        self.assertTrue(result["verified"])
        self.assertTrue(result["ordered"])
        self.assertEqual(result["sorting_status"], "complete")
        self.assertEqual(result["sort_progress"]["estimated_moves_remaining"], 0)
        self.assertEqual(result["sort_progress"]["moves_completed"], 4)
        self.assertEqual(len(fake.entries), 65)

    def test_partial_sort_cli_exits_success_but_reports_ordered_false(self):
        import json
        import os
        import sys
        config = {"name": "Test", "playlist_id": "test", "shows": {"a": "Alpha"}}
        catalog = [episode(f"ep{i}", (date(2025, 1, 1) + timedelta(days=i)).isoformat()) for i in range(65)]
        fake = FakeSpotify([entry(f"ep{i}") for i in range(65)], {"a": catalog})
        with patch.object(sync, "Spotify", return_value=fake), \
             patch.object(sync.Path, "read_text", return_value=json.dumps(config)), \
             patch.dict(os.environ, {"SPOTIFY_CLIENT_ID": "test-id", "SPOTIFY_REFRESH_TOKEN": "test-token"}, clear=True), \
             patch.object(sys, "argv", ["verified_sync.py", "--sort"]), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            exit_code = sync.main()
        self.assertEqual(exit_code, 0)
        self.assertEqual(len(fake.moves), 20)
        self.assertIn('"ordered": false', output.getvalue())
        self.assertIn('"sorting_status": "in_progress"', output.getvalue())
        self.assertIn('"sort_progress": {', output.getvalue())
        self.assertIn('"estimated_moves_remaining": 44', output.getvalue())
        self.assertIn("SORT BACKLOG:", output.getvalue())
        self.assertIn("SYNC PROGRESS:", output.getvalue())
