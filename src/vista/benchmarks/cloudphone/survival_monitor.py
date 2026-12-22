"""Host-owned observations. Only guard mode may affect a game decision."""

from __future__ import annotations

import io
import json
import logging
import os
import sqlite3
import threading
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path

from PIL import Image

from vista.core.contracts import Capability, Effect, ToolReply, ToolSpec
from vista.core.session import atomic_write_text

from .liveness import handoff, publication_lock
from .survival import Decision, Ledger, Risk
from .survival_probe import Probe, emit, fields, traced
from .survival_vision import (
    Gauge,
    MaximumCheck,
    Reading,
    close_icon,
    decision_hp,
    hp_tracks,
    ocr_hp,
    read_hp,
    vote_hp,
)

log = logging.getLogger(__name__)
NONNEG = {"type": "integer", "minimum": 0, "maximum": 10**12}

REPORT = ToolSpec(
    "report_survival",
    "Record visible zone, safety, HP %, power, supply count and auto-heal at transitions. "
    "Omit guesses. Optional bar=[x,y,width,height] tightly bounds the whole HP track "
    "including empty part. Optionally digits=[x,y,width,height,maxHP] for current/max text.",
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["zone", "event", "safe"],
        "properties": {
            "event": NONNEG,
            "zone": {"type": "string", "minLength": 1, "maxLength": 80},
            "difficulty": {"type": "string", "minLength": 1, "maxLength": 40},
            "safe": {"type": "boolean"},
            "status": {"enum": ["normal", "died", "revived"]},
            "encounter": {"enum": ["field", "paid", "boss"]},
            "activity": {"enum": ["combat", "menu", "market", "travel"]},
            "hp": {"type": "number", "minimum": 0, "maximum": 100},
            "power": NONNEG,
            "buffed": {"type": "boolean"},
            "retry_zone": {"type": "string", "minLength": 1, "maxLength": 80},
            "upgrade": {
                "type": "string",
                "minLength": 5,
                "maxLength": 120,
                "description": "Visible major upgrade supporting retry_zone with higher base power.",
            },
            "supply": NONNEG,
            "auto": {"type": "boolean"},
            "bar": {"type": "array", "items": NONNEG, "minItems": 4, "maxItems": 4},
            "direction": {"enum": ["right", "left", "up", "down"]},
            "digits": {"type": "array", "items": NONNEG, "minItems": 5, "maxItems": 5},
        },
    },
    Capability.MEMORY,
    Effect.MEMORY,
)


def same_region(a, b):
    """Both centers fall inside the other box, in the same pixel space."""
    return all(
        abs((2 * a[i] + a[i + 2]) - (2 * b[i] + b[i + 2])) <= min(a[i + 2], b[i + 2])
        for i in (0, 1)
    )


class Monitor:
    def __init__(self, mode: str, directory: Path, run: Path):
        if mode not in ("shadow", "guard"):
            raise ValueError("Unsupported survival mode")
        self.active = mode == "guard"
        self.force_escape = self.active and os.getenv("VISTA_FORCE_RETREAT", "1") != "0"
        self.trend = deque()
        self.retreat_zone = None
        self.heal_until = self.auto_until = -1
        self.retreat = False
        self.recovering_since = None
        self.current_event = lambda: None
        directory.mkdir(parents=True, exist_ok=True)
        self.ledger = Ledger(directory.resolve(), run.name)
        self.config = directory / "gauges.json"
        self.trace = run / "survival.jsonl"
        self.probe = Probe(run)
        self.risk = Risk()
        self.gauges = []
        self.anchors = None
        self.digits = None
        self.verified_layout = False
        self.last = Decision()
        self.seen = 0
        self.activity = None
        self.steps = 0
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.video_streak = 0
        self.last_video = -10
        self.worker = None
        self.escape = None
        self.wait_for_target = False
        self.pending = ""
        self.correction = ""
        self.handled = False
        self.inputs = threading.RLock()
        self.last_ocr = -1
        self.maximum_check = MaximumCheck()
        self.danger = False
        self.previous_hp = None
        self.healthy_reports = 0
        self.model_max = None
        self.screen = None, Reading()
        self.video_digits = None
        if self.config.exists():
            try:
                config = json.loads(self.config.read_text(encoding="utf8"))
                self.gauges = [Gauge(**g) for g in config["gauges"][:8]]
                self.digits = config.get("digits")
                self.gauges = hp_tracks(self.gauges, self.digits)
                self.verified_layout = config.get("verified_layout", False)
            except (OSError, KeyError, TypeError, ValueError):
                log.warning("Ignoring invalid HP calibration; recalibration needed")

    def start(self, session):
        self.probe.record(
            "start",
            active=self.active,
            route=bool(self.escape),
            gauges=[g.box for g in self.gauges],
            digits=self.digits,
        )
        if self.worker or not hasattr(session.runtime, "survival_frame"):
            return
        self.worker = threading.Thread(
            target=self._watch, args=(session,), name="survival", daemon=True
        )
        self.worker.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=3)
        self.probe.close()

    def _watch(self, session):
        token = ""
        while not self.stop.wait(0.5 if self.last.urgent or self.danger else 0.8):
            if session.finished or session.closed:
                return
            try:
                control = session.control_dir
                current = handoff(control) if control else ""
                if token != current:
                    self.reset()
                    token = current
                if current.startswith("paused") or not (
                    self.gauges
                    or self.digits
                    or (self.anchors and self.anchors.has_anchor())
                ):
                    continue
                frame = session.runtime.survival_frame()
                if self.stop.is_set() or (control and handoff(control) != current):
                    continue
                if frame is not None:
                    decision = self.observe(frame.png, origin="video")
                    if self.active and decision.confirmed:
                        if self.wait_for_target and self.escape:
                            # Do not keep invalidating the player's reference
                            # while it is trying to close a blocking panel.
                            if not self.escape.steps[0].matches(
                                Image.open(io.BytesIO(frame.png))
                            ):
                                continue
                        self.intervene(session, current)
                elif time.monotonic() - self.seen > 3:
                    self.reset(stream_lost=True)
            except Exception:
                self.reset(stream_lost=True)
                log.warning("Survival sample failed", exc_info=True)

    @traced
    def intervene(self, session, token):
        control = session.control_dir

        def valid():
            return (
                not session.closed
                and not session.finished
                and not self.stop.is_set()
                and not token.startswith("paused")
                and handoff(control) == token
                and token == session._handoff_token
            )

        if not self.active or not control or self.handled or not self.last.confirmed:
            return
        with self.inputs, publication_lock(control), self.lock:
            now = time.monotonic()
            if not valid() or not self.last.confirmed or now - self.seen > 2:
                return
            self.pending = "survival alert: " + self.last.reason
            emit(
                "intervene",
                event=session.decisions if hasattr(session, "decisions") else None,
                route=bool(self.escape),
                checked=now < self.risk.checked_until,
                reason=self.last.reason,
            )
            if (
                not self.escape
                or now >= self.risk.checked_until
                or not (self.gauges or self.digits)
            ):
                self.handled = True
                return
            # Pin a fresh browser action reference, then verify danger and
            # every approved free control again under the handoff lock.
            step = session.runtime.act("wait", {"ms": 0})
            if step.state.get("skipped") or step.ended or not step.frames:
                return
            if not self.observe(step.frames[-1].png, origin="recheck").urgent:
                return
            # A temporary overlay can hide the first control. No tap has
            # occurred yet, so recheck on a later confirmed video sample.
            image = Image.open(io.BytesIO(step.frames[-1].png))
            if not self.escape.steps[0].matches(image):
                self.wait_for_target = True
                self.pending = (
                    "Escape control hidden. Check HP and close blocking panels first."
                )
                self.write(origin="escape", result="first target hidden")
                return
            self.wait_for_target = False
            self.handled = True
            result = self.escape.execute(session, step, valid)
            self.pending = result + ". Check current location and health"
            self.write(origin="escape", result=result)
            if result == "escape verified":
                self.risk.report({"safe": True}, time.monotonic())
                self.last = Decision()

    def reset(self, *, stream_lost=False):
        with self.lock:
            self.wait_for_target = False
            self._clear_retreat()
            if not stream_lost:
                self.danger = False
            self.previous_hp = None
            self.healthy_reports = 0
            self.model_max = None
            self.screen = None, Reading()
            self.video_digits = None
            self.maximum_check = MaximumCheck()
            self.video_streak = 0
            self.wake.set()
            self.risk.reset()
            self.last = Decision()
            self.seen = 0
            self.activity = None
            self.handled = False

    @traced
    def report(self, args, png):
        with self.lock:
            if self.pending or args["event"] != self.current_event() or not png:
                return ToolReply("Use the current screenshot event.", success=False)
            try:
                image = Image.open(io.BytesIO(png))
                # Model boxes drift across reports. Keep a corroborated layout
                # stable. MaximumCheck handles stat changes independently.
                if self.verified_layout and any(
                    tuple(g.size) == image.size for g in self.gauges
                ):
                    args = dict(args)
                    if "bar" in args and any(
                        tuple(g.size) == image.size and same_region(args["bar"], g.box)
                        for g in self.gauges
                    ):
                        args.pop("bar")
                    if "digits" in args and self.digits:
                        # A genuinely different fraction must be legible before
                        # it can displace a verified OCR region.
                        if (
                            same_region(args["digits"], self.digits)
                            or ocr_hp(image, args["digits"]) is None
                        ):
                            args.pop("digits")
                gauge = None
                if "bar" in args:
                    gauge = Gauge.learn(
                        image,
                        args["bar"],
                        args.get("hp", 0),
                        args.get("direction", "right"),
                    )
                if "digits" in args:
                    x, y, w, h, maximum = args["digits"]
                    if not (
                        0 < w <= 512
                        and 0 < h <= 128
                        and maximum
                        and x + w <= image.width
                        and y + h <= image.height
                    ):
                        raise ValueError("Invalid HP fraction region")
                self.ledger.add(args["event"], args, time.time())
                if gauge or "digits" in args:
                    self.verified_layout = False
                    if gauge:
                        self.gauges = [gauge] + [
                            g for g in self.gauges if list(g.box) != list(gauge.box)
                        ][:7]
                    if "digits" in args:
                        self.digits = args["digits"]
                        self.maximum_check = MaximumCheck()
                    self.gauges = hp_tracks(self.gauges, self.digits)
                    atomic_write_text(
                        self.config,
                        json.dumps(
                            {
                                "gauges": [asdict(g) for g in self.gauges],
                                "digits": self.digits,
                            }
                        ),
                        mode=0o600,
                    )
                now = time.monotonic()
                self.risk.report(args, now)
                emit("report", frame=png, **fields(args))
                if self.retreat_zone != args["zone"]:
                    self._clear_retreat()
                    self.retreat_zone = args["zone"]
                if args["safe"] or args.get("status") in ("died", "revived"):
                    self._clear_retreat()
                elif "auto" in args:
                    self.auto_until = now + 30 if args["auto"] else -1
                self.observe(png, origin="report", reported=args.get("hp"))
                if self.activity != args.get("activity"):
                    self.steps = 0
                self.activity = args.get("activity")
                summary = self.ledger.summary()
                advice = ""
                if self.activity == "combat" and not (
                    args.get("auto")
                    and args.get("supply", 0) > 20
                    and args.get("hp", 0) >= 70
                ):
                    advice = " Verify HP, recovery and stock before combat."
                if not args["safe"] and self.activity in ("market", "menu"):
                    advice += " Disengage or reach safety before opening panels."
                if summary["burn_per_min"]:
                    advice += (
                        f" Recent supply burn/min: {summary['burn_per_min']}, "
                        f"about {summary['supply_minutes']} min left if unchanged."
                    )
                    if summary["supply_minutes"] < 2:
                        self.risk.low_supply = True
                        advice += " Refill now."
                holds = [z for z, item in summary["avoid"].items() if item["hold"]]
                if holds:
                    advice += f" Avoid retries until stronger: {holds[-5:]}."
                return ToolReply("Recorded." + advice + " " + self.last.reason)
            except sqlite3.IntegrityError:
                return ToolReply(
                    "Already recorded this event. Use a new observation.", success=False
                )
            except (ValueError, OSError, sqlite3.Error) as exc:
                return ToolReply(f"Report failed: {exc}", success=False)

    def write(self, **fields):
        self.probe.record("guard", **fields)
        try:
            with self.trace.open("a", encoding="utf8") as f:
                print(
                    json.dumps(dict(ts=time.time(), active=self.active, **fields)),
                    file=f,
                )
        except OSError:
            log.warning("Survival observations unavailable", exc_info=True)

    def _clear_retreat(self):
        self.trend.clear()
        self.heal_until = self.auto_until = -1
        self.retreat = False
        self.recovering_since = None

    def rescue_executed(self, rescue):
        with self.lock:
            if rescue == "revive":
                self._clear_retreat()
            elif rescue == "heal":
                self.heal_until = time.monotonic() + 30

    retreat_message = (
        "HP still falling despite treatment. Escape NOW via a verified free route "
        "(rescue=escape). Close blocking panels first (rescue=close). "
        "No potion settings, repeated healing, spending or blind taps."
    )

    def _track_retreat(self, pct, now):
        # Only local frames contribute. A model's mistaken fraction cannot trigger this.
        if not self.force_escape:
            return
        if pct <= 0 or now < self.risk.safe_until:
            self._clear_retreat()
            return
        while self.trend and now - self.trend[0][0] > 10:
            self.trend.popleft()
        if pct >= 45:
            if not self.trend or now - self.trend[-1][0] > 3:
                self.recovering_since = None
            if self.recovering_since is None:
                self.recovering_since = now
            elif now - self.recovering_since >= 2:
                self._clear_retreat()
        else:
            self.recovering_since = None
            if (
                self.trend
                and now <= max(self.heal_until, self.auto_until)
                and self.trend[0][1] - pct > 5
                and self.trend[-1][1] > pct
            ):
                self.retreat = self.danger = True
                self.wake.set()
        self.trend.append((now, pct))

    def track_health(self, pct, now, *, local=True):
        """Bridge short gaps between OCR samples. This cannot trigger an auto tap."""
        if pct is None:
            return
        if local:
            self._track_retreat(pct, now)
        if self.previous_hp:
            timestamp, previous = self.previous_hp
            if 0 < now - timestamp <= 10 and pct < 45 and pct + 3 <= previous < 60:
                self.danger = True
                self.risk.safe_until = -1
                self.wake.set()
        if pct < 70:
            self.healthy_reports = 0
        self.previous_hp = now, pct

    def _screen_evidence(self, png, reported, escape, maximum=None):
        # Reuse the exact displayed frame. A newer video read must not
        # replace it, and an old decision must not advance the video clock.
        with self.lock:
            frame, local = self.screen
            gauges = self.gauges
            region = self.digits
            video = self.video_digits
        image = None
        if png is not frame:
            local = Reading()
            if png and gauges:
                image = Image.open(io.BytesIO(png))
                local = read_hp(image, gauges)
            elif png and not region and self.anchors:
                measured = self.anchors.measure(png)
                if measured and measured.get("hp_ratio") is not None:
                    local = Reading(round(measured["hp_ratio"] * 100, 2), "anchor")
        # A model-placed anchor can interrupt a wait, but its high reading
        # alone cannot cancel a low report or veto a rescue.
        if local.source == "anchor" and local.pct >= 45:
            local = Reading()
        checked = False
        # A second resource can remain full while HP falls. Check the actual
        # fraction before vetoing a rescue. This never authorizes a host tap.
        if (
            png
            and region
            and reported is not None
            and maximum
            and (
                (reported < 45 and (local.pct is None or local.pct >= 30))
                or (
                    reported >= 45
                    and local.pct is not None
                    and 30 <= local.pct < 45
                    and len(local.bars) == 1
                )
            )
        ):
            image = image or Image.open(io.BytesIO(png))
            half = reported < 45 and any(g.supports_half(image) for g in gauges)
            disputed = local.pct is None or (local.pct < 45) != (reported < 45)
            if not disputed and not half:
                return local, image
            # A level change can invalidate the stored maximum. Test the new
            # denominator on this frame only. Never write it to calibration.
            digits = ocr_hp(image, [*region[:4], maximum], bar=local.pct)
            if digits is not None and digits >= 45 and half:
                return Reading(digits, "digits", local.bars, digits, reported), image
            agreed = vote_hp(local.pct, digits, reported)
            emit("vote", bar=local.pct, digits=digits, model=reported, agreed=agreed)
            if disputed and agreed is not None:
                if agreed < 45:
                    source = "fraction_and_report" if reported < 45 else "digits"
                    return Reading(digits, source, local.bars, digits, reported), image
                if local.pct is not None and local.pct >= 45:
                    return Reading(
                        digits, "digits", local.bars, digits, reported
                    ), image
            # Avoid repeating the OCR subprocess in decision_hp below.
            checked = True
        # The leading edge of overlaid numbers can resemble a half-empty
        # track. Seek a second source before latching on one disputed edge.
        uncertain_edge = (
            reported is not None
            and reported >= 45
            and local.pct is not None
            and local.pct < 45
            and len(local.bars) == 1
            and any(
                abs(i - 2 * local.pct) <= 12
                for g in gauges
                for i in g.hidden
                if i >= 50
            )
        )
        disputed = escape or (reported is not None and 0 < reported < 45)
        if (
            png
            and (gauges or region)
            and (
                uncertain_edge
                or (disputed and (local.pct is None or 45 <= local.pct < 48))
            )
        ):
            recent = (
                video[1]
                if video
                and 0 <= time.monotonic() - video[0] <= 6
                and video[2] == region
                else None
            )
            image = image or Image.open(io.BytesIO(png))
            check = decision_hp(image, gauges, None if checked else region, recent)
            if check.pct is not None:
                local = check
            elif uncertain_edge:
                local = Reading(None, "conflict", local.bars)
        return local, image

    @traced
    def before_action(self, event, hp, name, rescue, png=None, arguments=None):
        reported = round(100 * hp[0] / hp[1], 2) if hp else None
        low = reported is not None and reported < 45
        local, image = self._screen_evidence(
            png, reported, rescue == "escape", hp[1] if hp else None
        )
        # Exact current/max text can resolve a dispute closer to the threshold
        if self.probe.enabled:
            emit("evidence", event=event, frame=png, model=hp, reading=asdict(local))
        # than the estimated pixel endpoint. Keep the margin for bar-only reads.
        conflict = (
            local.pct is not None
            and local.pct >= (45 if local.source == "digits" else 48)
            and (low or (reported is None and rescue == "escape" and local.pct >= 70))
        )
        pct = local.pct if local.pct is not None else reported
        if low and not conflict and (local.pct is None or local.pct >= 45):
            pct = reported
        if local.source == "conflict" and not low:
            pct = None
        with self.lock:
            if hp and not conflict:
                self.model_max = hp[1]
            recent = time.monotonic() - self.last_video < 3
            if pct is not None and pct < 45:
                self.danger = True
                self.risk.safe_until = -1
                self.video_streak = 0
            # A weak corroboration may veto a false alarm, never clear a prior one.
            healthy = (
                pct is not None
                and pct >= 70
                and not low
                and local.source != "recent_ocr_and_fill"
            )
            self.healthy_reports = self.healthy_reports + 1 if healthy else 0
            if (
                self.danger
                and not self.last.urgent
                and (
                    self.healthy_reports >= 2
                    or (recent and self.video_streak >= 2 and (pct is None or healthy))
                )
            ):
                self.danger = False
                self._clear_retreat()
            veto = (
                conflict
                and not self.last.urgent
                and (
                    rescue == "escape"
                    or (rescue == "heal" and local.pct >= 70 and not self.danger)
                )
            )
            closing = False
            if (
                self.danger
                and name == "tap"
                and not rescue
                and png
                and arguments
                and arguments.get("intent") == "ui"
            ):
                closing = close_icon(
                    image or Image.open(io.BytesIO(png)), arguments["x"], arguments["y"]
                )
            blocked = (
                veto
                or (self.retreat and rescue == "heal")
                or (self.danger and name != "wait" and not rescue and not closing)
            )
            self.write(
                origin="decision",
                event=event,
                hp=hp,
                reported=reported,
                local=local.pct,
                local_source=local.source,
                effective=pct,
                conflict=conflict or local.source == "conflict",
                action=name,
                rescue=rescue,
                close_icon=closing,
                danger=self.danger,
                retreat=self.retreat,
                blocked=blocked,
            )
            self.correction = (
                f"HP conflict on the prior frame: local evidence ~{local.pct:.0f}%. "
                "Read player HP, not mana. Use hp=null if unsure. Do not retreat on a guess."
                if conflict
                else ""
            )
            if local.source == "conflict":
                self.correction = (
                    "HP conflict. Verify the player fraction and bar before proceeding."
                )
            if veto:
                return self.correction
            if blocked and self.retreat:
                return self.retreat_message
            if blocked:
                return (
                    "Low HP. Ordinary actions paused. Verify HP and use rescue=heal, "
                    "escape, close or revive only for immediate recovery. No spending permission."
                )
            return ""

    @traced
    def observe(self, png, *, origin="step", reported=None):
        started = time.monotonic()
        with self.lock:
            gauges = self.gauges
            interval = 1.5 if self.last.urgent or self.last.reason else 5
            region = None
            if self.digits and (
                origin in ("report", "recheck")
                or origin == "video"
                and started - self.last_ocr > interval
            ):
                self.last_ocr = started
                region = self.digits
        # Let normal steps publish fresh frames while a background OCR runs.
        candidates = []
        emit("sample", frame=png, origin=origin, region=region, reported=reported)
        try:
            image = Image.open(io.BytesIO(png))
            reading = read_hp(image, gauges, reported=reported)
            if origin == "video" and reading.pct is not None and reading.pct < 70:
                self.wake.set()
                # A fast fall must not wait for a subprocess before the next
                # video sample. Keep OCR for uncertain edges and rechecks.
                if reading.pct < 30 and reading.bars:
                    region = None
            if region:
                digits = ocr_hp(
                    image,
                    region,
                    candidates=candidates,
                    bar=reading.pct if reading.bars else None,
                )
                if digits is not None:
                    reading = read_hp(
                        image, gauges, digits, reported, bars=reading.bars
                    )
            if not gauges and not self.digits and self.anchors:
                measured = self.anchors.measure(png)
                emit("anchor", result=measured)
                if measured and measured.get("hp_ratio") is not None:
                    reading = Reading(round(measured["hp_ratio"] * 100, 2), "anchor")
        except (ValueError, OSError, TypeError):
            reading = Reading()
        with self.lock:
            if origin in ("step", "wait"):
                self.screen = png, reading
            if origin == "video" and self.seen > started:
                emit("discard", reason="newer frame", candidates=candidates)
                return Decision()
            if region and region == self.digits and reading.bars:
                if reading.digits is not None and reading.pct is not None:
                    self.verified_layout = True
                changed = self.maximum_check.verify(
                    region[4], candidates, reading.pct, started
                )
                if changed and (
                    self.model_max == changed
                    or (
                        self.model_max is None
                        and region[4] / 2 <= changed <= region[4] * 2
                    )
                ):
                    self.digits = [*region[:4], changed]
                    self.write(
                        origin="maximum_verified", previous=region[4], maximum=changed
                    )
            self.seen = time.monotonic()
            if origin == "video" and reading.pct is not None:
                if reading.digits is not None:
                    self.video_digits = started, reading.digits, region
                elif reading.pct < 45:
                    self.video_digits = None
            if (
                self.active
                and reading.pct is not None
                and reading.pct < 45
                and reading.bars
            ):
                self.risk.safe_until = -1
            if self.active:
                self.track_health(reading.pct, self.seen, local=reported is None)
            self.last = self.risk.observe(reading, self.seen)
            if self.active and self.last.confirmed:
                self.danger = True
                self.healthy_reports = 0
            if (
                reading.pct is None
                or reading.pct < 70
                or self.last.reason
                or self.risk.low_supply
                or self.seen < self.risk.safe_until
            ):
                self.video_streak = 0
                self.wake.set()
            elif origin == "video":
                if self.seen - self.last_video >= 3:
                    self.video_streak = 0
                    self.wake.set()
                self.last_video = self.seen
                self.video_streak += 1
            if reading.pct is not None and reading.pct >= 70 and not self.last.urgent:
                self.handled = False
                self.wait_for_target = False
            self.write(
                origin=origin,
                ocr_attempt=bool(region),
                processing_ms=round((self.seen - started) * 1000),
                **asdict(reading),
                **asdict(self.last),
            )
            return self.last

    def wait(self, browser, arguments):
        requested = arguments.get("ms", 1000)
        with self.lock:
            tracked = (
                requested > 3000
                and hasattr(browser, "survival_wait")
                and self.video_streak >= 2
                and time.monotonic() - self.last_video < 3
                and not self.risk.low_supply
                and not self.danger
                and not self.stop.is_set()
            )
            if tracked:
                self.wake.clear()
            limit = self.last.wait_ms if time.monotonic() - self.seen <= 3 else 3000
            if time.monotonic() >= self.risk.safe_until:
                limit = min(limit, 10000)
            if self.risk.low_supply:
                limit = min(limit, 3000)
            if self.danger:
                limit = min(limit, 2000)
            if self.retreat:
                limit = min(limit, 250)
            target = min(arguments.get("ms", 1000), limit)
            safe = time.monotonic() + target / 1000 < self.risk.safe_until
        elapsed = 0
        overhead = 0
        started = time.monotonic()
        # A live monitor can cover the original wait without extra model turns
        # or full screenshots. Loss of its heartbeat must end the wait too.
        if tracked:
            deadline = started + requested / 1000
            while not self.stop.is_set():
                with self.lock:
                    remaining = min(deadline, self.last_video + 3) - time.monotonic()
                if remaining <= 0 or self.wake.wait(remaining):
                    break
            elapsed = min(requested, round((time.monotonic() - started) * 1000))
            target = elapsed
        while True:
            ms = max(0, target - elapsed - overhead)
            if not safe:
                ms = min(1000 if self.danger else 2000, ms)
            step = (
                browser.survival_wait(ms)
                if hasattr(browser, "survival_wait")
                else browser.act("wait", {**arguments, "ms": ms})
            )
            elapsed += ms
            if step.ended or step.state.get("skipped") or not step.frames:
                break
            status = self.observe(step.frames[-1].png, origin="wait")
            target = min(target, status.wait_ms)
            overhead = max(0, int(1000 * (time.monotonic() - started)) - elapsed)
            if status.urgent or status.reason or elapsed + overhead >= target:
                break
        self.write(
            origin="wait_result",
            requested=arguments.get("ms", 1000),
            elapsed_ms=elapsed,
            wall_ms=round(1000 * (time.monotonic() - started)),
            interrupted=elapsed < arguments.get("ms", 1000),
        )
        return step, {**arguments, "ms": elapsed}
