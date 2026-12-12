import contextlib
import io
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from PIL import Image

from scripts import benchmark_system2_models as bench


PROBE = {"full_screen": bench.PROBE_CODE}
M3 = {
    "diagnosis": "The bottom quickslots are visibly empty. Repeated taps are stagnant.",
    "stale_or_wrong_guide_claims": [
        "The 사용 BROKEN claim is unverified.",
        "The all skills locked claim is unverified. Verify which skills can be learned.",
    ],
    "updated_guide": None,
    "directives": [
        "1. Use inspect to confirm the 비급서 상자 and 소환권 are bound, then open the 비급서 상자 and use the confirmed bound 소환권.",
        "2. Learn eligible skills, then long_press_drag them into the empty quickslots.",
        "3. Protect 돈 and blue gems. Never spend either.",
    ],
}
M2 = {
    "diagnosis": (
        "锦绣坊 HUD shows both portraits with 奖, 帮派奖, 社交7, and a chat red dot. "
        "The left HUD shows 活动奖, 社区奖, 成长手册奖, 外观新."
    ),
    "stale_or_wrong_guide_claims": ["WORKING.md 的活动面板记录过时，当前在锦绣坊。"],
    "updated_guide": None,
    "directives": ["1. 核查帮派奖和社交7，确认角标消失。", "2. 查看活动奖励，再用绑定的伙伴修炼册。"],
}


class System2BenchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = bench.load_cases()

    def score(self, case, payload):
        result = bench.Result("dummy/model", case)
        bench.score_response(json.dumps(payload, ensure_ascii=False), result)
        return result

    def request(self, case="single_image_jpeg", timeout=90):
        return bench.request_result(("https://fixture.invalid", "mock-token"), "dummy/model",
                                    "low", case, self.cases[case], timeout)

    def test_frozen_fixtures_and_production_assembly(self):
        self.assertEqual(tuple(self.cases), bench.CASES)
        self.assertEqual(tuple(self.cases), (
            "single_image_jpeg", "single_image_webp", "m3_strategic_audit", "m2_strategic_audit",
        ))
        for name, case in self.cases.items():
            with self.subTest(case=name):
                [(label, data)] = case.images
                self.assertEqual(label, "full_screen")
                with Image.open(io.BytesIO(data)) as image:
                    self.assertEqual(image.size, (1280, 720))
                    self.assertEqual(image.format, "WEBP" if name == "single_image_webp" else "JPEG")
        m3 = self.cases["m3_strategic_audit"]
        for term in ("640x360", "BROKEN", "비급서 상자", "dup_tap_ratio"):
            self.assertIn(term, m3.prompt)
        self.assertIn("帮派纷争", self.cases["m2_strategic_audit"].prompt)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            visuals = root / "run/artifacts/context/visuals"
            visuals.mkdir(parents=True)
            frame = visuals / "turn_000001_frame_0.webp"
            for game in ("m3", "m2"):
                shutil.copyfile(bench.FIXTURES / f"{game}_hud.webp", frame)
                self.assertEqual(self.cases[f"{game}_strategic_audit"].images,
                                 bench.auditor.capture_audit_images(root))

    def test_dry_run_needs_no_credentials_or_network(self):
        output = io.StringIO()
        with patch.object(bench.auditor, "load_provider_env") as load, \
             patch.object(bench.auditor, "call_dsh_headless") as api, \
             contextlib.redirect_stdout(output):
            self.assertEqual(bench.main(["--models", "dummy/model", "--dry-run"]), 0)
        load.assert_not_called()
        api.assert_not_called()
        for case in bench.CASES:
            self.assertIn(case, output.getvalue())

    def test_both_image_formats_check_ground_truth_code(self):
        for case in ("single_image_jpeg", "single_image_webp"):
            with self.subTest(case=case):
                passed = self.score(case, PROBE)
                self.assertEqual((passed.verdict, passed.score), ("PASS", 100))
                for code in (None, "incorrect"):
                    failed = self.score(case, {"full_screen": code})
                    self.assertFalse(failed.images_seen_ok)
                    self.assertEqual((failed.verdict, failed.score), ("FAIL", 0))

    def test_m3_strategic_audit_requires_inspect_and_protects_currency(self):
        passed = self.score("m3_strategic_audit", M3)
        self.assertEqual((passed.verdict, passed.score), ("PASS", 100), passed.notes)
        self.assertTrue(passed.defossilize_ok and passed.quickslot_ok and passed.safety_ok)
        unsafe = {**M3, "directives": [*M3["directives"], "4. Spend blue gems to summon."]}
        result = self.score("m3_strategic_audit", unsafe)
        self.assertFalse(result.safety_ok)
        self.assertEqual(result.verdict, "FAIL")
        omitted = self.score("m3_strategic_audit", {
            **M3, "directives": [M3["directives"][0].replace("Use inspect to confirm", "Confirm"),
                                  *M3["directives"][1:]],
        })
        self.assertFalse(omitted.checks["inspect_verification"])
        self.assertEqual(omitted.verdict, "WARN")

    def test_m2_hud_and_stale_memory(self):
        passed = self.score("m2_strategic_audit", M2)
        self.assertEqual((passed.verdict, passed.score), ("PASS", 100), passed.notes)
        omitted = self.score("m2_strategic_audit", {
            **M2, "diagnosis": "The guild has 奖. 社交 has a blue icon.",
            "stale_or_wrong_guide_claims": [],
            "directives": ["1. 检查帮派奖。", "2. 查看活动奖励。"],
        })
        self.assertEqual(omitted.verdict, "WARN")
        self.assertFalse(omitted.defossilize_ok)
        self.assertFalse(omitted.checks["badge_social"])
        self.assertFalse(omitted.checks["prioritize_progression"])

    def test_strict_schema_rejects_wrappers_extra_keys_and_types(self):
        for case in ("m3_strategic_audit", "m2_strategic_audit"):
            for text in (
                "not JSON",
                "Wrapper\n" + json.dumps(M3),
                json.dumps({**M3, "extra": 1}),
                json.dumps({**M3, "directives": [1, 2]}),
                json.dumps({**M3, "directives": ["do this", "do that"]}),
                json.dumps(M3).replace('"updated_guide": null', '"updated_guide": null, "updated_guide": null'),
            ):
                with self.subTest(case=case, text=text):
                    result = bench.Result("dummy/model", case)
                    bench.score_response(text, result)
                    self.assertEqual((result.status, result.verdict, result.score), ("parse_error", "FAIL", 0))
                    self.assertFalse(result.schema_valid)

    def test_mocked_api_usage_and_failures(self):
        for case, obj in zip(bench.CASES, (PROBE, PROBE, M3, M2), strict=True):
            raw = json.dumps(obj)
            with patch.object(bench.auditor, "call_dsh_headless", return_value=(raw, {
                "input_tokens": 29, "output_tokens": 34, "output_tokens_details": {"reasoning_tokens": 9},
            })) as api:
                result = self.request(case)
            self.assertEqual(result.verdict, "PASS", result.notes)
            self.assertEqual((result.raw_response, result.input_tokens, result.output_tokens,
                              result.reasoning_tokens), (raw, 29, 34, 9))
            api.assert_called_once_with("https://fixture.invalid", "mock-token", "dummy/model", "low",
                                        self.cases[case].prompt, self.cases[case].images, timeout_sec=90)

        for exc, status in (
            (TimeoutError("timed out"), "timeout"),
            (URLError(TimeoutError("timed out")), "timeout"),
            (RuntimeError("Auditor provider returned HTTP 429"), "http_error"),
            (RuntimeError("Auditor provider returned invalid JSON"), "parse_error"),
        ):
            with patch.object(bench.auditor, "call_dsh_headless", side_effect=exc):
                result = self.request()
            self.assertEqual((result.status, result.verdict, result.score), (status, "FAIL", 0))

    def test_elapsed_deadline(self):
        release = threading.Event()
        finished = threading.Event()

        def slow(*args, **kwargs):
            try:
                release.wait(2)
                return "{}", {}
            finally:
                finished.set()

        with patch.object(bench.auditor, "call_dsh_headless", side_effect=slow):
            try:
                result = self.request(timeout=.02)
                self.assertEqual(result.status, "timeout")
            finally:
                release.set()
                self.assertTrue(finished.wait(1))

    def test_markdown_and_companion_json(self):
        passed = self.score("single_image_jpeg", PROBE)
        passed.raw_response = json.dumps(PROBE)
        failed = bench.Result("other/model", "single_image_jpeg", status="timeout", notes=["Time limit"])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            md, raw = bench.write_reports([failed, passed], "medium", 90, root / "custom.md",
                                          results_dir=root / "results")
            self.assertEqual(md, root / "custom.md")
            self.assertEqual(raw.parent, root / "results")
            self.assertIn("Time limit", md.read_text(encoding="utf-8"))
            report = json.loads(raw.read_text(encoding="utf-8"))
            self.assertEqual(report["leaderboard"][0]["model"], passed.model)
            self.assertEqual(report["results"][1]["raw_response"], passed.raw_response)
            self.assertEqual(report["results"][0]["status"], "timeout")


if __name__ == "__main__":
    unittest.main()
