"""Exercise the production gate without a phone, model or Docker daemon."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from vista.benchmarks.cloudphone import auditor, liveness


@unittest.skipUnless(sys.platform.startswith("linux"), "production uses Linux procfs")
class LivenessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "runs/vista-watchdog-first"
        self.state.mkdir(parents=True)
        self.run = self.root / "runs/first-run"
        self.artifacts = self.run / "run/artifacts"
        self.artifacts.mkdir(parents=True)
        self.log = self.artifacts / "events.jsonl"
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                      "--output", "runs/first-run"])
        self.addCleanup(self.proc.wait)
        self.addCleanup(self.proc.terminate)
        (self.state / "vista.pid").write_text(str(self.proc.pid))
        liveness.switch(self.state, "runs/first-run")
        self.quota = self.root / "audit-quota"

    def guard(self):
        return auditor.ReviewGuard(self.run, self.state, threading.Event(), self.quota)

    def event(self, kind, **fields):
        with self.log.open("a") as stream:
            stream.write(json.dumps(dict(event=kind, **fields)) + "\n")

    def step(self, number=1, age=0, skipped=None):
        self.event("backend_result", returncode=0)
        self.event("cloudphone_step", decision=number, ts=time.time()-age, skipped=skipped)

    def test_readiness_needs_a_live_owner_and_a_fresh_completed_step(self):
        self.assertEqual(liveness.instance(self.root, "first").status, "starting")
        self.step(skipped="target changed")
        self.assertEqual(liveness.instance(self.root, "first").status, "starting")
        self.step(2, age=600)
        self.assertEqual(liveness.instance(self.root, "first").status, "stale")
        self.step(3)
        self.assertTrue(liveness.wait_for_player(self.root, "first"))
        (self.state / "vista.pid").write_text(str(os.getpid()))
        self.assertEqual(liveness.instance(self.root, "first").status, "down")
        self.assertFalse(liveness.wait_for_player(self.root, "first"))

    def test_quota_exit_never_attempts_an_audit_or_releases_second_player(self):
        self.step()
        self.event("stopped", reason="nonretryable_backend_failure")
        self.event("backend_result", returncode=1, failure_kind="usageLimitExceeded")
        self.event("closed", status="failed")
        self.assertFalse(liveness.wait_for_player(self.root, "first"))
        with patch.object(auditor, "load_provider_env") as load:
            with self.assertRaisesRegex(auditor.ReviewSkipped, "quota"):
                auditor.run_audit_once(self.run, guard=self.guard())
            load.assert_not_called()

    def test_new_boot_does_not_report_previous_quota(self):
        self.event("backend_result", returncode=1, failure_kind="usageLimitExceeded")
        with patch.dict(os.environ, {"VISTA_STACK_STATE": str(self.root)}):
            (self.root / "boot").touch()
            os.utime(self.state / "current_run", (1, 1))
            self.assertEqual(liveness.instance(self.root, "first").status, "pending")
            liveness.switch(self.state, "runs/first-run")
            self.assertEqual(liveness.instance(self.root, "first").status, "quota")

    def test_waits_for_slow_start_menu_and_clicks_once(self):
        from unittest.mock import Mock
        from scripts.vista_open_pad import wait_for_player_tab

        page, start = Mock(), Mock()
        tab = Mock(url="about:blank")
        tab.is_closed.return_value = False
        start.count.return_value = 1
        start.first.is_visible.side_effect = lambda: page.wait_for_timeout.call_count >= 4

        def poll(ms):
            if start.first.click.called and page.wait_for_timeout.call_count >= 9:
                tab.url = "https://example.invalid/player?padId=123"

        page.wait_for_timeout.side_effect = poll
        self.assertIs(wait_for_player_tab(Mock(pages=[tab]), page, "padId=123", start), tab)
        start.first.click.assert_called_once()

    def test_late_player_tab_is_reacquired_without_another_click(self):
        from unittest.mock import Mock
        from scripts.vista_open_pad import wait_for_player_tab

        tab = Mock(url="about:blank")
        tab.is_closed.return_value = False
        page = Mock()

        def on_poll(_ms):
            if page.wait_for_timeout.call_count == 24:
                tab.url = "https://example.invalid/player?padId=123"

        page.wait_for_timeout.side_effect = on_poll
        self.assertIs(wait_for_player_tab(Mock(pages=[tab]), page, "padId=123"), tab)
        self.assertEqual(page.wait_for_timeout.call_count, 24)

    def review(self, effect):
        def respond(*args, **kwargs):
            effect()
            return json.dumps(dict(diagnosis="review", updated_guide="changes",
                                   stale_or_wrong_guide_claims=[],
                                   directives=["1. Check progress", "2. Verify outcome"])), {}
        with (patch.object(auditor, "load_provider_env", return_value=("url", "test")),
              patch.object(auditor, "capture_audit_images", return_value=[("frame", b"")]),
              patch.object(auditor, "call_dsh_headless", side_effect=respond)):
            auditor.run_audit_once(self.run, guard=self.guard(), seed_guide_path=self.state / "GUIDE.md")

    def test_consumes_only_steps_seen_before_request_across_restarts(self):
        self.step()
        self.review(lambda: self.step(2))
        self.assertEqual(self.guard().cursor.read_text(), "1")
        self.review(lambda: None)
        self.event("model_input")
        self.step(3, skipped="not executed")
        with self.assertRaisesRegex(auditor.ReviewSkipped, "no new actions"):
            self.review(lambda: self.fail("duplicate request"))
        self.assertEqual(self.guard().cursor.read_text(), "2")

    def test_switch_or_exit_during_review_drops_all_writes(self):
        self.step()
        for change in (lambda: liveness.switch(self.state, "runs/next"), lambda: self.event("closed")):
            liveness.switch(self.state, "runs/first-run")
            with self.assertRaises(auditor.ReviewSkipped):
                self.review(change)
            for path in [self.guard().cursor, self.state/"GUIDE.md", self.run/"control/inbox.jsonl",
                         self.artifacts/"auditor/todos.json"]:
                self.assertFalse(path.exists())
            self.assertFalse(list(self.artifacts.glob("auditor/audit_*.json")))

    def test_inflight_cli_is_terminated_on_player_exit(self):
        self.step()
        cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
        timer = threading.Timer(0.3, lambda: self.event("stopped"))
        timer.start()
        self.addCleanup(timer.join)
        with self.assertRaisesRegex(auditor.ReviewSkipped, "stopped"):
            auditor._guarded_dsh(cmd, self.guard(), "prompt", 4, text=True)

    def test_guarded_cli_keeps_output_across_poll_timeout(self):
        self.step()
        cmd = [sys.executable, "-c", "import sys,time; time.sleep(1.1); print(sys.stdin.read())"]
        proc = auditor._guarded_dsh(cmd, self.guard(), "prompt" * 20000, 5, text=True)
        self.assertEqual(proc.stdout.strip(), "prompt" * 20000)

    def test_auditor_quota_latches_without_retry_even_when_output_empty(self):
        self.step()
        failed = subprocess.CompletedProcess([], 1, "", "429 insufficient_quota")
        with (patch.object(auditor, "resolve_dsh_command", return_value=(["dsh"], False)),
              patch.object(auditor, "_guarded_dsh", return_value=failed) as call):
            with self.assertRaises(auditor.ReviewSkipped):
                auditor.call_dsh_headless("url", "fake", "m", "low", "prompt", [],
                                          guard=self.guard(), work_root=self.root)
        call.assert_called_once()
        with self.assertRaisesRegex(auditor.ReviewSkipped, "quota"):
            self.guard().check()

    def test_configured_targets(self):
        with patch.dict(os.environ, {"VISTA_INSTANCES":"alpha:a:1,beta:b:2"}, clear=True):
            self.assertEqual(liveness.configured(), ["alpha","beta"])
            os.environ["VISTA_TARGET"] = "beta"
            self.assertEqual(liveness.configured(), ["beta"])

    def test_two_quota_failures_raise_one_alert_until_recovery(self):
        previous = None
        with patch("builtins.print") as log:
            for first, second in [("quota","ready"), ("quota","quota"), ("quota","quota")]:
                states = dict(first=first, second=second)
                liveness.watch_status(states, previous)
                previous = states
            log.assert_called_once()
            liveness.watch_status(dict(first="quota"), dict(first="ready"))
            self.assertEqual(log.call_count, 2)
