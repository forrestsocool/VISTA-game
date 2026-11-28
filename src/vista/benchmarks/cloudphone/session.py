"""Cloud-phone decisions, screenshots, and host-side results."""

from __future__ import annotations

from functools import partial
from typing import Any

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

from .environment import (
    DEFAULT_MAX_DECISIONS,
    BrowserStep,
    CloudPhoneRuntime,
    Frame,
    redact_url,
)
from .profiles import action_specs

VIEW = "screen"
SCREEN_PROMPT = "Cloud-phone screen:\n"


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
    ) -> None:
        if type(max_decisions) is not int or not 1 <= max_decisions <= 10_000:
            raise ValueError("max_decisions must be in 1..10000")
        if not game_id.strip():
            raise ValueError("game_id must not be empty")
        if not goal.strip():
            raise ValueError("goal must not be empty")
        self.runtime = runtime
        self.game_id = game_id
        self.goal = goal
        self.max_decisions = max_decisions
        self.input_mode = input_mode
        self.capture_mode = capture_mode
        self.decisions = 0
        self.finished = False
        self.closed = False
        self.private: list[dict[str, Any]] = []

        step = runtime.start()
        if not step.frames:
            raise RuntimeError("The cloud-phone browser returned no initial frame")
        self.width = step.frames[-1].width
        self.height = step.frames[-1].height
        bundle = self._bundle(step.frames, 0)
        self.latest = bundle
        self.current = self._current_of(bundle)
        self._record(None, step)
        self.finished = bool(step.ended)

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
                "tools": [spec.name for spec in action_specs()],
            },
            bundle,
        )
        # A final answer without an action is a redirection, not a game action.
        self.submission = SubmissionSpec(Effect.SUBMISSION)
        handlers = {
            "tap": partial(self._act, "tap"),
            "swipe": partial(self._act, "swipe"),
            "key": partial(self._act, "key"),
            "text": partial(self._act, "text"),
            "wait": partial(self._act, "wait"),
            "reload": partial(self._act, "reload"),
        }
        self.tools = tuple(
            ToolBinding(spec, handlers[spec.name]) for spec in action_specs()
        )

    # -- evidence ----------------------------------------------------------

    def _bundle(self, frames: tuple[Frame, ...], decision: int) -> ObservationBundle:
        if not frames:
            raise RuntimeError("A cloud-phone action returned no frame")
        observations = []
        for index, frame in enumerate(frames):
            moment = f"decision-{decision:04d}-frame-{index}"
            final = index == len(frames) - 1
            observations.append(
                Observation(
                    moment,
                    (Visual(VIEW, moment, frame.png, frame.width, frame.height),),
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
        self.decisions += 1
        bundle = self._bundle(step.frames, self.decisions)
        self.width = step.frames[-1].width
        self.height = step.frames[-1].height
        self.latest = bundle
        self.current = self._current_of(bundle)
        self._record(action, step)
        self.finished = bool(step.ended) or self.decisions >= self.max_decisions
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

    def _act(self, name: str, arguments: Any) -> ToolReply:
        if self.finished:
            return ToolReply("The cloud-phone run has ended.", success=False)
        if not isinstance(arguments, dict):
            return ToolReply("Invalid action arguments.", success=False)
        try:
            step = self.runtime.act(name, arguments)
        except Exception as exc:
            return ToolReply(
                f"The browser action failed: {type(exc).__name__}: {exc}",
                success=False,
            )
        bundle = self._advance({"name": name, "arguments": arguments}, step)
        event = f"Executed `{name}` on the cloud-phone browser."
        if step.ended:
            event += " The configured completion condition is now visible."
        elif self.decisions >= self.max_decisions:
            event += " The decision budget is spent."
        return self._reply(event, bundle)

    def submit(self, answer: str) -> ToolReply:
        """A final response is redirected until an environment action occurs."""
        return ToolReply(
            "No browser action was executed. Continue with tap, swipe, key, text, "
            "wait, or reload.",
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

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.runtime.close()
