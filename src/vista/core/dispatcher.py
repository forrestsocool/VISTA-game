"""Provider-neutral execution of the public visual-game tools."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from vista.core.audit_todos import AuditTodoLedger
from vista.core.json import canonical
from vista.core.knowledge_store import KNOWLEDGE_TOPICS, MAX_TOPIC_CHARS
from vista.core.player import ToolExecutor
from vista.core.tools import (
    MAX_GUIDE_CHARS,
    MAX_WORKING_CHARS,
    build_inspect_tool,
    schema_argument_error,
)


@dataclass(frozen=True)
class ToolExecution:
    text: str
    success: bool
    images: tuple[dict[str, Any], ...] = ()
    interrupt_after: bool = False
    boundary_reason: str | None = None


class GameToolDispatcher:
    """Execute the shared public tools against one private controller."""

    def __init__(
        self,
        *,
        controller: Any,
        guide_path: Path,
        working_path: Path,
        checkpoint_via_working: bool = False,
        interrupt_on_invalid_action_limit: bool = False,
        delegate: ToolExecutor | None = None,
        audit_todos: AuditTodoLedger | None = None,
    ) -> None:
        self.controller = controller
        self.guide_path = guide_path
        self.working_path = working_path
        self.checkpoint_via_working = checkpoint_via_working
        self.interrupt_on_invalid_action_limit = interrupt_on_invalid_action_limit
        self.delegate = delegate
        self.audit_todos = audit_todos
        self.playbook_write_conflict = getattr(
            controller, "playbook_write_conflict", lambda path: False
        )

    def execute(
        self,
        tool: str,
        arguments: Any,
        call_id: str,
    ) -> ToolExecution:
        restore_pending = bool(
            self.controller.compact_restore_marker is not None
            and self.controller.compact_restore_marker.exists()
        )
        checkpoint_pending = bool(
            self.controller.compact_checkpoint_marker is not None
            and self.controller.compact_checkpoint_marker.exists()
        )
        if getattr(self.controller, "retry_boundary_pending", False):
            return ToolExecution("Retry recovery is being delivered.", False)
        if restore_pending:
            return ToolExecution("Compact recovery is being delivered.", False)
        if checkpoint_pending and not restore_pending:
            allowed_checkpoint_tools = (
                {"read_working", "write_working"}
                if self.checkpoint_via_working
                else {"save_compact_checkpoint"}
            )
            if tool not in allowed_checkpoint_tools:
                return ToolExecution(
                    (
                        "Review and update WORKING.md so it preserves relevant "
                        "existing information and contains the complete continuation "
                        "state needed after compaction."
                        if self.checkpoint_via_working
                        else "Save the compact checkpoint before using another tool."
                    ),
                    False,
                )

        if self.delegate is not None:
            return self.delegate.execute(tool, arguments, call_id)
        if tool == "inspect":
            schema = build_inspect_tool(self.controller.display_size)["inputSchema"]
            error = next(Draft202012Validator(schema).iter_errors(arguments), None)
            if error is not None:
                return ToolExecution(schema_argument_error(error), False)
            if hasattr(self.controller, "inspection_allowed"):
                if not self.controller.inspection_allowed():
                    remaining = (
                        self.controller.inspection_cooldown_remaining()
                        if hasattr(self.controller, "inspection_cooldown_remaining")
                        else 0
                    )
                    wait_hint = (
                        f" ({remaining} more action(s) unless screen fails to change)"
                        if remaining > 0
                        else ""
                    )
                    return ToolExecution(
                        f"Inspect is on cooldown{wait_hint}. Act directly from the current "
                        "screenshot; inspect unlocks immediately if an action produces no screen change.",
                        False,
                    )
                self.controller.note_inspection()
        if not isinstance(arguments, dict):
            arguments = {}
        if tool == "read_guide":
            return self._read_guide(arguments)
        if tool == "read_playbook":
            return self._read_playbook(arguments)
        if tool == "read_working":
            return self._read_working(arguments)
        if tool == "write_guide":
            return self._write_guide(arguments)
        if tool == "write_working":
            return self._write_working(arguments)
        if tool == "update_audit_todo" and self.audit_todos is not None:
            try:
                receipt = self.audit_todos.update(arguments)
            except (OSError, ValueError):
                return ToolExecution(
                    canonical(
                        {"ok": False, "error": "The audit ledger could not be updated."}
                    ),
                    False,
                )
            return ToolExecution(canonical(receipt), receipt["ok"] is True)
        if tool in {
            "save_compact_checkpoint",
            "inspect",
            "read_pixels",
            "history",
            "play",
        }:
            response = self.controller.handle(
                {
                    "method": tool,
                    "request_id": call_id,
                    "arguments": arguments,
                }
            )
            return execution_from_response(
                response,
                interrupt_on_invalid_action_limit=(
                    self.interrupt_on_invalid_action_limit
                ),
            )
        return ToolExecution("Unknown tool.", False)

    def _read_guide(self, arguments: dict[str, Any]) -> ToolExecution:
        if set(arguments) == {"topic"} and isinstance(arguments["topic"], str):
            store = getattr(self.controller, "knowledge_store", None)
            if store is None:
                return ToolExecution("Topic knowledge store is unavailable.", False)
            try:
                topic = store.validate_topic(arguments["topic"])
                content = store.read(topic)
            except (ValueError, OSError) as exc:
                return ToolExecution(str(exc), False)
            if not content:
                return ToolExecution(
                    f"Knowledge topic '{topic}' is currently empty. "
                    f"Record durable discoveries with write_guide(topic='{topic}', mode='append', content=...).",
                    True,
                )
            return ToolExecution(f"# {topic}.md\n{content}", True)
        if set(arguments) == {"query"} and isinstance(arguments["query"], str):
            memory = getattr(self.controller, "game_memory", None)
            if memory is None:
                return ToolExecution("Archive not configured. Read current GUIDE without query.", False)
            try:
                return ToolExecution(memory.search(arguments["query"]), True)
            except OSError:
                return ToolExecution("Archive unavailable.", False)
        if arguments:
            return ToolExecution("Invalid arguments.", False)
        try:
            text = self.guide_path.read_text(encoding="utf-8", errors="replace")
            store = getattr(self.controller, "knowledge_store", None)
            if store is not None:
                try:
                    index = store.index_summary()
                except OSError:
                    index = ""
                if index:
                    text = text.rstrip() + "\n\n" + index + "\n"
            return ToolExecution(text, True)
        except OSError:
            return ToolExecution("GUIDE.md is unavailable.", False)

    def _read_working(self, arguments: dict[str, Any]) -> ToolExecution:
        if arguments:
            return ToolExecution("Invalid arguments.", False)
        try:
            return ToolExecution(
                self.working_path.read_text(
                    encoding="utf-8",
                    errors="replace",
                ),
                True,
            )
        except FileNotFoundError:
            return ToolExecution("WORKING.md does not exist.", True)
        except OSError:
            return ToolExecution("WORKING.md is unavailable.", False)

    def _read_playbook(self, arguments: dict[str, Any]) -> ToolExecution:
        if arguments:
            return ToolExecution("Invalid arguments.", False)
        playbook = getattr(self.controller, "playbook", None)
        if playbook is None:
            return ToolExecution("PLAYBOOK.md is unavailable.", False)
        try:
            return ToolExecution(playbook.read() or "PLAYBOOK.md is empty.", True)
        except OSError:
            return ToolExecution("PLAYBOOK.md is unavailable.", False)

    def _write_guide(self, arguments: dict[str, Any]) -> ToolExecution:
        content = arguments.get("content")
        if "topic" in arguments:
            topic = arguments.get("topic")
            mode = arguments.get("mode", "replace")
            if (
                not set(arguments).issubset({"content", "topic", "mode"})
                or not isinstance(topic, str)
                or topic.strip().casefold() not in KNOWLEDGE_TOPICS
                or mode not in ("replace", "append")
                or not isinstance(content, str)
                or not content.strip()
                or len(content) > MAX_TOPIC_CHARS
            ):
                return ToolExecution("Invalid knowledge topic update.", False)
            store = getattr(self.controller, "knowledge_store", None)
            if store is None:
                return ToolExecution("Topic knowledge store is unavailable.", False)
            try:
                key = store.validate_topic(topic)
                if self.playbook_write_conflict(store.path_for(key)):
                    return ToolExecution("Knowledge topic overlaps the read-only PLAYBOOK.md.", False)
                written = store.write(key, content, mode=mode)
                memory = getattr(self.controller, "game_memory", None)
                if memory is not None:
                    memory.archive(f"# {key}\n{written}", source=f"knowledge:{key}")
            except (ValueError, OSError) as exc:
                return ToolExecution(str(exc), False)
            return ToolExecution(f"Knowledge topic '{key}' updated ({mode}).", True)
        if (
            set(arguments) != {"content"}
            or not isinstance(content, str)
            or not content.strip()
            or len(content) > MAX_GUIDE_CHARS
        ):
            return ToolExecution("Invalid GUIDE.md content.", False)
        try:
            normalized = content.strip() + "\n"
            if self.playbook_write_conflict(self.guide_path):
                return ToolExecution("GUIDE.md overlaps the read-only PLAYBOOK.md.", False)
            if getattr(self.controller, "game_memory", None):
                normalized = self.controller.archive_guide(normalized)
            atomic_write_text(self.guide_path, normalized)
            seed_env = os.getenv("VISTA_SEED_GUIDE_PATH", "").strip()
            if seed_env:
                try:
                    seed_path = Path(seed_env)
                    if not self.playbook_write_conflict(seed_path):
                        seed_path.parent.mkdir(parents=True, exist_ok=True)
                        atomic_write_text(seed_path, normalized)
                except OSError:
                    pass
        except OSError:
            return ToolExecution("GUIDE.md could not be updated.", False)
        return ToolExecution("GUIDE.md updated.", True)

    def _write_working(self, arguments: dict[str, Any]) -> ToolExecution:
        content = arguments.get("content")
        checkpoint_pending = bool(
            self.checkpoint_via_working
            and self.controller.compact_checkpoint_marker is not None
            and self.controller.compact_checkpoint_marker.exists()
        )
        if (
            set(arguments) != {"content"}
            or not isinstance(content, str)
            or not content.strip()
            or len(content) > MAX_WORKING_CHARS
        ):
            return ToolExecution("Invalid WORKING.md content.", False)
        try:
            if self.playbook_write_conflict(self.working_path):
                return ToolExecution("WORKING.md overlaps the read-only PLAYBOOK.md.", False)
            atomic_write_text(self.working_path, content.strip() + "\n")
            record_method = getattr(self.controller, "record_working_write", None)
            if callable(record_method):
                record_method()
            if checkpoint_pending:
                complete_method = getattr(
                    self.controller,
                    "complete_compact_checkpoint_from_working",
                    None,
                )
                if not callable(complete_method):
                    raise RuntimeError("Compact checkpoint completion is unavailable.")
                complete_method()
        except (OSError, RuntimeError):
            return ToolExecution("WORKING.md could not be updated.", False)
        if checkpoint_pending:
            return ToolExecution(
                "WORKING.md updated; compact checkpoint ready.",
                True,
                interrupt_after=True,
                boundary_reason="compact_checkpoint_saved",
            )
        return ToolExecution("WORKING.md updated.", True)


def execution_from_response(
    response: dict[str, Any],
    *,
    interrupt_on_invalid_action_limit: bool = False,
) -> ToolExecution:
    metadata = response.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {"error": "Controller returned no metadata."}
    execution_images: list[dict[str, Any]] = []
    image = response.get("image")
    if isinstance(image, dict) and isinstance(image.get("data"), str):
        execution_images.append({**image, "steer_text": visual_result_label(metadata)})

    images = response.get("images")
    views = metadata.get("views")
    if isinstance(images, list) and isinstance(views, list):
        if len(images) != len(views):
            return _controller_image_error(
                "Controller returned mismatched inspection views."
            )
        for index, (view, view_image) in enumerate(
            zip(views, images, strict=True), start=1
        ):
            if not isinstance(view, dict) or not isinstance(view_image, dict):
                return _controller_image_error(
                    "Controller returned an invalid inspection view."
                )
            if not isinstance(view_image.get("data"), str):
                return _controller_image_error(
                    "Controller returned an invalid inspection image."
                )
            view_metadata = {
                "visual_kind": "inspection",
                "current_state_unchanged": True,
                "view_count": len(views),
                "index": index,
                **view,
            }
            execution_images.append(
                {
                    **view_image,
                    "steer_text": visual_result_label(view_metadata),
                }
            )
    invalid_action_limit = (
        interrupt_on_invalid_action_limit
        and metadata.get("invalid_action_limit") is True
    )
    checkpoint_saved = (
        response.get("ok") is True and metadata.get("checkpoint_saved") is True
    )
    boundary_reason = (
        "invalid_action_limit"
        if invalid_action_limit
        else "compact_checkpoint_saved"
        if checkpoint_saved
        else None
    )
    return ToolExecution(
        json.dumps(metadata, separators=(",", ":")),
        response.get("ok") is True,
        tuple(execution_images),
        metadata.get("retry_boundary") is True
        or invalid_action_limit
        or checkpoint_saved,
        boundary_reason,
    )


def visual_result_label(metadata: dict[str, Any]) -> str:
    if metadata.get("visual_kind") == "inspection":
        attributes = ""
        index = metadata.get("index")
        view_count = metadata.get("view_count")
        if type(index) is int:
            attributes += f' index="{index}"'
        if type(view_count) is int:
            attributes += f' count="{view_count}"'
        attributes += f' turn="{metadata.get("turn")}" frame="{metadata.get("frame")}"'
        region = metadata.get("region")
        if isinstance(region, dict):
            attributes += (
                f' region="{region.get("x")},{region.get("y")},'
                f'{region.get("width")},{region.get("height")}"'
            )
        image_size = metadata.get("image_size")
        if (
            isinstance(image_size, dict)
            and type(image_size.get("width")) is int
            and type(image_size.get("height")) is int
        ):
            attributes += f' size="{image_size["width"]}x{image_size["height"]}"'
        return f"<inspection_visual{attributes}></inspection_visual>"

    visual = metadata.get("visual")
    if not isinstance(visual, dict):
        visual = {}
    turn = visual.get("turn", metadata.get("turn"))
    frame = visual.get("final_frame")
    frame_count = visual.get("frame_count")
    attributes = ""
    detail = visual.get("detail")
    width = visual.get("width")
    height = visual.get("height")
    if isinstance(detail, str):
        attributes += f' detail="{detail}"'
    if type(width) is int and type(height) is int:
        attributes += f' size="{width}x{height}"'
    if metadata.get("recovery_observation") is True:
        meaning = "Current game state restored after context recovery."
    elif metadata.get("action_applied") is True:
        meaning = "Current game state after the action."
    else:
        meaning = "Current game state."
    return (
        f'<current_visual turn="{turn}" frame="{frame}" '
        f'frame_count="{frame_count}"{attributes}>{meaning}</current_visual>'
    )


def atomic_write_text(path: Path, content: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)


def _controller_image_error(message: str) -> ToolExecution:
    return ToolExecution(json.dumps({"error": message}, separators=(",", ":")), False)
