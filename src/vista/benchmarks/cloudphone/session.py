"""Cloud-phone decisions, screenshots, and host-side results."""

from __future__ import annotations

import io
import os
import time
from functools import partial
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops

from vista.core.audit_todos import measurements
from vista.core.contracts import (
    Effect,
    EvidenceKind,
    Observation,
    ObservationBundle,
    PublicTask,
    SubmissionSpec,
    ToolBinding,
    ToolReply,
    Visual,
)
from vista.core.hud_anchor import HudAnchorMonitor

from .environment import (
    DEFAULT_MAX_DECISIONS,
    BrowserStep,
    CloudPhoneRuntime,
    Frame,
    redact_url,
)
from .hp_detail import detail_png
from .layouts import HudLayout
from .liveness import handoff, publication_lock
from .profiles import action_specs
from .progress import ProgressMonitor, TapHistory
from .survival_monitor import REPORT, Monitor
from .survival_probe import emit, fields, traced

VIEW = "screen"
SCREEN_PROMPT = "Cloud-phone screen: use this image's exact pixel dimensions for coordinates.\n"
NO_CHANGE_TAP_RADIUS_PX = 20
NO_CHANGE_TAP_WARNING_THRESHOLD = 3


class CloudPhoneSession:
    """One browser cloud-phone run with a bounded number of decisions."""

    def __init__(
        self,
        runtime: CloudPhoneRuntime,
        *,
        game_id: str,
        goal: str,
        max_decisions: int = DEFAULT_MAX_DECISIONS,
        url: str | None = None,
        viewport: tuple[int, int] | None = None,
        input_mode: str = "touch",
        capture_mode: str = "auto",
        allow_reload: bool | None = None,
        layout: HudLayout = HudLayout(),
        survival: Monitor | None = None,
    ) -> None:
        if type(max_decisions) is not int or not 0 <= max_decisions <= 1_000_000:
            raise ValueError("max_decisions must be in 0..1000000 (0 = unlimited)")
        if not game_id.strip():
            raise ValueError("game_id must not be empty")
        if not goal.strip():
            raise ValueError("goal must not be empty")
        self.runtime = runtime
        self.survival = survival
        self.game_id = game_id
        self.goal = goal
        self.max_decisions = max_decisions
        self.input_mode = input_mode
        self.capture_mode = capture_mode
        self.decisions = 0
        self.finished = False
        self.closed = False
        self.private: list[dict[str, Any]] = []
        self.no_change_streak = 0
        self.action_warning = ""
        self._no_change_taps = 0
        self._last_no_change_tap: tuple[int, int] | None = None
        self.last_action_changed: bool | None = None
        self.last_capture_size_change: tuple[
            tuple[int, int], tuple[int, int]
        ] | None = None
        self._last_frame_png: bytes | None = None

        step = runtime.start()
        if not step.frames:
            raise RuntimeError("The cloud-phone browser returned no initial frame")
        self._last_frame_png = step.frames[-1].png
        self.layout = layout
        self.progress = ProgressMonitor(layout.progress_metrics)
        self.hud = layout.read(self._last_frame_png)
        self.hud_anchors: HudAnchorMonitor | None = None
        self._vitals_state: dict[str, Any] = {}
        self._safe_until = -1.0
        self._last_anchor_hp: dict[str, Any] | None = None
        self._occluded_combat_steps = 0
        self._bar_steps = 0
        self._bar_back_used = False
        self.action_warning = self.progress.observe(0, time.monotonic(), self.hud)
        self._taps = TapHistory()
        self.width = step.frames[-1].width
        self.height = step.frames[-1].height
        bundle = self._bundle(step.frames, 0)
        self.latest = bundle
        self.current = self._current_of(bundle)
        self._record(None, step)
        self.private[0]["state"]["hud"] = self.hud
        self.finished = bool(step.ended)
        state_url = str(step.state.get("url") or "")
        is_redfinger = "h5app.gc.com.cn" in state_url or "h5app.gc.com.cn" in str(
            url or ""
        )
        self.allow_reload = (
            allow_reload if allow_reload is not None else not is_redfinger
        )
        specs = action_specs(allow_reload=self.allow_reload, survival=bool(survival and survival.active))

        self.task = PublicTask(
            f"cloudphone/{game_id}",
            goal,
            {
                "game_id": game_id,
                "url": redact_url(url),
                "viewport": {"width": self.width, "height": self.height},
                "requested_viewport": (
                    {"width": viewport[0], "height": viewport[1]}
                    if viewport is not None
                    else None
                ),
                "input_mode": input_mode,
                "capture_mode": capture_mode,
                "max_decisions": max_decisions,
                "tools": [spec.name for spec in specs],
            },
            bundle,
        )
        # A final answer without an action is a redirection, not a game action.
        self.submission = SubmissionSpec(Effect.SUBMISSION)
        handlers = {
            "tap": partial(self._act, "tap"),
            "long_press": partial(self._act, "long_press"),
            "long_press_drag": partial(self._act, "long_press_drag"),
            "tap_sequence": partial(self._act, "tap_sequence"),
            "swipe": partial(self._act, "swipe"),
            "key": partial(self._act, "key"),
            "text": partial(self._act, "text"),
            "wait": partial(self._act, "wait"),
            "reload": partial(self._act, "reload"),
        }
        self.tools = tuple(
            ToolBinding(spec, handlers[spec.name]) for spec in specs
        )
        if survival and survival.active:
            self.tools += (ToolBinding(REPORT, lambda args: survival.report(args, self._last_frame_png)),)

    @staticmethod
    def _frame_changed(previous: bytes, current: bytes) -> bool:
        with Image.open(io.BytesIO(previous)) as before, Image.open(
            io.BytesIO(current)
        ) as after:
            before_gray = before.convert("L").resize((32, 32))
            after_gray = after.convert("L").resize((32, 32))
            diff = ImageChops.difference(before_gray, after_gray)
            pixels = (
                diff.get_flattened_data()
                if hasattr(diff, "get_flattened_data")
                else diff.getdata()
            )
            return sum(pixels) / (32 * 32) > 2.0

    # -- evidence ----------------------------------------------------------

    def _bundle(self, frames: tuple[Frame, ...], decision: int) -> ObservationBundle:
        if not frames:
            raise RuntimeError("A cloud-phone action returned no frame")
        observations = []
        for index, frame in enumerate(frames):
            moment = f"decision-{decision:04d}-frame-{index}"
            final = index == len(frames) - 1
            views = [
                Visual(
                    VIEW,
                    moment,
                    frame.png,
                    frame.width,
                    frame.height,
                    mime_type=frame.mime_type,
                )
            ]
            if final and (detail := detail_png(frame.png, self.survival)):
                with Image.open(io.BytesIO(detail)) as crop:
                    views.append(
                        Visual(
                            "hp_detail",
                            moment + "-hp",
                            detail,
                            *crop.size,
                            transform={"label": "HP detail", "source": moment},
                        )
                    )
            observations.append(
                Observation(
                    moment,
                    tuple(views),
                    EvidenceKind.CURRENT if final else EvidenceKind.HISTORICAL,
                )
            )
        return ObservationBundle(tuple(observations))

    @staticmethod
    def _current_of(bundle: ObservationBundle) -> ObservationBundle:
        return ObservationBundle(
            tuple(
                item
                for item in bundle.observations
                if item.kind == EvidenceKind.CURRENT
            )
        )

    def _record(self, action: dict[str, Any] | None, step: BrowserStep) -> None:
        self.private.append(
            {
                "decision": self.decisions,
                "action": action,
                "state": dict(step.state),
                "ended": step.ended,
                "score_text": step.score_text,
            }
        )

    def _advance(self, action: dict[str, Any], step: BrowserStep) -> ObservationBundle:
        if not step.frames:
            raise RuntimeError("A cloud-phone action returned no frame")
        current_png = step.frames[-1].png
        previous_png = self._last_frame_png
        changed = (
            previous_png is None
            or self._frame_changed(previous_png, current_png)
        )
        self.last_action_changed = changed
        self.no_change_streak = 0 if changed else self.no_change_streak + 1
        self._last_frame_png = current_png
        previous_size = (self.width, self.height)
        self.decisions += 1
        bundle = self._bundle(step.frames, self.decisions)
        self.width = step.frames[-1].width
        self.height = step.frames[-1].height
        current_size = (self.width, self.height)
        self.last_capture_size_change = (
            (previous_size, current_size) if previous_size != current_size else None
        )
        self.latest = bundle
        self.current = self._current_of(bundle)
        self._record(action, step)
        self.finished = bool(step.ended) or (
            self.max_decisions > 0 and self.decisions >= self.max_decisions
        )
        return bundle

    def _reply(self, event: str, bundle: ObservationBundle) -> ToolReply:
        if self.finished:
            event += " The cloud-phone run has ended."
        return ToolReply(
            event,
            observation=bundle,
            finished=self.finished,
            event_text=event,
        )

    # -- actions -----------------------------------------------------------

    def before_tool(self, name: str) -> None:
        """Break the tap streak even when a support tool leaves the screen unchanged."""
        if name != "tap":
            self._reset_no_change_taps()
            self._taps.reset()

    def _reset_no_change_taps(self) -> None:
        self._no_change_taps = 0
        self._last_no_change_tap = None

    def measurement_hint(self, metric: str, refs: list[int]) -> str:
        """Suggest a correction using only the player's cited frames, never close a task."""
        samples = [(i, self.private[i]["state"].get("hud", {}).get(metric))
                   for i in refs if 0 <= i < len(self.private)]
        values = [(i, value) for i, value in samples if type(value) is int]
        if len(values) < 2:
            return ""
        (start, before), (end, after) = values[0], values[-1]
        if after <= before:
            return f"No net increase in cited HUD estimates for {metric}. Check evidence or report the blocker."
        return (f"Check these HUD estimates against both images and the objective. Only if confirmed, "
                f"resubmit with event {start} -> event {end} {metric}={before}->{after} "
                "and source=<actual source>. Otherwise report in_progress or blocked.")

    def verify_measurements(self, evidence: str) -> str:
        # The cloud-phone adapter records one environment reference per decision.
        for reading in measurements(evidence):
            metric = reading["metric"]
            for ref, key in zip(reading["frames"], ("before", "after"), strict=True):
                if ref >= len(self.private):
                    return "Unknown HUD event."
                sample = self.private[ref]["state"].get("hud", {}).get(metric)
                if sample is not None and abs(sample - reading[key]) > self.layout.tolerance(metric):
                    return (
                        f"HUD estimate conflicts with {metric} at event {ref}. Recheck the icon "
                        "and use settled frames or report in_progress with the discrepancy."
                    )
        return ""

    def _guard(self, name: str, arguments: dict[str, Any]) -> str:
        if name != "tap":
            self._taps.reset()
        if self.layout.protect_back and name == "key" and arguments["key"].strip().lower() in (
            "back", "goback", "browserback", "esc", "escape"
        ):
            return "Back can exit the game. Use a visible panel close or cancel control"
        if name not in ("tap", "tap_sequence", "long_press") or not self._last_frame_png:
            return ""
        for point in arguments["steps"] if name == "tap_sequence" else [arguments]:
            x, y = point["x"], point["y"]
            warning = self.layout.warning(self._last_frame_png, self.hud, x, y, hold=name == "long_press")
            if warning:
                return warning
        if name == "tap":
            return self._taps.before(self._last_frame_png, x, y,
                                     guard=os.getenv("VISTA_RECHECK_TARGET") == "1")
        return ""

    def _act(self, name: str, arguments: Any) -> ToolReply:
        if self.survival and self.survival.active:
            with self.survival.inputs:
                return self._controlled_action(name, arguments)
        return self._controlled_action(name, arguments)

    def _controlled_action(self, name: str, arguments: Any) -> ToolReply:
        if self.control_dir is None:
            return self._execute(name, arguments)
        with publication_lock(self.control_dir):
            token = handoff(self.control_dir)
            if token.startswith("paused"):
                return ToolReply("Player unavailable. End this turn without acting.", success=False)
            return self._execute(name, arguments, token)

    control_dir: Path | None = None
    _handoff_token = ""

    def attach_hud_anchors(self, monitor: HudAnchorMonitor) -> None:
        self.hud_anchors = monitor
        if self.survival and self.survival.active:
            self.survival.anchors = monitor
        if self._last_frame_png and monitor.has_anchor("hp_bar"):
            self._last_anchor_hp = monitor.measure(self._last_frame_png, kind="hp_bar")

    def update_vitals_state(self, state: dict[str, Any]) -> None:
        if self.survival and self.survival.probe.enabled:
            self.survival.probe.record("vitals", decision=self.decisions, frame=self._last_frame_png, **fields(state))
        self._vitals_state = dict(state)
        age = max(0, time.time() - state.get("saved", time.time()))
        self._safe_until = time.monotonic() + max(0, 30 - age) if state.get("in_safe_zone") else -1
        if state.get("in_safe_zone"):
            self._occluded_combat_steps = 0

    def _dynamic_wait_limit_ms(self) -> int | None:
        limit = self.layout.wait_limit_ms
        if self.hud.get("low_hp"):
            limit = 3000
        if self._last_anchor_hp and not self._last_anchor_hp.get("occluded"):
            if self._last_anchor_hp.get("bleeding"):
                limit = min(limit, 3000) if limit is not None else 3000
        if self._vitals_state and self._vitals_state.get("in_safe_zone") is False:
            status = self._vitals_state.get("status")
            hp_pct = self._vitals_state.get("hp_pct")
            supply = self._vitals_state.get("supply")
            danger = (
                status == "bleeding"
                or (hp_pct is not None and hp_pct < 70)
                or (supply is not None and supply <= 20)
            )
            cap = 3000 if danger else 10000
            limit = min(limit, cap) if limit is not None else cap
        if self.progress.stalled:
            limit = min(limit, 5000) if limit is not None else 5000
        return limit

    def _run_wait(self, arguments: dict[str, Any]) -> tuple[BrowserStep, dict[str, Any], str]:
        requested_ms = int(arguments.get("ms", 1000))
        limit = self._dynamic_wait_limit_ms()
        target_ms = min(limit, requested_ms) if limit is not None else requested_ms
        actual = {**arguments, "ms": target_ms}
        should_chunk = bool(
            self.hud_anchors
            and self.hud_anchors.has_anchor("hp_bar")
            and target_ms > 2500
            and time.monotonic() >= self._safe_until
        )
        if not should_chunk:
            return self.runtime.act("wait", actual), actual, ""

        chunk_ms = 2000
        elapsed = 0
        baseline_hp: float | None = None
        if self._last_anchor_hp and not self._last_anchor_hp.get("occluded"):
            baseline_hp = self._last_anchor_hp.get("hp_ratio")
        step: BrowserStep | None = None
        interrupt_alert = ""
        while elapsed < target_ms:
            slice_ms = min(chunk_ms, target_ms - elapsed)
            step = self.runtime.act("wait", {**arguments, "ms": slice_ms})
            elapsed += slice_ms
            if step.ended or step.state.get("skipped") or not step.frames:
                break
            cur = self.hud_anchors.measure(step.frames[-1].png, kind="hp_bar")
            if not cur or cur.get("hp_ratio") is None:
                interrupt_alert = "WAIT INTERRUPTED: HP obscured or conflicting. Verify health now."
                break
            if cur and not cur.get("occluded") and cur.get("hp_ratio") is not None:
                ratio = float(cur["hp_ratio"])
                if baseline_hp is None:
                    baseline_hp = ratio
                drop = baseline_hp - ratio
                if ratio < 0.55 or drop >= 0.15:
                    pct = int(round(ratio * 100))
                    if ratio < 0.45:
                        interrupt_alert = (
                            f"WAIT INTERRUPTED at {elapsed / 1000:.1f}s: CRITICAL LOW HP "
                            f"({int(round(baseline_hp * 100))}% -> {pct}%)! EMERGENCY RETREAT "
                            "OVERRIDE: immediately stop menus/market/combat and execute your "
                            "recorded emergency_retreat path (in GUIDE.md) to return to a safe "
                            "zone and refill recovery supplies."
                        )
                    else:
                        interrupt_alert = (
                            f"WAIT INTERRUPTED at {elapsed / 1000:.1f}s: HP bar dropped "
                            f"({int(round(baseline_hp * 100))}% -> {pct}%). "
                            "Verify health, recovery supplies, or retreat immediately."
                        )
                    break
                baseline_hp = max(baseline_hp, ratio)
        assert step is not None
        actual = {**arguments, "ms": elapsed}
        return step, actual, interrupt_alert

    @traced
    def _execute(self, name: str, arguments: Any, token: str = "") -> ToolReply:
        self.action_warning = ""
        if self.finished:
            return ToolReply("The cloud-phone run has ended.", success=False)
        if not isinstance(arguments, dict):
            return ToolReply("Invalid action arguments.", success=False)
        interrupt_alert = ""
        if self.survival and self.survival.probe.enabled:
            emit("request",event=self.decisions, action=name, args=fields(arguments),frame=self._last_frame_png)
        try:
            resumed = token != self._handoff_token
            pending = self.survival.pending if self.survival else ""
            if self.survival and self.survival.active:
                arguments = dict(arguments)
                hp = arguments.pop("hp", False)
                confidence = arguments.pop("hp_confidence", None)
                rescue = arguments.pop("rescue", None)
                if hp is not None and not (
                    isinstance(hp, list) and len(hp) == 2
                    and all(type(n) is int for n in hp)
                    and 0 <= hp[0] <= hp[1] and hp[1] > 0
                ):
                    return ToolReply("Use hp=[current,positive maximum] or null if unreadable.", success=False)
                if not resumed and (not pending or not self.survival.escape):
                    # Without automatic input a video alert leaves the current
                    # action reference intact. Let the guard evaluate the rescue.
                    pending = self.survival.before_action(
                        self.decisions, hp, name, rescue, self._last_frame_png, arguments, confidence=confidence
                    )
                    self.survival.pending = ""
            reason = "player reconnected" if resumed else pending or self._guard(name, arguments)
            actual = arguments
            if reason:
                fresh = self.runtime.act("wait", {"ms": 250})
                if self.survival:
                    self.survival.pending = ""
                    if resumed:
                        self.survival.reset()
                # Only honor an explicitly requested Back on a persistent editor.
                # A stale frame must never turn dismissal into a game exit.
                if resumed:
                    self._handoff_token = token
                    self._taps.reset()
                    self._bar_steps = 0
                if (not resumed and not pending and name == "key" and self._bar_steps >= 2 and not self._bar_back_used
                        and not fresh.ended and not fresh.state.get("skipped")
                        and self.layout.read(fresh.frames[-1].png).get("input_bar")):
                    self._bar_back_used = True
                    step = self.runtime.act(name, arguments)
                else:
                    step = BrowserStep(fresh.frames, {**fresh.state, "skipped": reason})
            else:
                if name == "wait":
                    limit = self._dynamic_wait_limit_ms()
                    if limit is not None:
                        actual = {**arguments, "ms": min(limit, arguments.get("ms", 1000))}
                    if self.survival and self.survival.active:
                        step, actual = self.survival.wait(self.runtime, actual)
                    else:
                        step, actual, interrupt_alert = self._run_wait(arguments)
                else:
                    step = self.runtime.act(name, actual)
        except Exception as exc:
            emit("failed",event=self.decisions, error=type(exc).__name__)
            self._taps.reset()
            self._reset_no_change_taps()
            return ToolReply(
                f"The browser action failed: {type(exc).__name__}: {exc}",
                success=False,
            )
        emit("result",event=self.decisions,frame=step.frames[-1].png if step.frames else None,
             guard=reason, skipped=step.state.get("skipped"), ended=step.ended)
        bundle = self._advance({"name": name, "arguments": arguments}, step)
        self.hud = self.layout.read(step.frames[-1].png)
        alert = self.progress.observe(self.decisions, time.monotonic(), self.hud)
        if monitor := self.survival:
            if (monitor.active and rescue in ("heal", "revive")
                    and not reason and not step.ended and not step.state.get("skipped")):
                monitor.rescue_executed(rescue)
            if monitor.active and (name != "wait" or reason):
                monitor.observe(step.frames[-1].png)
            elif not monitor.active and not monitor.worker:
                monitor.observe(step.frames[-1].png)
            if monitor.active:
                monitor.steps += 1
                if not reason and monitor.correction:
                    alert = (alert + " " + monitor.correction).strip()
                if monitor.last.urgent or (monitor.last.reason and monitor.steps % 5 == 1):
                    alert = (alert + " " + monitor.last.reason).strip()
                if monitor.retreat and not monitor.correction:
                    alert += " " + monitor.retreat_message
                elif monitor.danger and not monitor.last.urgent:
                    alert += " HP danger persists. Verify recovery or use an immediate rescue action."
                if monitor.activity == "market" and monitor.steps >= 15:
                    alert += " Market review limit reached. Exit and defer unresolved checks."
                    monitor.activity = None
        if interrupt_alert:
            alert = (interrupt_alert + " " + alert).strip()
        if self.survival and self.survival.active and (self.survival.gauges or self.survival.digits):
            # Use the exact action frame, never an unrelated later video sample.
            screen, reading = self.survival.screen
            self._last_anchor_hp = None
            if screen is step.frames[-1].png and reading.pct is not None:
                self.hud["hp_bar_pct"] = round(reading.pct)
        elif self.hud_anchors and self.hud_anchors.has_anchor("hp_bar") and step.frames:
            measured = self.hud_anchors.measure(step.frames[-1].png, kind="hp_bar")
            self._last_anchor_hp = measured
            if measured is not None:
                if measured.get("occluded"):
                    self.hud["hp_bar_occluded"] = 1
                    if self._vitals_state.get("in_safe_zone") is False:
                        self._occluded_combat_steps += 1
                        if self._occluded_combat_steps >= 3:
                            occ_msg = (
                                "HUD HP bar is occluded by a full-screen panel while in a non-safe zone. "
                                "Return to a safe zone before lengthy menu/market work or close the panel to check health."
                            )
                            alert = (alert + " " + occ_msg).strip()
                else:
                    self._occluded_combat_steps = 0
                    if measured.get("hp_ratio") is not None:
                        self.hud["hp_bar_pct"] = int(round(float(measured["hp_ratio"]) * 100))
                    if measured.get("bleeding") and not interrupt_alert:
                        pct = self.hud.get("hp_bar_pct", 0)
                        if float(measured.get("hp_ratio") or 0.0) < 0.45:
                            bleed_msg = (
                                f"CRITICAL LOW HP (~{pct}%)! EMERGENCY RETREAT OVERRIDE: "
                                "immediately stop menus/market/combat and execute your recorded "
                                "emergency_retreat path (in GUIDE.md) to return to a safe zone "
                                "and refill recovery supplies before resuming."
                            )
                        else:
                            bleed_msg = (
                                f"HP bar anchor indicates low HP (~{pct}%). "
                                "Verify health and recovery before waiting."
                            )
                        alert = (alert + " " + bleed_msg).strip()
        if self.last_capture_size_change or step.state.get("skipped") == "stream recovered":
            self._taps.reset()
        elif name == "tap" and not step.state.get("skipped") and self._taps.alternating():
            alert += (" Nearby taps are alternating between two panel states. Check the counter "
                      "and labels. If no progress, stop toggling and change route or report blocked.")
            self._taps.reset()
        self._bar_steps = self._bar_steps + 1 if self.hud.get("input_bar") else 0
        if not self._bar_steps:
            self._bar_back_used = False
        if self._bar_steps == 3 and not self._bar_back_used:
            alert += (" Android input bar covers the bottom. If editing is finished, request "
                      "key Back once to dismiss it. Do not send text. If it persists, work "
                      "above it and report the blocker instead of reopening chat.")
        self.private[-1]["state"].update(hud=self.hud, progress_alert=alert)
        if skipped := step.state.get("skipped"):
            if not reason:
                self._taps.reset()
            self._reset_no_change_taps()
            self.no_change_streak = 0
            self.action_warning = (
                f"`{name}` NOT executed ({skipped}). Locate the intended control "
                "again on the refreshed screenshot before acting. " + alert
            )
            return ToolReply(
                self.action_warning, success=False, observation=bundle, finished=self.finished
            )
        event = f"Executed `{name}` on the cloud-phone browser."
        if actual != arguments:
            event += f" Wait shortened to {actual['ms']} ms for a progress check."
        if alert:
            event += " " + alert
            self.action_warning = alert
        if name == "tap" and self.last_capture_size_change is None:
            x, y = arguments["x"], arguments["y"]
            hits = 0
            for entry in reversed(self.private[-6:]):
                action = entry["action"]
                if not action or action["name"] != "tap" or entry["state"].get("skipped"):
                    continue
                point = action["arguments"]
                if max(abs(x - point["x"]), abs(y - point["y"])) <= NO_CHANGE_TAP_RADIUS_PX:
                    hits += 1
            if hits >= 3:
                warning = (
                    f"Repeated target near ({x}, {y}) {hits} times in the last 6 decisions. "
                    "Check the panel and outcome with inspect. Unless a counter is advancing, "
                    "stop repeating and try a different route or record the blocker."
                )
                self.action_warning = (self.action_warning + " " + warning).strip()
                event += " " + warning
        if name != "tap" or self.last_action_changed:
            self._reset_no_change_taps()
        else:
            x, y = arguments["x"], arguments["y"]
            previous_x, previous_y = self._last_no_change_tap or (x, y)
            distance = max(abs(x - previous_x), abs(y - previous_y))
            if distance > NO_CHANGE_TAP_RADIUS_PX:
                self._no_change_taps = 0
            self._last_no_change_tap = (x, y)
            self._no_change_taps += 1
            if self._no_change_taps >= NO_CHANGE_TAP_WARNING_THRESHOLD:
                event += (
                    f" Warning: {self._no_change_taps} consecutive taps near ({x}, {y}) "
                    "caused no screen change. Call `inspect` or try a different target or action."
                )
        if self.last_capture_size_change is not None:
            old_size, new_size = self.last_capture_size_change
            event += (
                f" Capture size changed from {old_size[0]}x{old_size[1]} "
                f"to {new_size[0]}x{new_size[1]}; use the new screenshot pixel "
                "dimensions for all subsequent coordinates."
            )
        if self.no_change_streak >= 3:
            event += (
                f" Screen unchanged for {self.no_change_streak} consecutive actions. "
                "Do NOT assume touch input is broken or press Android Home/reboot—"
                "in mobile games, forced tutorials and modal dialogs often block "
                "all buttons EXCEPT one highlighted target (bright white/gold "
                "border, glowing ring, arrow, or hand icon). Scan the entire "
                "screenshot (including top/corner HUD slots) for any highlighted "
                "element and try tapping it, `long_press`, or `long_press_drag` / "
                "short directional `swipe` on it."
            )
        if step.ended:
            event += " The configured completion condition is now visible."
        elif self.max_decisions > 0 and self.decisions >= self.max_decisions:
            event += " The decision budget is spent."
        return self._reply(event, bundle)

    def submit(self, answer: str) -> ToolReply:
        """A final response is redirected until an environment action occurs."""
        available = (
            "tap, swipe, key, text, wait, or reload"
            if self.allow_reload
            else "tap, swipe, key, text, or wait"
        )
        return ToolReply(
            f"No browser action was executed. Continue with {available}.",
            success=False,
        )

    # -- results -----------------------------------------------------------

    def result(self) -> dict[str, Any]:
        last = self.private[-1] if self.private else {}
        state = last.get("state") if isinstance(last, dict) else {}
        return {
            "game_id": self.game_id,
            "goal": self.goal,
            "decisions": self.decisions,
            "finished": self.finished,
            "ended_by_completion": bool(state.get("done")),
            "score_text": state.get("score_text"),
            "final_url": redact_url(state.get("url")),
            "title": state.get("title"),
            "capture": {"width": self.width, "height": self.height},
            "input_mode": self.input_mode,
            "capture_mode": self.capture_mode,
            "browser_errors": list(getattr(self.runtime, "errors", ())),
        }

    def start_survival(self) -> None:
        if self.survival:
            self.survival.start(self)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.survival:
            self.survival.close()
        self.runtime.close()
