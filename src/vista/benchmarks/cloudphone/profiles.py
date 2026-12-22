"""VISTA action contracts and session policy for browser cloud-phone games."""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any

from vista.core.contracts import Capability, Effect, ToolSpec
from vista.core.game_memory import SPEND_SCHEMA
from vista.core import handbook
from vista.core.playbook import PLAYBOOK_POLICY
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
from vista.core.trades import REPRICE_SCHEMA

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
    "record_asset",
    "record_fact",
    "record_vitals",
    "register_hud_anchor",
    "schedule_task",
    "record_trade",
    "sync_listings",
    "read_playbook",
    "write_guide",
    "read_working",
    "write_working",
    "update_audit_todo",
    "update_user_directive",
    "save_compact_checkpoint",
)


def _bounded_number(description: str, minimum: int, maximum: int) -> dict[str, Any]:
    return {
        "type": "integer",
        "minimum": minimum,
        "maximum": maximum,
        "description": f"{description} Inclusive range: {minimum} to {maximum}.",
    }


def action_specs(*, allow_reload: bool = True, survival: bool = False) -> tuple[ToolSpec, ...]:
    """One browser interaction per tool call.

    Coordinates are always in the coordinate space of the most recently
    supplied screenshot.  The host maps them to the page or capture element,
    including any device-pixel scale factor.
    """

    image_bound = MAX_FRAMES_PER_DECISION
    intent = {
        "topic": {"type": "string", "minLength": 1, "maxLength": 80,
                  "description": "Exact feature or item label on entry or change, for automatic recall."},
        "intent": {"type": "string", "enum": ["ui", "spend", "reprice"],
                   "description": "ui for free navigation, reprice for cancelling/editing a listing, "
                                  "spend for any resource consumption or upgrade."},
        "reprice": REPRICE_SCHEMA,
        "spend": SPEND_SCHEMA,
    }
    required = ["x", "y"] + (["intent"] if os.getenv("VISTA_MEMORY_DIR") else [])
    if handbook.enabled():
        intent["spend"] = {**SPEND_SCHEMA, "properties": {
            **SPEND_SCHEMA["properties"], **handbook.SPEND_FIELDS,
        }}
    specs: list[ToolSpec] = [
        ToolSpec(
            "tap",
            (
                "Tap a point on the cloud-phone screen. Use coordinates from the "
                "most recent supplied screenshot. A positive duration_ms produces "
                "a long press (or use `long_press`). This changes the environment "
                "and costs one decision."
            ),
            {
                "type": "object",
                "additionalProperties": False,
                "required": required,
                "properties": {
                    **intent,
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
            "long_press",
            (
                "Long-press (press and hold) a point on the cloud-phone screen—"
                "ideal for holding skill/quickslot icons (e.g., auto-use toggles "
                "or tooltips), item context menus, charging actions, or hold-to-"
                "confirm buttons. Coordinates come from the most recent screenshot "
                "(default duration_ms is 900). Costs one decision."
            ),
            {
                "type": "object",
                "additionalProperties": False,
                "required": required,
                "properties": {
                    **intent,
                    "x": _bounded_number("Horizontal screenshot pixel.", 0, 100_000),
                    "y": _bounded_number("Vertical screenshot pixel.", 0, 100_000),
                    "duration_ms": _bounded_number(
                        "Target hold duration in milliseconds (default 900).",
                        300,
                        10_000,
                    ),
                },
            },
            Capability.ACTION,
            Effect.ENVIRONMENT,
            max_images=image_bound,
            costs={"game_decisions": 1},
        ),
        ToolSpec(
            "tap_sequence",
            (
                "Execute 2 to 5 taps without intermediate screenshots. Reserve "
                "for a known double-tap gesture (same point, delay_ms 150-250). "
                "Guarded sessions only accept two taps within 12px and 350ms. "
                "Use separate taps across panels, claims and confirmations. "
                "This changes the environment and costs one decision."
            ),
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["steps"],
                "properties": {
                    "steps": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 5,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["x", "y"],
                            "properties": {
                                "x": _bounded_number(
                                    "Horizontal screenshot pixel.", 0, 100_000
                                ),
                                "y": _bounded_number(
                                    "Vertical screenshot pixel.", 0, 100_000
                                ),
                                "delay_ms": _bounded_number(
                                    "Milliseconds to wait after this tap before the next tap (default 400).",
                                    100,
                                    3_000,
                                ),
                            },
                        },
                    }
                },
            },
            Capability.ACTION,
            Effect.ENVIRONMENT,
            max_images=image_bound,
            costs={"game_decisions": 1},
        ),
        ToolSpec(
            "long_press_drag",
            (
                "Press and hold at (x1, y1) for hold_ms, then drag smoothly to "
                "(x2, y2) and release—ideal for mobile UI gestures that require "
                "holding before dragging (e.g., pulling down a quickslot skill "
                "icon to toggle auto-use, grabbing and moving items/skills, or "
                "hold-to-aim controls). Default hold_ms=500, duration_ms=350. "
                "Costs one decision."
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
                    "hold_ms": _bounded_number(
                        "Milliseconds to hold at (x1, y1) before dragging (default 500).",
                        150,
                        5_000,
                    ),
                    "duration_ms": _bounded_number(
                        "Drag duration in milliseconds after hold (default 350).",
                        50,
                        10_000,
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
                "Press one browser keyboard key or Android system navigation button, "
                "for example Home, Back, Recents, Enter, Escape, ArrowUp, Backspace, "
                "or a single character. On cloud-phone clients whose navigation bar "
                "sits outside the video frame, use Home, Back (or Escape), and "
                "Recents here to navigate Android."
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
    ]
    if allow_reload:
        specs.append(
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
            )
        )
    if survival:
        for i, spec in enumerate(specs):
            schema = spec.public_definition()["inputSchema"]
            schema.setdefault("required", []).append("hp")
            schema["properties"]["hp"] = {
                "description": "Player HP [current,max] on the latest screenshot, null if unreadable.",
                "type": ["array", "null"], "minItems": 2, "maxItems": 2,
                "items": {"type": "integer", "minimum": 0, "maximum": 10**12},
            }
            if spec.name in ("tap", "key", "swipe", "long_press"):
                schema["properties"]["rescue"] = {
                    "description": "Only for an immediate survival action. Never authorizes spending.",
                    "enum": ["heal", "escape", "close", "revive"],
                }
            specs[i] = replace(spec, input_schema=schema)
    return tuple(specs)


def system_prompt(
    *,
    goal: str,
    max_decisions: int,
    viewport_width: int,
    viewport_height: int,
    input_mode: str,
    allow_reload: bool = True,
) -> str:
    decision_limit = (
        "There is no fixed decision limit; continue until the game ends or the user stops."
        if max_decisions == 0
        else f"This run has at most {max_decisions} decisions."
    )
    action_list = (
        "tap, long_press, long_press_drag, tap_sequence, swipe, press keys, type text, wait, and reload"
        if allow_reload
        else "tap, long_press, long_press_drag, tap_sequence, swipe, press keys, type text, and wait"
    )
    return "\n\n".join(
        (
            "You are controlling a browser-hosted cloud phone. The supplied "
            "screenshots are the only source of truth about the device. You can "
            f"{action_list} through tools. For stubborn mobile UI controls "
            "(such as quickslot auto-use toggles, skill tooltips, or context "
            "menus), try `long_press`, `long_press_drag` (hold then drag, e.g. "
            "pulling down a quickslot), or a short directional `swipe` on the "
            "control rather than repeating taps or pressing Android `Home`. "
            "For Android system navigation (Home / Back / Recents), use the "
            "`key` tool with `Home`, `Back`, or `Recents` only when actually "
            "needed, rather than trying to tap outside the cropped screen.",
            (
                f"Objective: {goal.strip()}\n\n"
                "The most recent screenshot defines the tap and swipe coordinate "
                "space. Use its exact pixel width and height. The capture size can "
                "change during a run when browser zoom, DPI, or window size changes, "
                f"so do not assume the initial requested viewport "
                f"({viewport_width}x{viewport_height}) is still current. The host "
                "maps screenshot pixels to the browser element and handles the "
                "cloud-phone client."
            ),
            PLAYBOOK_POLICY,
            "Use schedule_task to plan recurring PLAYBOOK goals and report checked or blocked "
            "with live evidence. DUE means check at a safe break. Never retry BLOCKED work. "
            "When level, eligibility or resources become visible or change, use record_fact "
            "with the exact watched topic/field and raw value or record_asset for asset:item. "
            "A changed condition permits rechecking only. Report audit outcomes separately. "
            "Plan seller and repricing tasks with proof=listings or proof=reprice respectively. "
            "On the seller panel call sync_listings immediately, including pending registrations. "
            "For each active order open the matching public market item detail or price chart. "
            "Read the latest completed sale per unit for the exact variant via inspect. "
            "Use record_trade stage=priced source=market_last_sale with the same lot key. "
            "Personal history only shows your own sales. Neither it, asks nor averages establish "
            "market value. If evidence is unavailable use schedule_task retry, never guess. "
            "Apply PLAYBOOK rules before any change. Before cancelling or editing an order use "
            "intent=reprice with reprice plan. If confirmation consumes resources use intent=spend "
            "with both plans. Never cancel to discover the minimum. If minimum total, fees or "
            "relisting eligibility are unknown or target invalid, keep the existing listing. "
            "Resync the seller panel after changes. "
            "Check settlement and wallet delta separately.",
            "Include topic on tap/long_press when opening or switching features. "
            "On first entry, material changes or contradictions use record_fact with the exact "
            "feature label. Separate durable discoveries from counts, eligibility and settlements. "
            "Unknown today cannot erase prior proof. Resolve conflicts on screen.",
            "Record visible core progression scalars (level, stage, combat power/rating, "
            "primary currency, and idle bound containers) with record_fact/record_asset "
            "at first sight and after material changes. "
            "Call record_vitals on zone changes, deaths/revivals, supply checks, or power "
            "changes so long-term power growth, supply burn rate, and dynamic wait caps stay "
            "accurate. On the first clear main-screen HUD (no full-screen overlay), call "
            "register_hud_anchor(kind='hp_bar', region=...) once (and again if a sub-screen "
            "moves the HP bar to a different spot; up to 3 positions are tracked) so the host "
            "can interrupt long waits early if HP drops. Before leaving a safe zone for combat, "
            "record the shortest 1-2 step `emergency_retreat` path (town teleport, return "
            "scroll, exit dungeon, or safe disengage) in GUIDE.md; whenever an EMERGENCY "
            "RETREAT OVERRIDE alert fires (<45% HP), immediately stop menus/market/combat and "
            "retreat to safety to recover and refill supplies. In non-safe combat zones keep "
            "wait short (<=10s "
            "normal combat, <=3-5s when losing HP or low on supplies—never wait 30s while "
            "bleeding). Before opening multi-step full-screen panels (market, crafting, shop, "
            "bag sorting) that cover the HP bar, return to a safe zone or disengage combat. "
            "Before paid dungeons, bosses, or combat AFK verify 3 checks: recovery supply "
            "above safe floor, auto-recovery enabled, and healthy HP; after 1 paid-dungeon "
            "death or 2 free-boss deaths log record_vitals(status='died') and lock retries "
            "in farming until power rises >=10% or a major upgrade is verified. Cap dead-end "
            "market searches (~15 steps without verifiable completed sale -> record retry and "
            "exit instead of looping). "
            "When ACTIVE_USER_DIRECTIVES are present, prioritize them over routine "
            "autonomous farming/audits while respecting hard safety redlines; once verified "
            "on screen, answered, or superseded, close them promptly via update_user_directive. "
            "Use a single tap for spending, including upgrades and using up any item, even bound. "
            "Never use a sequence, key or "
            "gesture to confirm costs. Audit proposals never authorize consumption. Use "
            "record_asset for each exact stack on the current confirmation event. "
            "Set intent=ui for free interactions. For intent=spend name the feature in topic and "
            "include spend with current event, applicable rule (from PLAYBOOK or active user "
            "directive, plus directive_id when fulfilling one; pure bound zero-risk items or "
            "bound materials paired with a small <=10% ordinary currency fee do not require a "
            "verbatim PLAYBOOK quote), visible prerequisite and reserve basis, "
            "destruction risk, and every consumed resource's spendable balance, total cost and "
            "reserved amount (for safe upgrades with zero destruction risk, list only consumed "
            "materials/currency in costs—pass the preserved target item in spend.target with "
            "preserved=true, and keeps_tradable=true when upgrading a tradable target after "
            "verifying the preview does not destroy or bind it). Never guess zero "
            "reserve on shared currencies. Protecting a tradable item forbids consuming, "
            "destroying, blind selling, or binding it—not read-only preview inspection (intent=ui) "
            "or a verified 0%-risk non-binding value-add upgrade using bound materials. "
            "Do not restrict safe upgrades only to equipped items: "
            "also consider unequipped items for upgrade-before-equip, collection/turn-in "
            "thresholds, or trade value-add when net gain is positive. "
            "When bound material balance alone covers a recipe cost but a confirmation dialog "
            "warns that a same-named tradable stack exists, run a 1-unit bounded probe (record "
            "both bound and tradable balances before, execute 1 unit citing bound cost, verify "
            "bound decreased while tradable stayed unchanged, log consumption priority in "
            "write_guide(topic='resources', mode='append', ...), then proceed in batch if confirmed). "
            "For multi-hop crafting or unknown bag chests/fragments/blueprints, inspect the item "
            "tooltip (tap or long_press) and follow its built-in use/craft/source navigation link "
            "instead of wandering unrelated shops, and log its purpose & usage in "
            "write_guide(topic='items', mode='append', ...). For unknown bound zero-risk "
            "containers or core crafting/upgrade menus, prefer a single bounded safe probe "
            "(e.g. open 1 bound box or perform 1 safe upgrade) and verify actual capability "
            "gains afterward instead of looping read-only forever.",
            (
                "Re-locate targets on the current panel. GUIDE and review coordinates "
                "can be stale. After a scroll check the row label beside the button. "
                "Check both ends of a drag on this layout. When a tap "
                "seems ineffective, wait once for a settled frame and inspect the local "
                "control before retrying. Do not blindly toggle a menu or cancel matching. "
                "For audit work, keep one objective active. Record in_progress with "
                "the next check before changing panels or waiting through combat. "
                "Report results promptly. Verify a claim by its stamp or item change, "
                "and report currency separately using matching icons and before/after "
                "balances. Never assume unlabeled rewards are spendable money. "
                "In crowded areas verify the NPC name and dialog before choosing an option. "
                "After two misses switch route. Never exit a team or dungeon or spend on "
                "a confirmation screen without verifying the target, cost and consequence. "
                "After a prerequisite changes, return to the original goal at the first safe break."
            ),
            (
                f"Input mode: {input_mode}. Each action costs one decision. "
                f"{decision_limit} Call action tools directly with minimal or no "
                "commentary—do not narrate routine taps or restate obvious screen "
                "changes. Keep reasoning brief unless stuck or making a key choice. "
                "After an action tool executes, the host ends the turn to deliver "
                "the next screenshot—ignore any 'aborted by user' turn-interruption "
                "notice; the action already executed."
            ),
            (
                "Use `inspect` sparingly (only when stuck, after no screen change, "
                "or for genuinely small/ambiguous UI) and `read_pixels` only for "
                "exact color checks. Use record_asset at first discovery and after material "
                "changes. For risky actions recall relevant facts with read_guide(query=label). "
                "Keep GUIDE concise for global UI controls & index, WORKING for immediate state, "
                "and store durable domain knowledge progressively via "
                "write_guide(topic='roadmap'|'resources'|'items'|'progression'|'farming', mode='append'|'replace', ...) "
                "and load on demand via read_guide(topic=...). Menus and sub-options evolve with "
                "level, stage progress, and newly acquired items: log unlock gates with the level/item "
                "condition in `roadmap` and re-check previously missing/locked menus after leveling up "
                "or acquiring key items. Also preview Main/Side/Hidden quest and milestone reward screens "
                "(even currently locked ones) and log entry requirements + guaranteed rewards in `roadmap` "
                "so you can sequence optimal paths and avoid crafting slots soon rewarded for free. "
                "Always scope risk/failure notes to the exact item, slot, and level/tier observed—never "
                "write a blanket ban on an entire upgrade or crafting menu. "
                "Distinguish preview, actual outcome and historical evidence. "
                "Keep feature access separate from use. Record untested, panel opened, "
                "explicit restriction (quote it), and completed action separately. "
                "Never infer a lock from an unvisited icon or an empty balance."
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
    allow_reload: bool = True,
    survival: bool = False,
) -> AgentProfile:
    if backend not in {"codex", "claude"}:
        raise ValueError("Unknown backend")
    actions = tuple(spec.name for spec in action_specs(allow_reload=allow_reload))
    system = system_prompt(
        goal=goal,
        max_decisions=max_decisions,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        input_mode=input_mode,
        allow_reload=allow_reload,
    )
    vista_tools = tuple(
        name
        for name in VISTA_TOOLS
        if backend == "codex" or name != "save_compact_checkpoint"
    )
    if handbook.enabled():
        system += (
            "\nUse record_fact(domain=..., triggers=...) for item tap/hold shortcuts, scoped "
            "recipes and risks, unlock requirements and guaranteed quest rewards. Check future "
            "rewards before crafting; revisit gated menus on level/item changes. Inspect idle "
            "gear for safe growth or positive net completed-sale value after costs. Record "
            "preserved equipment and include spend.upgrade for upgrades. For mixed stacks use "
            "one exact item label with separate bindings and spend.mixed for the exact recipe. "
            "Only probe a safe authorized unit. Verify both balances before scaling. If protection "
            "is uncertain, stop. Record actual consumption priority separately from previews."
        )
    if survival:
        vista_tools += ("report_survival",)
        system += (
            "\nEvery screen action requires hp=[current,max] from the latest player HUD, even in menus. "
            "Check the leading digit against bar length. Use null on mismatch or unreadable text. Never guess, "
            "reuse old values or read mana. Below 45% HP or "
            "during danger, prioritize immediate verified healing, free escape, closing a panel or "
            "free revival. Mark only these actions rescue=heal/escape/close/revive. To close, tap "
            "the visible X or exit icon, not the panel title. No map browsing. "
            "Call report_survival on zone/activity changes, deaths, recovery, supply and power changes. "
            "Calibrate the full HP track with report_survival(bar=..., hp=..., digits=...) on each new "
            "layout and update digits when maximum HP changes. Omit digits if no HP fraction is visible. "
            "Verify healthy HP, recovery enabled and supply before risky fights. Record a free escape "
            "route in GUIDE. Disengage on danger; use long menus only in safety. Stop fruitless "
            "market searches after 15 steps and schedule a retry. Avoid failed zones pending "
            "10% more base power or verified improvements. No alert authorizes spending."
        )
    return AgentProfile(
        "browser-cloudphone/vista",
        (*actions, *vista_tools),
        PromptBundle(
            system,
            "Cloud-phone screen:\n",
            step="Cloud-phone screen:\n",
            checkpoint=(
                "Save the compact checkpoint before continuing. Pass guide=null "
                "unless durable mechanics, coordinates, or currency rules "
                "materially changed (do NOT rewrite unchanged GUIDE.md), and keep "
                "working_memory concise (<120 words: current step & immediate next action)."
            ),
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
            "game_decisions": max_decisions if max_decisions > 0 else 1_000_000,
            "final_answers": max_decisions if max_decisions > 0 else 1_000_000,
            **(
                {"backend_segments": backend_segments}
                if backend_segments is not None
                else {}
            ),
            **({"tool_calls": tool_calls} if tool_calls is not None else {}),
        },
        evaluator,
    )
