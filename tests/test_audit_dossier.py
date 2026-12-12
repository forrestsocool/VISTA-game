"""Coverage for cloud-phone investigation snapshots and staging."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vista.benchmarks.cloudphone.audit_dossier import (
    build_dossier,
    dossier_prompt_contract,
    stage_dossier,
)


class AuditDossierTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.root = self.workspace / "run"
        self.artifacts = self.root / "artifacts"
        self.visuals = self.artifacts / "context" / "visuals"
        self.visuals.mkdir(parents=True)
        self.events = self.artifacts / "events.jsonl"

    def write_jsonl(self, path: Path, records: list[dict], *, tail: bytes = b"") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = "".join(json.dumps(record) + "\n" for record in records)
        path.write_bytes(lines.encode("utf-8") + tail)

    def read_jsonl(self, path: Path) -> list[dict]:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def observation(
        self, moment: str, index: int, *, source_id: str | None = None,
        ext: str = "webp", mtime: float = 9800, create: bool = True,
    ) -> dict:
        data = f"visual bytes at index {index}".encode()
        if create:
            frame = self.visuals / f"turn_{index:06d}_frame_0.{ext}"
            frame.write_bytes(data)
            os.utime(frame, (mtime, mtime))
        return {
            "moment": moment,
            "kind": "current",
            "views": [{
                "view": "screen",
                "source_id": source_id or moment,
                "sha256": hashlib.sha256(data).hexdigest(),
                "mime_type": f"image/{ext}",
            }],
        }

    def action(
        self, call_id: str, decision: int, observations: list[dict], *,
        ts: float | None = None, tool: str = "tap", changed: bool = True,
    ) -> list[dict]:
        args = {"x": 30, "y": 45} if tool == "tap" else {}
        step = {"event": "cloudphone_step", "decision": decision, "changed": changed}
        if ts is not None:
            step["ts"] = ts
        return [
            {"event": "tool_started", "call_id": call_id, "tool": tool, "arguments": args},
            {
                "event": "evidence_event",
                "reference": decision * 2,
                "action": {"name": tool, "arguments": args},
                "environment": True,
                "result": "Evidence result",
                "success": True,
                "observation": observations,
            },
            {
                "event": "tool_result", "call_id": call_id, "success": True,
                "text": "Action\ncompleted", "observation": observations,
            },
            step,
        ]

    def test_sliding_window_excludes_lower_bound_and_future_then_prunes_readonly_link(self):
        records = []
        for i, ts in enumerate((6400, 6401, 10000, 10001), start=1):
            frame = self.observation(f"decision-{i:04d}-frame-0", i - 1, mtime=ts)
            records += self.action(f"call-{i}", i, [frame], ts=ts)
        self.write_jsonl(self.events, records)
        expired_source = self.visuals / "turn_000001_frame_0.webp"
        expired_source.chmod(0o400)
        originals = {
            path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
            for path in self.visuals.iterdir()
        }

        first = build_dossier(self.workspace, as_of=10000)
        self.assertEqual(first.dossier_dir, self.artifacts / "auditor" / "window_1h")
        self.assertEqual((first.action_count, first.frame_count), (2, 2))
        rows = self.read_jsonl(first.dossier_dir / "actions.jsonl")
        self.assertEqual([row["ts"] for row in rows], [6401, 10000])
        first_link = first.dossier_dir / rows[0]["frame_file"]
        self.assertTrue(first_link.samefile(expired_source))
        self.assertFalse(first_link.is_symlink())

        second = build_dossier(self.root, as_of=10002)
        self.assertEqual(first.dossier_dir, second.dossier_dir)
        self.assertFalse(first_link.exists())
        self.assertEqual(
            sorted(path.name for path in (second.dossier_dir / "frames").iterdir()),
            ["turn_000002_frame_0.webp", "turn_000003_frame_0.webp"],
        )
        self.assertEqual(self.read_jsonl(second.dossier_dir / "actions.jsonl")[0]["turn"], 3)
        self.assertEqual(
            originals,
            {
                path.name: (path.read_bytes(), path.stat().st_mode, path.stat().st_mtime_ns)
                for path in self.visuals.iterdir()
            },
        )
        self.assertEqual(json.loads(second.manifest_path.read_bytes()), second.manifest)
        self.assertEqual(second.manifest["as_of_iso"], "1970-01-01T02:46:42+00:00")
        self.assertEqual(second.manifest["window_start_iso"], "1970-01-01T01:46:42+00:00")
        self.assertTrue(all(not Path(value).is_absolute() for value in second.manifest["paths"].values()))

    def test_replay_joins_exact_source_indices_decisions_and_stdout_calls(self):
        initial = self.observation("decision-0000-frame-0", 0)
        extra = self.observation("inspection", 1, ext="png")
        first = self.observation("decision-0042-frame-0", 2, source_id="source-a")
        second = self.observation("decision-0042-frame-1", 3, source_id="source-b", ext="png")
        first["kind"] = "historical"
        archive = self.artifacts / "evidence" / second["views"][0]["sha256"]
        archive.parent.mkdir()
        second_path = self.visuals / "turn_000003_frame_0.png"
        second_path.rename(archive)
        records = [
            {"event": "evidence_event", "observation": [initial], "reference": 0, "action": None},
            {"event": "evidence_event", "observation": [initial, extra], "reference": 91},
            {"event": "tool_started", "call_id": "inspect", "tool": "read_guide", "arguments": {}},
            {"event": "tool_result", "call_id": "inspect", "success": True, "text": "Memory"},
            *self.action("wanted", 42, [first, second], ts=9901, changed=False),
        ]
        self.write_jsonl(self.events, records, tail=b'{"event":"evidence_event","observation":[')
        long_thought = "Check the last result before repeating. " * 20
        stdout = self.root / "transport" / "io" / "segment_003.stdout.jsonl"
        self.write_jsonl(stdout, [
            {"method": "item/completed", "params": {
                "turnId": "other", "item": {
                    "type": "reasoning", "id": "rs-other", "summary": ["Another turn"],
                },
            }},
            {"method": "item/reasoning/summaryTextDelta", "params": {
                "turnId": "t42", "itemId": "rs-42", "delta": long_thought,
            }},
            {"method": "item/completed", "params": {
                "turnId": "t42", "item": {"type": "reasoning", "id": "rs-42", "summary": []},
            }},
            {"method": "item/tool/call", "params": {"turnId": "t42", "callId": "wanted"}},
            {"method": "item/completed", "params": {
                "turnId": "t42", "completedAtMs": 9902250,
                "item": {"type": "dynamicToolCall", "id": "wanted"},
            }},
        ], tail=b'{"method":"item/comp')

        snapshot = build_dossier(self.root, as_of=10000)
        self.assertEqual(snapshot.action_count, 1)
        self.assertEqual(snapshot.frame_count, 2)
        self.assertEqual(self.read_jsonl(snapshot.dossier_dir / "actions.jsonl"), [{
            "turn": 42,
            "event": 84,
            "ts": 9902.25,
            "iso_time": "1970-01-01T02:45:02.250000+00:00",
            "ts_estimated": False,
            "call_id": "wanted",
            "tool": "tap",
            "args": {"x": 30, "y": 45},
            "changed": False,
            "success": True,
            "result_brief": "Action completed",
            "thought_brief": long_thought.strip()[:400],
            "frame_file": "frames/turn_000002_frame_0.webp",
            "frame_files": ["frames/turn_000002_frame_0.webp", "frames/turn_000003_frame_0.png"],
        }])
        fallback = snapshot.dossier_dir / "frames" / second_path.name
        self.assertEqual(fallback.read_bytes(), archive.read_bytes())
        self.assertFalse(second_path.exists())

    def test_rollout_recovers_call_timestamp_and_thought_without_leaking_to_next_turn(self):
        self.write_jsonl(self.events, [
            *self.action("from-rollout", 1, [self.observation("decision-0001-frame-0", 0)], ts=9900),
            *self.action("next", 2, [self.observation("decision-0002-frame-0", 1)], ts=9930),
        ])
        rollout = self.root / "transport" / "state" / "sessions" / "2026" / "12" / "11" / "rollout-1.jsonl"
        self.write_jsonl(rollout, [
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "response_item", "payload": {
                "type": "reasoning", "summary": [{"type": "summary_text", "text": "Inspect state."}],
                "content": [{"text": "Unpublished detail"}],
            }},
            {"type": "response_item", "timestamp": "1970-01-01T02:45:01Z", "payload": {
                "type": "function_call", "call_id": "from-rollout",
            }},
            {"type": "response_item", "timestamp": "1970-01-01T02:45:02Z", "payload": {
                "type": "function_call_output", "call_id": "from-rollout",
            }},
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "response_item", "payload": {"type": "function_call", "call_id": "next"}},
        ], tail=b'{"payload":{"type":"reasoning","summary":["\xc3')

        snapshot = build_dossier(self.root, as_of=10000)
        first, second = self.read_jsonl(snapshot.dossier_dir / "actions.jsonl")
        self.assertEqual((first["ts"], first["thought_brief"]), (9902, "Inspect state."))
        self.assertEqual((second["ts"], second["thought_brief"]), (9930, ""))
        self.assertFalse(first["ts_estimated"])

    def test_mtime_fallback_and_missing_timestamps_obey_their_limits(self):
        records = []
        for i, ts in enumerate((6000, 9600, 9700, 9800), start=1):
            records += self.action(
                str(i), i, [self.observation(f"decision-{i:04d}-frame-0", i - 1, mtime=ts)]
            )
        for i in range(5, 8):
            records.append({"event": "tool_started", "call_id": str(i), "tool": "wait"})
        self.write_jsonl(self.events, records)

        snapshot = build_dossier(self.root, as_of=10000, max_frames=2)
        rows = self.read_jsonl(snapshot.dossier_dir / "actions.jsonl")
        self.assertEqual([row["call_id"] for row in rows], ["2", "3", "4", "6", "7"])
        self.assertEqual([row["ts"] for row in rows], [9600, 9700, 9800, None, None])
        self.assertEqual([row["ts_estimated"] for row in rows], [True, True, True, False, False])
        self.assertIsNone(rows[0]["frame_file"])
        self.assertEqual(snapshot.frame_count, 2)
        self.assertTrue(any("timestamps were unavailable" in note for note in snapshot.manifest["coverage_notes"]))

    def test_default_frame_limit_keeps_the_latest_600(self):
        records = []
        for index in range(601):
            frame = self.observation(f"decision-{index + 1:04d}-frame-0", index)
            records += self.action(f"call-{index}", index + 1, [frame], ts=9600)
        self.write_jsonl(self.events, records)

        snapshot = build_dossier(self.root, as_of=10000)

        self.assertEqual((snapshot.action_count, snapshot.frame_count), (601, 600))
        rows = self.read_jsonl(snapshot.dossier_dir / "actions.jsonl")
        self.assertIsNone(rows[0]["frame_file"])
        self.assertEqual(rows[1]["frame_file"], "frames/turn_000001_frame_0.webp")
        self.assertEqual(rows[-1]["frame_file"], "frames/turn_000600_frame_0.webp")

    def test_unverified_visual_cannot_supply_a_timestamp(self):
        observation = self.observation("decision-0001-frame-0", 0)
        (self.visuals / "turn_000000_frame_0.webp").write_bytes(b"wrong pixels")
        self.write_jsonl(self.events, self.action("wrong-frame", 1, [observation]))

        snapshot = build_dossier(self.root, as_of=10000)
        row, = self.read_jsonl(snapshot.dossier_dir / "actions.jsonl")
        self.assertIsNone(row["ts"])
        self.assertIsNone(row["frame_file"])
        self.assertEqual(snapshot.frame_count, 0)

    def test_latest_six_completed_audits_are_indexed_even_when_older_than_window(self):
        archive_dir = self.artifacts / "auditor"
        archive_dir.mkdir()
        audits = {}
        for i in reversed(range(1, 9)):
            name = f"audit_19700101-00000{i}.json"
            audit = {
                "timestamp": float(i),
                "model": "audit-model",
                "effort": "low",
                "diagnosis": f"Diagnosis {i}",
                "directives": ["1. Verify progression"],
                "stale_or_wrong_guide_claims": ["Old claim"],
                "summary": {"actions": i},
                "usage": {"input_tokens": i * 10},
                "updated_guide": None,
            }
            audits[name] = audit
            (archive_dir / name).write_text(json.dumps(audit) + "\n", encoding="utf-8")
        (archive_dir / "audit_19700101-000009.json").write_text('{"diagnosis":', encoding="utf-8")
        (archive_dir / "audit_19700101-000010.json").write_text(
            '{"diagnosis":"Unfinished","status":"running","timestamp":10}', encoding="utf-8"
        )

        snapshot = build_dossier(self.root, as_of=10000)
        history = snapshot.dossier_dir / "history"
        self.assertEqual(snapshot.history_count, 6)
        rows = self.read_jsonl(history / "index.jsonl")
        self.assertEqual([row["timestamp"] for row in rows], list(range(3, 9)))
        for row in rows:
            with self.subTest(audit=row["file"]):
                name = row["file"]
                self.assertEqual((history / name).read_bytes(), (archive_dir / name).read_bytes())
                self.assertEqual(
                    row, {"file": name, **{key: value for key, value in audits[name].items() if key != "updated_guide"}}
                )
        updated = build_dossier(self.root, as_of=11000, history_limit=1)
        self.assertEqual(updated.history_count, 1)
        self.assertEqual(sorted(path.name for path in history.iterdir()), [
            "audit_19700101-000008.json", "index.jsonl",
        ])
        self.assertTrue(all((archive_dir / filename).exists() for filename in audits))

    def test_context_documents_preserve_utf8_and_have_deterministic_empty_paths(self):
        docs = {
            "GUIDE.md": "# 指南\r\n\r\nKeep all whitespace  ",
            "WORKING.md": "# Work\nCafé\n",
            "PLAYBOOK.md": "# Playbook\n- Observe",
            "goal.txt": "检查进度\n",
        }
        todos = {"todos": [{"id": 1, "title": "确认", "done": False}]}
        destination = self.workspace / "custom_dossier"
        snapshot = build_dossier(
            self.root, destination, as_of=10000, guide_text=docs["GUIDE.md"],
            working_text=docs["WORKING.md"], playbook_text=docs["PLAYBOOK.md"],
            goal_text=docs["goal.txt"], todos_payload=todos,
        )
        context = snapshot.dossier_dir / "context"
        self.assertEqual(snapshot.dossier_dir, destination)
        for name, value in docs.items():
            self.assertEqual((context / name).read_bytes(), value.encode("utf-8"))
        self.assertEqual(json.loads((context / "todos.json").read_bytes()), todos)

        build_dossier(self.root, destination, as_of=10001, todos_payload=[])
        self.assertEqual(sorted(path.name for path in context.iterdir()), sorted([*docs, "todos.json"]))
        self.assertTrue(all((context / name).read_bytes() == b"" for name in docs))
        self.assertEqual(json.loads((context / "todos.json").read_bytes()), [])
        build_dossier(self.root, destination, as_of=10002)
        self.assertIsNone(json.loads((context / "todos.json").read_bytes()))

    def test_stage_hardlinks_frames_and_copies_mutable_files_for_invocation(self):
        self.write_jsonl(self.events, self.action(
            "first", 1, [self.observation("decision-0001-frame-0", 0)], ts=9950
        ))
        audit = self.artifacts / "auditor" / "audit_19700101-000001.json"
        audit.parent.mkdir()
        audit.write_text('{"timestamp": 1, "diagnosis": "Prior review"}', encoding="utf-8")
        snapshot = build_dossier(self.root, as_of=10000, guide_text="Original guide")
        work_dir = self.workspace / "invocation"
        staged = stage_dossier(snapshot, work_dir)

        self.assertEqual(staged, work_dir / "dossier")
        expected = {
            "manifest.json", "actions.jsonl", "frames/turn_000000_frame_0.webp",
            f"history/{audit.name}", "history/index.jsonl", "context/GUIDE.md", "context/WORKING.md",
            "context/PLAYBOOK.md", "context/goal.txt", "context/todos.json",
        }
        self.assertEqual(
            {path.relative_to(staged).as_posix() for path in staged.rglob("*") if path.is_file()},
            expected,
        )
        for name in expected:
            with self.subTest(path=name):
                target = staged / name
                original = snapshot.dossier_dir / name
                self.assertFalse(target.is_symlink())
                self.assertEqual(target.read_bytes(), original.read_bytes())
                self.assertEqual(target.samefile(original), name.startswith("frames/"))

        build_dossier(self.root, as_of=14000, guide_text="Refreshed guide")
        self.assertEqual((staged / "context" / "GUIDE.md").read_bytes(), b"Original guide")
        self.assertTrue((staged / "frames" / "turn_000000_frame_0.webp").is_file())
        self.assertEqual(json.loads((staged / "manifest.json").read_bytes())["as_of"], 10000)
        with self.assertRaisesRegex(ValueError, "rebuilt before it could be staged"):
            stage_dossier(snapshot, work_dir, subdir="stale")
        self.assertFalse((work_dir / "stale").exists())

    def test_build_and_stage_copy_frames_if_hardlinks_are_unavailable(self):
        self.write_jsonl(self.events, self.action(
            "first", 1, [self.observation("decision-0001-frame-0", 0)], ts=9950
        ))
        with patch("vista.benchmarks.cloudphone.audit_dossier.os.link", side_effect=OSError(errno.EXDEV, "cross-device")):
            snapshot = build_dossier(self.root, as_of=10000)
            stage = stage_dossier(snapshot, self.workspace / "invocation", subdir="review")
        original = self.visuals / "turn_000000_frame_0.webp"
        for root in (snapshot.dossier_dir, stage):
            frame = root / "frames" / original.name
            self.assertTrue(frame.is_file())
            self.assertFalse(frame.is_symlink())
            self.assertFalse(frame.samefile(original))
            self.assertEqual(frame.read_bytes(), original.read_bytes())
            self.assertEqual(frame.stat().st_mtime, original.stat().st_mtime)

    def test_prompt_contract_names_paths_and_requires_only_four_json_fields(self):
        prompt = dossier_prompt_contract(
            ["detail.png", "full_screen.jpg"], action_count=12, frame_count=11, history_count=6
        )
        for text in (
            "read-only", "1-hour", "12 actions", "11 frames", "6 prior audits", "full_screen.jpg",
            "dossier/manifest.json", "dossier/actions.jsonl", "dossier/history/index.jsonl",
            "dossier/frames/*.webp", "dossier/context/*", "read_image",
            "loops", "missed clicks", "progression claims",
            "Do not create, edit, or delete any files", "Return only one valid JSON object",
            "exactly these four fields", "diagnosis", "stale_or_wrong_guide_claims",
            "updated_guide", "directives",
        ):
            self.assertIn(text, prompt)
        self.assertLess(prompt.index("full_screen.jpg"), prompt.index("dossier/manifest.json"))
        self.assertNotIn("detail.png", prompt)
        self.assertIn("review/manifest.json", dossier_prompt_contract([], dossier_subdir="review"))


if __name__ == "__main__":
    unittest.main()
