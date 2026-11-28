"""VISTA action contracts and session policy for browser cloud-phone games."""

from __future__ import annotations

from typing import Any

from vista.core.contracts import Capability, Effect, ToolSpec
from vista.core.profiles import (
    AgentProfile,
    CompactionMode,
    ContextMode,
    Experiment,
    InteractionMode,
    PromptBundle,
    SessionPolicy,
)
from vista.core.prompts import vista_method

from .environment import (
    DEFAULT_MAX_DECISIONS,
    DEFAULT_SETTLE_MS,
    DEFAULT_TIMEOUT_MS,
    DEFAULT_VIEWPORT,
    MAX_FRAMES_PER_DECISION,
    PROTOCOL,
    redact_url,
)

REVISION = "browser-cloudphone-v1"
VISTA_TOOLS = (
    "inspect",
    "read_pixels",
    "history",
    "read_guide",
    "write_guide",
    "read_working",
    "write_working",
    "save_compact_checkpoint",
)


def _bounded_number(description: str, minimum: int, maximum: int) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": minimum,
        "maximum": maximum,
        "description": f"{description} Inclusive range: {minimum} to {maximum}.",
    }


def action_specs() -> tuple[ToolSpec, ...]:
    """One browser interaction per tool call.

    Coordinates are always in the coordinate space of the most recently
    supplied screenshot.  The host maps them to the page or capture element,
    including any device-pixel scale factor.
    """

    image_bound = MAX_FRAMES_PER_DECISION
    return (
        ToolSpec(
            "tap",
            (
                "Tap a point on the cloud-phone screen. Use coordinates from the "
                "most recent supplied screenshot. A positive duration_ms produces "
                "a long press. This changes the environment and costs one decision."
            ),
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["x", "y"],
                "properties": {
                    "x": _bounded_number("Horizontal screenshot pixel.", 0, 100_000),
                    "y": _bounded_number("Vertical screenshot pixel.", 0, 100_000),
                    "duration_ms": _bounded_number(
                        "How long to hold the tap in milliseconds.", 0, 10_000
                    ),
                },
            },
            Capability.ACTION,
            Effect.ENVIRONMENT,
            max_images=image_bound,
            costs={"game_decisions": 1},
        ),
        ToolSpec(
            "swipe",
            (
                "Swipe or drag from one point to another on the cloud-phone screen. "
                "Use screenshot pixels. duration_ms controls gesture speed and "
                "steps controls interpolation. This costs one decision."
            ),
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["x1", "y1", "x2", "y2"],
                "properties": {
                    "x1": _bounded_number("Start horizontal pixel.", 0, 100_000),
                    "y1": _bounded_number("Start vertical pixel.", 0, 100_000),
                    "x2": _bounded_number("End horizontal pixel.", 0, 100_000),
                    "y2": _bounded_number("End vertical pixel.", 0, 100_000),
                    "duration_ms": _bounded_number(
                        "Gesture duration in milliseconds.", 50, 10_000
                    ),
                    "steps": _bounded_number("Number of interpolation steps.", 1, 100),
                },
            },
            Capability.ACTION,
            Effect.ENVIRONMENT,
            max_images=image_bound,
            costs={"game_decisions": 1},
        ),
        ToolSpec(
            "key",
            (
                "Press one browser keyboard key, for example Enter, Escape, "
                "ArrowUp, ArrowLeft, Backspace, or a single character. Use this "
                "when the cloud-phone page maps keyboard input to the device."
            ),
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["key"],
                "properties": {
                    "key": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 64,
                        "description": "Playwright key name or one character.",
                    }
                },
            },
            Capability.ACTION,
            Effect.ENVIRONMENT,
            max_images=image_bound,
            costs={"game_decisions": 1},
        ),
        ToolSpec(
            "text",
            (
                "Type text into the focused cloud-phone input, optionally pressing "
                "Enter afterward. Use this for search boxes, login prompts, and "
                "games that accept typed answers."
            ),
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["text"],
                "properties": {
                    "text": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 500,
                        "description": "Text to type.",
                    },
                    "press_enter": {
                        "type": "boolean",
                        "description": "Press Enter after typing.",
                    },
                },
            },
            Capability.ACTION,
            Effect.ENVIRONMENT,
            max_images=image_bound,
            costs={"game_decisions": 1},
        ),
        ToolSpec(
            "wait",
            (
                "Wait for the cloud phone or stream to advance without sending an "
                "input. Use it for loading screens, animations, or real-time game "
                "time. This costs one decision."
            ),
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "ms": _bounded_number("Wait duration in milliseconds.", 0, 60_000)
                },
            },
            Capability.ACTION,
            Effect.ENVIRONMENT,
            max_images=image_bound,
            costs={"game_decisions": 1},
        ),
        ToolSpec(
            "reload",
            (
                "Reload the browser page and return the resulting screen. Use this "
                "only when the page or stream is stuck; it may reset the cloud-phone "
                "session and costs one decision."
            ),
            {"type": "object", "additionalProperties": False, "properties": {}},
            Capability.ACTION,
            Effect.ENVIRONMENT,
            max_images=image_bound,
            costs={"game_decisions": 1},
        ),
    )


def system_prompt(
    *,
    goal: str,
    max_decisions: int,
    viewport_width: int,
    viewport_height: int,
    input_mode: str,
) -> str:
    return "\n\n".join(
        (
            "You are controlling a browser-hosted cloud phone. The supplied "
            "screenshots are the only source of truth about the device. You can "
            "tap, swipe, press keys, type text, wait, and reload through tools.",
            (
                f"Objective: {goal.strip()}\n\n"
                f"The current capture is {viewport_width}x{viewport_height} pixels. "
                "All tap and swipe coordinates use that screenshot coordinate space, "
                "not CSS pixels or device pixels. The host maps them to the browser "
                "element and handles the cloud-phone client."
            ),
            (
                f"Input mode: {input_mode}. Each action costs one decision, and this "
                f"run has at most {max_decisions} decisions. The browser is paused "
                "between actions for inference. After each action, inspect the new "
                "screen and reconcile it with GUIDE.md before deciding what to do next."
            ),
            (
                "Use `inspect` to revisit an earlier screen or zoom into a region. "
                "Use `read_pixels` for exact colors and small UI details. Keep durable "
                "game rules and device layout in GUIDE.md and temporary plans in "
                "WORKING.md. Do not assume hidden app state: verify it visually."
            ),
        )
    )


def make_profile(
    *,
    goal: str,
    backend: str = "codex",
    max_decisions: int = DEFAULT_MAX_DECISIONS,
    viewport_width: int = DEFAULT_VIEWPORT[0],
    viewport_height: int = DEFAULT_VIEWPORT[1],
    input_mode: str = "touch",
) -> AgentProfile:
    if backend not in {"codex", "claude"}:
        raise ValueError("Unknown backend")
    actions = tuple(spec.name for spec in action_specs())
    system = system_prompt(
        goal=goal,
        max_decisions=max_decisions,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        input_mode=input_mode,
    )
    system += "\n\n" + vista_method(backend)
    vista_tools = tuple(
        name
        for name in VISTA_TOOLS
        if backend == "codex" or name != "save_compact_checkpoint"
    )
    return AgentProfile(
        "browser-cloudphone/vista",
        (*actions, *vista_tools),
        PromptBundle(
            system,
            "Cloud-phone screen:\n",
            step="Cloud-phone screen:\n",
            checkpoint="Save the compact checkpoint before continuing.",
            recovery=(
                "Continue this same cloud-phone task from GUIDE, WORKING, and the "
                "supplied current screen. The device has not been reset by this "
                "context handoff. Reconcile the notes with the current screen."
            ),
        ),
        SessionPolicy(
            context=ContextMode.CONTINUOUS,
            interaction=InteractionMode.TOOLS,
            compaction=CompactionMode.CHECKPOINT,
            one_action_per_turn=True,
        ),
    )


def make_experiment(
    profile: AgentProfile,
    *,
    backend: str,
    model: str,
    effort: str,
    url: str | None,
    game_id: str,
    goal: str,
    viewport_width: int,
    viewport_height: int,
    input_mode: str,
    capture_mode: str,
    capture_selector: str | None,
    max_decisions: int,
    settle_ms: int = DEFAULT_SETTLE_MS,
    login_wait_ms: int = 0,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    done_selector: str | None = None,
    score_selector: str | None = None,
    backend_segments: int | None = None,
    tool_calls: int | None = None,
) -> Experiment:
    evaluator = (
        "browser-state/done-selector"
        if done_selector
        else "browser-session/action-budget"
    )
    return Experiment(
        "Browser Cloud Phone",
        REVISION,
        PROTOCOL,
        profile,
        backend,
        model,
        effort,
        {
            "game_id": game_id,
            "url": redact_url(url),
            "goal": goal,
            "viewport": {"width": viewport_width, "height": viewport_height},
            "pixels": "browser screenshot",
            "coordinate_scale": 1.0,
            "input_mode": input_mode,
            "capture_mode": capture_mode,
            "capture_selector": capture_selector,
            "settle_ms": settle_ms,
            "login_wait_ms": login_wait_ms,
            "timeout_ms": timeout_ms,
            "done_selector": done_selector,
            "score_selector": score_selector,
            "max_decisions": max_decisions,
        },
        {
            "game_decisions": max_decisions,
            "final_answers": max_decisions,
            **(
                {"backend_segments": backend_segments}
                if backend_segments is not None
                else {}
            ),
            **({"tool_calls": tool_calls} if tool_calls is not None else {}),
        },
        evaluator,
    )
