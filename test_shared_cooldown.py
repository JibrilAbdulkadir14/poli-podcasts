import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

import shared_cooldown as cd
import spotify_http as http
import verified_sync as sync


class SharedCooldownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / ".spotify-run-state.json"
        self.marker = self.state.with_name(cd.MARKER_FILE)
        self.now = cd.ROLLOUT_UNTIL + 1000

    def artifact(self, repo, until, aid=1, branch="main", foreign=False):
        rid = cd.PEERS[repo]
        return {
            "id": aid, "name": f"{cd.PREFIX}{until}-123-1",
            "workflow_run": {
                "repository_id": rid, "head_repository_id": rid + int(foreign),
                "head_branch": branch,
            },
        }

    def empty(self, repo, page):
        return {"total_count": 0, "artifacts": []}

    def decision(self, phase="check", event="schedule", fetch=None, now=None, **kwargs):
        return cd.decision(phase, event, self.state, self.now if now is None else now,
                           fetch or self.empty, **kwargs)

    def test_terminal_429_stops_and_persists_shared_12h_cooldown(self):
        self.assertEqual(cd.COOLDOWN_HOURS, 12)
        self.assertEqual(cd.COOLDOWN_SECONDS, 43200)
        self.state.write_text(json.dumps({"last_check_success": self.now - 30}))
        error = HTTPError("https://api.spotify.com/v1/example", 429, "limited",
                          {"Retry-After": "86400"}, io.BytesIO(b"{}"))
        with patch.dict("os.environ", {"SPOTIFY_STATE_FILE": str(self.state)}), \
             patch.object(http, "urlopen", side_effect=error) as send, \
             patch.object(http.time, "time", return_value=self.now), \
             patch.object(http.time, "sleep"), \
             patch.object(http.time, "monotonic", return_value=1000000):
            http._last_request = 0
            with self.assertRaisesRegex(sync.SyncError, "Retry-After=86400"):
                http.send_json(Request("https://api.spotify.com/v1/example"), "GET /example", sync.SyncError)
            self.assertEqual(send.call_count, 1)
        # 24h Retry-After is capped to exactly 12 hours (43200s)
        self.assertEqual(cd.read_state(self.state),
                         {"last_check_success": self.now - 30, "cooldown_until": self.now + 43200})
        self.assertEqual(cd.read_state(self.marker), {"cooldown_until": self.now + 43200})

    def test_stale_24h_deadline_is_capped_to_12h_on_gate_and_publish(self):
        self.state.write_text(json.dumps({"last_check_success": self.now, "cooldown_until": self.now + 90000}))
        self.assertEqual(cd.prepare_publication(self.state, self.now), self.now + 43200)
        self.assertIn("43200 seconds", self.decision())

    def test_cross_repo_maximum_blocks_every_phase_and_caps_at_12h(self):
        def fetch(repo, page):
            idx = list(cd.PEERS).index(repo)
            until = self.now + (90000 if idx == 2 else (idx + 1) * 3600)
            return {"total_count": 1, "artifacts": [self.artifact(repo, until)]}
        self.assertIn("43200 seconds", self.decision(fetch=fetch))
        self.assertEqual(cd.read_state(self.state)["cooldown_until"], self.now + 43200)
        self.assertIn("Shared 12h Spotify cooldown", self.decision("sync", "workflow_dispatch"))
        self.assertIn("Shared 12h Spotify cooldown", self.decision("sync", "schedule"))

    def test_env_cooldown_and_manual_ignore_cooldown(self):
        with patch.dict(os.environ, {"SPOTIFY_COOLDOWN_UNTIL": str(self.now + 7200)}, clear=False):
            self.assertIn("SPOTIFY_COOLDOWN_UNTIL active", self.decision("sync", "workflow_dispatch"))
        with patch.dict(os.environ, {"SPOTIFY_COOLDOWN_UNTIL": str(self.now + 7200), "IGNORE_COOLDOWN": "true"}, clear=False):
            self.assertEqual(self.decision("sync", "workflow_dispatch"), "")

    def test_sibling_active_run_defers_scheduled_invocation(self):
        def fake_runs(repo):
            if repo == "JibrilAbdulkadir14/WTJplaylistsync":
                return {"workflow_runs": [{"event": "schedule", "head_branch": "main"}]}
            return {"workflow_runs": []}
        reason = self.decision(
            "check", "schedule",
            current_repo="JibrilAbdulkadir14/poli-podcasts",
            fetch_runs=fake_runs,
        )
        self.assertIn("WTJplaylistsync currently has a sync in progress", reason)

    def test_active_local_skips_even_if_github_unavailable(self):
        self.state.write_text(json.dumps({"cooldown_until": self.now + 300}))
        def unavailable(*args):
            raise AssertionError("should not reach GitHub when already blocked")
        self.assertIn("300 seconds", self.decision(fetch=unavailable))

    def test_expired_marker_allows_fresh_check_but_not_unchecked_scheduled_sync(self):
        self.state.write_text(json.dumps({"cooldown_until": self.now - 1}))
        def fetch(repo, page):
            return {"total_count": 1, "artifacts": [self.artifact(repo, self.now)]}
        self.assertEqual(self.decision(fetch=fetch), "")
        self.assertIn("No successful Spotify check", self.decision("sync", fetch=fetch))
        self.assertEqual(self.decision("sync", "workflow_dispatch", fetch=fetch), "")
        self.state.write_text(json.dumps({"last_check_success": self.now - 60}))
        self.assertEqual(self.decision("sync", fetch=fetch), "")

    def test_network_failure_and_invalid_response_fail_closed(self):
        def unavailable(*args):
            raise URLError("offline")
        self.assertIn("could not be verified", self.decision(fetch=unavailable))
        self.assertIn("could not be verified", self.decision(fetch=lambda *args: {"artifacts": []}))
        self.state.write_text("corrupted")
        self.assertIn("could not be verified", self.decision())

    def test_preflight_never_calls_github_or_spotify(self):
        def forbidden(*args):
            raise AssertionError("offline preflight must not request network")
        self.assertIn("Code validation", self.decision("preflight", "push", fetch=forbidden))

    def test_rollout_floor_covers_initial_cache_gap(self):
        self.assertIn("Shared 12h Spotify cooldown", self.decision(now=cd.ROLLOUT_UNTIL - 1))

    def test_pagination_checks_all_artifacts_and_ignores_fork_or_other_branch(self):
        repo, rid = next(iter(cd.PEERS.items()))
        newer = self.artifact(repo, self.now + 1000, aid=101)
        malicious_fork = self.artifact(repo, self.now + 99999, aid=2, foreign=True)
        other_branch = self.artifact(repo, self.now + 99999, aid=3, branch="feature")
        unrelated = [{"id": i, "name": "unrelated"} for i in range(1, 101) if i not in (2, 3)]
        def fetch(name, page):
            self.assertEqual(name, repo)
            return {"total_count": 101, "artifacts": unrelated + [malicious_fork, other_branch]
                    if page == 1 else [newer]}
        self.assertEqual(cd.peer_deadline(repo, rid, fetch), self.now + 1000)

    def test_incomplete_pages_fail_closed(self):
        self.assertIn("could not be verified", self.decision(
            fetch=lambda *args: {"total_count": 101, "artifacts": []}))

    def test_corrupt_local_state_does_not_hide_independent_marker(self):
        self.state.write_text("bad JSON")
        with patch.object(cd.time, "time", return_value=self.now):
            cd.record_rate_limit(600, str(self.state))
        self.assertEqual(cd.prepare_publication(self.state, self.now), self.now + 43200)

    def test_no_artifact_when_no_active_cooldown(self):
        self.state.write_text(json.dumps({"last_check_success": self.now, "cooldown_until": self.now - 1}))
        self.assertEqual(cd.prepare_publication(self.state, self.now), 0)
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
