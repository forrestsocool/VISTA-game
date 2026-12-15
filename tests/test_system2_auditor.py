"""Unit and integration coverage for the cloud-phone strategic auditor."""

from __future__ import annotations

import base64
import io
import json
import os
import signal
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError

from PIL import Image

from vista.benchmarks.cloudphone import auditor
from vista.benchmarks.cloudphone.run import _pending_controls


class AuditorTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.run_dir = self.workspace / "runs/current"
        self.run_dir.mkdir(parents=True)
        self.root = self.run_dir / "run"
        self.artifacts = self.root / "artifacts"
        self.visible = self.root / "transport/visible"
        self.context = self.artifacts / "context"
        self.inbox = self.run_dir / "control/inbox.jsonl"

    def write(self, path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")

    def write_jsonl(self, path: Path, records: list[dict[str, object]]) -> None:
        self.write(path, "".join(json.dumps(record) + "\n" for record in records))

    def frame(
        self, turn: int, size: tuple[int, int], color: str = "blue", *, extension: str = "png"
    ) -> Path:
        path = self.context / f"visuals/turn_{turn:06d}_frame_0.{extension}"
        path.parent.mkdir(parents=True, exist_ok=True)
        with Image.new("RGB", size, color) as image:
            image.save(path)
        return path

    def result(self, guide: str | None = None) -> dict[str, object]:
        return {
            "diagnosis": "A notification remains visible. The recent taps repeated.",
            "stale_or_wrong_guide_claims": ["The panel was marked as already checked."],
            "updated_guide": guide,
            "directives": ["1. Open the marked panel.", "2) Verify the badge clears."],
        }

    def test_provider_settings_prefer_environment_per_key(self) -> None:
        provider = self.workspace / "provider.env"
        self.write(provider, 'ARC3_CODEX_BASE_URL=https://file.invalid/v1\n'
                   'export ARC3_CODEX_BEARER_TOKEN="test=credential"\n')
        with patch.dict(os.environ, {"ARC3_CODEX_BASE_URL": "https://env.invalid/v1"}, clear=True):
            self.assertEqual(
                auditor.load_provider_env(provider), ("https://env.invalid/v1", "test=credential")
            )
        with patch.dict(os.environ, {"ARC3_CODEX_BEARER_TOKEN": "test=credential"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "ARC3_CODEX_BASE_URL") as raised:
                auditor.load_provider_env(self.workspace / "missing.env")
        self.assertNotIn("test=credential", str(raised.exception))

    def test_resolve_explicit_relative_and_absolute_run(self) -> None:
        state_dir = self.workspace / "state"
        self.assertEqual(
            auditor.resolve_run_dir(self.run_dir, state_dir, self.workspace), self.run_dir.resolve()
        )
        for target in ("runs/current", str(self.run_dir)):
            self.write(state_dir / "current_run", target + "\n")
            self.assertEqual(
                auditor.resolve_run_dir(None, state_dir, self.workspace), self.run_dir.resolve()
            )
        self.write(state_dir / "current_run", "\n")
        with self.assertRaisesRegex(RuntimeError, "empty"):
            auditor.resolve_run_dir(None, state_dir, self.workspace)

    def test_hud_summary_flags_large_jumps_for_separate_attribution(self):
        self.write_jsonl(self.artifacts / "events.jsonl", [
            dict(event="cloudphone_step", decision=i, ts=i*10, hud={"money": money})
            for i, money in enumerate([7198730, 7198778, 7248801, 7248841], 300)
        ])
        hud = auditor.summarize_recent_behavior(self.run_dir, now=3040)["hud_estimates"]
        self.assertEqual(hud["money"]["net"], 50111)
        self.assertEqual(hud["money"]["unattributed_jumps"], [[301, 302, 50023]])
        self.assertEqual(hud["money"]["outside_jumps"], 88)

    def test_hud_summary_includes_new_metrics_but_not_control_flags(self):
        samples = [{"decision": i, "hud": {"ore": 10+i, "auto": 1, "low_hp": 1}} for i in range(3)]
        result = auditor._hud_summary(samples)
        self.assertEqual(set(result), {"ore"})
        self.assertEqual(result["ore"]["net"], 2)

    def test_summary_uses_the_time_window_and_actual_screen_change_events(self) -> None:
        rows = [
            {"event": "tool_started", "timestamp": 799, "tool": "wait"},
            {"event": "cloudphone_step", "ts": 799, "decision": 1, "changed": False},
            {"event": "tool_started", "timestamp": 800, "tool": "tap",
             "arguments": {"x": 41, "y": 65}},
            {"event": "cloudphone_step", "ts": 810, "decision": 2, "changed": False},
            {"event": "tool_started", "timestamp": 820, "tool": "inspect"},
            {"event": "tool_started", "timestamp": 830, "tool": "tap",
             "arguments": {"x": 58, "y": 79}},
            {"event": "cloudphone_step", "ts": 840, "decision": 3, "changed": False},
            {"event": "tool_started", "timestamp": 850, "tool": "wait"},
            {"event": "cloudphone_step", "ts": 860, "decision": 4, "changed": True},
            {"event": "tool_started", "timestamp": "1970-01-01T00:15:00Z", "tool": "wait"},
            {"event": "cloudphone_step", "ts": 910, "decision": 5, "changed": False},
            {"event": "tool_started", "timestamp": 930, "tool": "tap",
             "arguments": {"x": 130, "y": 10}},
            {"event": "cloudphone_step", "ts": 980, "decision": 6, "changed": True},
            {"event": "tool_started", "timestamp": 1001, "tool": "wait"},
        ]
        self.write_jsonl(self.artifacts / "events.jsonl", rows)
        self.assertEqual(
            auditor.summarize_recent_behavior(self.run_dir, window_sec=200, now=1000),
            {
                "total_actions": 6,
                "tool_counts": {"wait": 2, "tap": 3, "inspect": 1},
                "wait_ratio": 2 / 6,
                "inspect_count": 1,
                "no_change_events": 3,
                "max_no_change_streak": 2,
                "dup_tap_ratio": 1 / 3,
                "recent_tap_hotspots": [{"x": 40, "y": 60, "count": 2},
                                        {"x": 120, "y": 0, "count": 1}],
                "latest_turn_index": 6,
            },
        )

    def test_summary_falls_back_to_recent_untimed_calls_and_flat_artifacts(self) -> None:
        path = self.run_dir / "artifacts/events.jsonl"
        rows = [
            {"event": "tool_started", "tool": "inspect"},
            {"event": "cloudphone_step", "decision": 1, "changed": False},
        ] + [{"event": "tool_started", "tool": "wait"}] * 249
        rows.extend([
            {"event": "tool_started", "tool": "tap", "arguments": {"x": None, "y": 15}},
            {"event": "cloudphone_step", "decision": 2, "changed": False},
        ])
        self.write_jsonl(path, rows)
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"event":')  # The runner can be in the middle of a write.
        result = auditor.summarize_recent_behavior(self.run_dir)
        self.assertEqual(result["total_actions"], 250)
        self.assertEqual(result["wait_ratio"], 249 / 250)
        self.assertEqual(result["inspect_count"], 0)
        self.assertEqual(result["no_change_events"], 1)
        self.assertEqual(result["max_no_change_streak"], 1)
        self.assertEqual(result["dup_tap_ratio"], 0.0)
        self.assertEqual(result["recent_tap_hotspots"], [])
        self.assertEqual(result["latest_turn_index"], 2)

    def test_summary_caps_hotspots_and_handles_no_log(self) -> None:
        self.assertEqual(auditor.summarize_recent_behavior(self.run_dir)["total_actions"], 0)
        self.write_jsonl(self.artifacts / "events.jsonl", [
            {"event": "tool_started", "tool": "tap", "arguments": {"x": index * 20, "y": 0}}
            for index in range(6)
        ])
        self.assertEqual(len(auditor.summarize_recent_behavior(self.run_dir)["recent_tap_hotspots"]), 5)

    def test_capture_falls_back_from_cdp_to_newest_valid_frame(self) -> None:
        older = self.frame(1, (400, 300), "red")
        newer = self.frame(2, (1280, 720), "blue", extension="webp")
        broken = newer.with_name("turn_000003_frame_0.jpg")
        broken.write_bytes(b"incomplete image")
        for path, mtime in ((older, 100), (newer, 200), (broken, 300)):
            os.utime(path, (mtime, mtime))
        with patch.object(auditor, "_capture_cdp", side_effect=OSError("unavailable")) as cdp:
            captures = auditor.capture_audit_images(
                self.run_dir, cdp_url="http://127.0.0.1:9222", page_url_match="padId=sample"
            )
        cdp.assert_called_once_with("http://127.0.0.1:9222", "padId=sample", 85)
        [(label, encoded)] = captures
        self.assertEqual(label, "full_screen")
        with Image.open(io.BytesIO(encoded)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.size, (1280, 720))
            red, _, blue = image.getpixel((0, 0))
            self.assertGreater(blue, red)

    def test_capture_caps_full_width_preserving_aspect_ratio(self) -> None:
        self.assertEqual(auditor.capture_audit_images(self.run_dir), [])
        self.frame(1, (1600, 800))
        [(_, encoded)] = auditor.capture_audit_images(self.run_dir)
        with Image.open(io.BytesIO(encoded)) as image:
            self.assertEqual(image.size, (1280, 640))

    def test_prompt_prioritizes_strategy_and_delegates_ambiguous_details(self) -> None:
        prompt = auditor.build_audit_prompt("", "", {})
        for phrase in (
            "attached full_screen image", "big-picture progression", "Memory de-fossilization",
            "quickslots", "obvious red dots", "tradable currencies", "Stagnation",
            "small text, item tooltips, or adjacent buttons", "System-1 to use its inspect tool",
        ):
            self.assertIn(phrase, prompt)
        for legacy in ("right_hud_2x", "bottom_hud_2x", "crops"):
            self.assertNotIn(legacy, prompt)

    def test_cdp_prefers_native_video_and_falls_back_to_video_then_page_screenshots(self) -> None:
        live_page = MagicMock(url="https://example.invalid/player-window?padId=target")
        other_page = MagicMock(url="https://example.invalid/player-window?padId=other")
        live_page.is_closed.return_value = other_page.is_closed.return_value = False
        live_page.frames = [live_page]
        video = MagicMock()
        live_page.locator.return_value.all.return_value = [video]
        video.bounding_box.return_value = {"width": 240, "height": 120}
        video.screenshot.return_value = b"video image"
        live_page.screenshot.return_value = b"page image"
        with io.BytesIO() as encoded:
            Image.new("RGB", (1280, 720)).save(encoded, format="WEBP")
            native = encoded.getvalue()
        video.evaluate.return_value = "data:image/webp;base64," + base64.b64encode(native).decode("ascii")
        browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[other_page, live_page])])
        context_manager = MagicMock()
        connect = context_manager.__enter__.return_value.chromium.connect_over_cdp
        connect.return_value = browser
        playwright = ModuleType("playwright.sync_api")
        playwright.Error = RuntimeError
        playwright.sync_playwright = Mock(return_value=context_manager)
        cdp_url = "http://127.0.0.1:9222"
        with patch.dict(sys.modules, {"playwright.sync_api": playwright}):
            self.assertEqual(auditor._capture_cdp(cdp_url, "padId=target", 88), native)
            video.screenshot.assert_not_called()
            video.evaluate.side_effect = RuntimeError("tainted canvas")
            self.assertEqual(auditor._capture_cdp(cdp_url, "padId=target", 88), b"video image")
            video.bounding_box.return_value["height"] = 20
            self.assertEqual(auditor._capture_cdp(cdp_url, "padId=target", 88), b"page image")
            self.assertIsNone(auditor._capture_cdp(cdp_url, "player-window", 88))
        connect.assert_called_with(cdp_url, timeout=8000)
        live_page.locator.assert_called_with("video:visible")
        video.screenshot.assert_called_once_with(type="jpeg", quality=88, timeout=3000)
        live_page.screenshot.assert_called_once_with(type="jpeg", quality=88, full_page=True, timeout=8000)
        other_page.screenshot.assert_not_called()

    def test_parse_plain_fenced_and_prose_wrapped_json(self) -> None:
        raw = json.dumps(self.result("  # Revised guide\n\nVerified.  "))
        formats = [raw, f"```json\n{raw}\n```", f"Review {{notes}} {{}} follows.\n{raw}\nDone."]
        for text in formats:
            with self.subTest(text=text):
                result = auditor.parse_audit_response(text)
                self.assertEqual(result["updated_guide"], "# Revised guide\n\nVerified.")
                self.assertEqual(result["directives"], ["1. Open the marked panel.", "2. Verify the badge clears."])

    def test_parse_null_guide_and_rejects_malformed_results(self) -> None:
        self.assertIsNone(auditor.parse_audit_response(json.dumps(self.result()))["updated_guide"])
        for text in (
            "no audit object",
            json.dumps({**self.result(), "updated_guide": 24}),
            json.dumps({**self.result(), "directives": [""]}),
            json.dumps({**self.result(), "stale_or_wrong_guide_claims": "invalid"}),
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                auditor.parse_audit_response(text)

    def test_dsh_headless_stages_image_patch_and_runs_subprocess(self) -> None:
        self.frame(0, (40, 20))
        images = auditor.capture_audit_images(self.run_dir)
        captured: dict[str, object] = {}

        def fake_run(cmd, *, cwd, input, capture_output, text, encoding, errors, timeout, env):
            work = Path(cwd)
            captured["cmd"] = list(cmd)
            captured["input"] = input
            captured["timeout"] = timeout
            captured["api_key"] = env.get("VISTA_AUDITOR_API_KEY")
            captured["wslenv"] = env.get("WSLENV", "")
            captured["image_bytes"] = (work / "full_screen.jpg").read_bytes()
            captured["patch"] = (work / "auditor.patch.yml").read_text(encoding="utf-8")
            return auditor.subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")

        with patch.object(auditor, "resolve_dsh_command", return_value=(["/mnt/c/Program Files/nodejs/node.exe", r"C:\dsh\bin.js"], True)), \
             patch.object(auditor.subprocess, "run", side_effect=fake_run):
            text, usage = auditor.call_dsh_headless(
                "https://example.invalid/v1/", "test-token", auditor.DEFAULT_AUDITOR_MODEL,
                "medium", "Review this", images, timeout_sec=15, max_output_tokens=16384,
                work_root=self.artifacts / "auditor",
            )
        self.assertEqual(text, '{"ok": true}')
        self.assertEqual(usage["harness"], "dsh")
        self.assertEqual(usage["exit_code"], 0)
        self.assertEqual(captured["timeout"], 15)
        self.assertEqual(captured["api_key"], "test-token")
        self.assertIn("VISTA_AUDITOR_API_KEY", str(captured["wslenv"]))
        self.assertEqual(captured["image_bytes"], images[0][1])
        self.assertIn("deepseek-v4.1-flash-sg", str(captured["patch"]))
        self.assertIn("input: [text, image]", str(captured["patch"]))
        self.assertIn("maxTokens: 16384", str(captured["patch"]))
        self.assertIn("full_screen.jpg", str(captured["input"]))
        self.assertEqual(captured["cmd"][-1], "-")
        self.assertLess(captured["cmd"].index("--patch"), captured["cmd"].index("--permission-mode"))

    def test_dsh_headless_detects_webp_and_png_filenames(self) -> None:
        for fmt, ext in (("WEBP", ".webp"), ("PNG", ".png")):
            with self.subTest(fmt=fmt), io.BytesIO() as buffer:
                Image.new("RGB", (40, 20)).save(buffer, format=fmt)
                data = buffer.getvalue()
                seen_files: list[str] = []

                def fake_run(cmd, *, cwd, **kwargs):
                    seen_files.extend(p.name for p in Path(cwd).iterdir())
                    return auditor.subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

                with patch.object(auditor, "resolve_dsh_command", return_value=(["dsh"], False)), \
                     patch.object(auditor.subprocess, "run", side_effect=fake_run):
                    auditor.call_dsh_headless(
                        "https://example.invalid", "token", "model", "low", "Review",
                        [("full_screen", data)], work_root=self.artifacts / "auditor",
                    )
                self.assertIn(f"full_screen{ext}", seen_files)

    def test_dsh_headless_retries_transient_errors(self) -> None:
        fail = auditor.subprocess.CompletedProcess(["dsh"], 1, stdout="", stderr="TRANSPORT: 429 rate limit")
        ok = auditor.subprocess.CompletedProcess(["dsh"], 0, stdout="recovered", stderr="")
        with patch.object(auditor, "resolve_dsh_command", return_value=(["dsh"], False)), \
             patch.object(auditor.subprocess, "run", side_effect=[fail, ok]) as run_proc, \
             patch.object(auditor.time, "sleep") as sleep:
            text, usage = auditor.call_dsh_headless(
                "https://example.invalid", "token", "model", "low", "Review", [],
                work_root=self.artifacts / "auditor", retry_backoff_sec=10,
            )
        self.assertEqual(text, "recovered")
        self.assertEqual(usage["harness"], "dsh")
        sleep.assert_called_once_with(10)
        self.assertEqual(run_proc.call_count, 2)

    def test_dsh_headless_bounds_retries_and_rejects_permanent_errors(self) -> None:
        for stderr, attempts in (("HTTP 429 rate limit", 2), ("invalid config schema", 1)):
            failures = [
                auditor.subprocess.CompletedProcess(["dsh"], 1, stdout="partial", stderr=stderr)
                for _ in range(attempts)
            ]
            with self.subTest(stderr=stderr), \
                 patch.object(auditor, "resolve_dsh_command", return_value=(["dsh"], False)), \
                 patch.object(auditor.subprocess, "run", side_effect=failures) as run_proc, \
                 patch.object(auditor.time, "sleep") as sleep:
                with self.assertRaisesRegex(RuntimeError, "DSH auditor failed"):
                    auditor.call_dsh_headless(
                        "https://example.invalid", "token", "model", "low", "Review", [],
                        work_root=self.artifacts / "auditor",
                    )
                self.assertEqual(run_proc.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)

    def test_apply_writes_backup_and_all_guide_copies_before_enqueuing(self) -> None:
        visible_guide = self.visible / "GUIDE.md"
        context_guide = self.context / "GUIDE.md"
        seed = self.workspace / "state/GUIDE.md"
        for path in (visible_guide, context_guide, seed):
            self.write(path, "Previous guide\n")
        earlier = {"id": "manual", "kind": "goal", "text": "/goal Progress", "created_at": 1.0}
        self.write_jsonl(self.inbox, [earlier])
        result = self.result("  Corrected guide  \n")
        with patch.object(auditor, "atomic_write_text", wraps=auditor.atomic_write_text) as write_atomic:
            applied = auditor.apply_audit_result(self.run_dir, result, seed_guide_path=seed)

        self.assertTrue(applied["guide_updated"])
        self.assertEqual(write_atomic.call_count, 5)
        path = Path(applied["audit_path"])
        self.assertRegex(path.name, r"^audit_\d{8}-\d{6}\.json$")
        archived = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual({k: archived[k] for k in result}, result)
        self.assertEqual(archived["published_todo_ids"], ["A1-1", "A1-2"])
        backup = path.with_name(path.stem.replace("audit_", "guide_backup_") + ".md")
        self.assertEqual(backup.read_text(encoding="utf-8"), "Previous guide\n")
        for guide in (visible_guide, context_guide, seed):
            self.assertEqual(guide.read_text(encoding="utf-8"), "Corrected guide\n")

        seen: set[str] = set()
        old_record, control = _pending_controls(self.inbox.parent, seen)
        self.assertEqual(old_record, earlier)
        self.assertEqual(control, applied["control"])
        self.assertRegex(control["id"], r"^audit-\d+$")
        self.assertEqual(control["kind"], "strategic_audit")
        self.assertEqual(control["source"], "system2_auditor")
        self.assertIsInstance(control["created_at"], float)
        self.assertTrue(control["text"].startswith("/instruct [System-2 Strategic Review] "))
        self.assertIn("GUIDE.md has been corrected by System-2; call read_guide first to sync.", control["text"])
        self.assertIn("1. [A1-1] Open the marked panel. (Free steps only", control["text"])
        self.assertIn("2. [A1-2] Verify the badge clears.", control["text"])
        self.assertIn("update_audit_todo", control["text"])
        self.assertEqual(_pending_controls(self.inbox.parent, seen), [])

    def test_apply_dry_run_does_not_modify_guides_or_create_files(self) -> None:
        self.write(self.visible / "GUIDE.md", "Old guide\n")
        seed = self.workspace / "state/GUIDE.md"
        applied = auditor.apply_audit_result(
            self.run_dir, self.result("New guide"), seed_guide_path=seed, dry_run=True
        )
        self.assertIsNone(applied["audit_path"])
        self.assertIsNone(applied["control"])
        self.assertFalse(applied["guide_updated"])
        self.assertNotIn("call read_guide first", applied["instruction"])
        self.assertFalse(self.inbox.parent.exists())
        self.assertFalse((self.artifacts / "auditor").exists())
        self.assertFalse(seed.parent.exists())
        self.assertEqual((self.visible / "GUIDE.md").read_text(encoding="utf-8"), "Old guide\n")

    def test_apply_oversize_or_null_guide_still_enqueues_the_directives(self) -> None:
        self.write(self.visible / "GUIDE.md", "Old guide\n")
        with patch.object(auditor.time, "time_ns", return_value=1_000_000_000):
            for guide in (None, "g" * (auditor.MAX_GUIDE_CHARS + 1)):
                applied = auditor.apply_audit_result(self.run_dir, self.result(guide))
                self.assertFalse(applied["guide_updated"])
                self.assertNotIn("call read_guide first", applied["instruction"])
        self.assertEqual(len(_pending_controls(self.inbox.parent, set())), 2)
        self.assertEqual(len(list((self.artifacts / "auditor").glob("audit_*.json"))), 2)
        self.assertEqual(list((self.artifacts / "auditor").glob("guide_backup_*")), [])
        self.assertEqual((self.visible / "GUIDE.md").read_text(encoding="utf-8"), "Old guide\n")

    def test_run_audit_once_end_to_end(self) -> None:
        provider = self.workspace / "provider.env"
        self.write(provider, "ARC3_CODEX_BASE_URL=https://mock.invalid/v1\nARC3_CODEX_BEARER_TOKEN=fake\n")
        self.write(self.visible / "GUIDE.md", "Old panel notes")
        self.write(self.context / "WORKING.md", "Temporary session notes")
        self.write(self.root / "manifest.json", json.dumps({"goal": "Earlier objective"}))
        self.write_jsonl(self.inbox, [{"id": "new-goal", "text": "/goal Current objective"}])
        self.write_jsonl(self.artifacts / "events.jsonl", [{"event": "tool_started", "tool": "wait"}])
        self.frame(1, (320, 240))
        with patch.dict(os.environ, {}, clear=True), patch.object(
            auditor, "call_dsh_headless", return_value=(json.dumps(self.result("Better notes")), {"harness": "dsh", "exit_code": 0})
        ) as api:
            applied = auditor.run_audit_once(self.run_dir, env_path=provider)

        api.assert_called_once()
        base_url, token, model, effort, prompt, images = api.call_args.args
        self.assertEqual((base_url, token), ("https://mock.invalid/v1", "fake"))
        self.assertEqual((model, effort), (auditor.DEFAULT_AUDITOR_MODEL, auditor.DEFAULT_AUDITOR_EFFORT))
        self.assertEqual(api.call_args.kwargs["timeout_sec"], auditor.DEFAULT_AUDITOR_TIMEOUT_SEC)
        self.assertEqual(api.call_args.kwargs["work_root"], self.artifacts / "auditor")
        self.assertIsNotNone(api.call_args.kwargs["dossier"])
        self.assertTrue(api.call_args.kwargs["dossier"].manifest_path.is_file())
        for evidence in ("Earlier objective", "Current objective", "Old panel notes", "Temporary session notes", '"wait_ratio": 1.0'):
            self.assertIn(evidence, prompt)
        self.assertEqual([name for name, _ in images], applied["image_labels"])
        self.assertTrue(applied["guide_updated"])
        self.assertEqual(applied["harness"], "dsh")
        self.assertEqual(applied["usage"], {"harness": "dsh", "exit_code": 0})
        archived = json.loads(Path(applied["audit_path"]).read_text(encoding="utf-8"))
        self.assertEqual(archived["goal"], auditor.compose_effective_goal("Earlier objective", "Current objective"))
        self.assertEqual(archived["summary"]["tool_counts"], {"wait": 1})
        self.assertEqual((self.visible / "GUIDE.md").read_text(encoding="utf-8"), "Better notes\n")
        self.assertFalse((self.context / "GUIDE.md").exists())
        self.assertEqual(_pending_controls(self.inbox.parent, {"new-goal"}), [applied["control"]])

    def test_run_audit_once_uses_the_selected_model_once_on_provider_failure(self) -> None:
        self.frame(0, (40, 20))
        settings = {
            "ARC3_CODEX_BASE_URL": "https://mock.invalid/v1",
            "ARC3_CODEX_BEARER_TOKEN": "fake",
            "VISTA_AUDITOR_MODEL": "configured/model",
        }
        for options, expected in (({}, "configured/model"), ({"model": "explicit/model"}, "explicit/model")):
            with self.subTest(options=options), patch.dict(os.environ, settings, clear=True), patch.object(
                auditor, "call_dsh_headless", side_effect=RuntimeError("provider failed")
            ) as api:
                with self.assertRaisesRegex(RuntimeError, "provider failed"):
                    auditor.run_audit_once(self.run_dir, env_path=self.workspace / "missing.env", **options)
                api.assert_called_once()
                self.assertEqual(api.call_args.args[2], expected)

    def test_daemon_reloads_pointer_recovers_from_error_and_restores_signal_handlers(self) -> None:
        state_dir = self.workspace / "state"
        pointer = state_dir / "current_run"
        self.write(pointer, "runs/current")
        stop = threading.Event()
        handlers = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}
        reviewed: list[Path] = []

        def review(run_dir: Path, **_options: object) -> dict[str, None]:
            reviewed.append(run_dir)
            if len(reviewed) == 1:
                self.write(pointer, "runs/next")
                raise RuntimeError("temporary failure")
            handler = signal.getsignal(signal.SIGTERM)
            self.assertTrue(callable(handler))
            handler(signal.SIGTERM, None)
            return {"audit_path": None}

        with patch.object(auditor, "run_audit_once", side_effect=review), self.assertLogs(
            auditor.__name__, level="INFO"
        ) as logs:
            auditor.run_audit_loop(
                state_dir=state_dir, workspace_root=self.workspace, interval_sec=0.001,
                initial_delay_sec=0, stop_event=stop,
            )
        self.assertTrue(stop.is_set())
        self.assertEqual(reviewed, [self.run_dir.resolve(), (self.workspace / "runs/next").resolve()])
        self.assertIn("temporary failure", "\n".join(logs.output))
        self.assertEqual({signum: signal.getsignal(signum) for signum in handlers}, handlers)


if __name__ == "__main__":
    unittest.main()
