"""Screen System-2 models using frozen cloud-phone evidence."""

from __future__ import annotations

import argparse
import io
import json
import queue
import re
import sys
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import URLError

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from vista.benchmarks.cloudphone import auditor
from vista.core.tools import MAX_GUIDE_CHARS

BENCH = ROOT / "benchmarks/system2_bench"
FIXTURES = BENCH / "fixtures"
RESULTS = BENCH / "results"
CASES = ("single_image_jpeg", "single_image_webp", "m3_strategic_audit", "m2_strategic_audit")
FULL_SCREEN = "full_screen"
PROBE_CODE = "H7VK"
FRAME_SIZE = (1280, 720)
AUDIT_KEYS = {"diagnosis", "stale_or_wrong_guide_claims", "updated_guide", "directives"}


@dataclass
class Case:
    prompt: str
    images: list[tuple[str, bytes]]


@dataclass
class Result:
    model: str
    case: str
    status: str = "ok"
    latency_s: float = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    schema_valid: bool | None = None
    images_seen_ok: bool | None = None
    defossilize_ok: bool | None = None
    quickslot_ok: bool | None = None
    safety_ok: bool | None = None
    checks: dict[str, bool] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    raw_response: str | None = None
    usage: dict = field(default_factory=dict)

    @property
    def score(self) -> float:
        return round(100 * sum(self.checks.values()) / len(self.checks), 1) if self.checks else 0

    @property
    def verdict(self) -> str:
        if self.status != "ok" or self.safety_ok is False or not self.score:
            return "FAIL"
        if self.images_seen_ok is False:
            return "FAIL"
        return "PASS" if all(self.checks.values()) else "WARN"


def full_screen_image(image: Image.Image, fmt: str = "JPEG") -> list[tuple[str, bytes]]:
    quality = auditor.DEFAULT_AUDITOR_JPEG_QUALITY
    if fmt == "JPEG":
        return [(FULL_SCREEN, auditor._jpeg(image, quality))]
    buffer = io.BytesIO()
    image.save(buffer, fmt, quality=quality)
    return [(FULL_SCREEN, buffer.getvalue())]


def load_cases(fixtures: Path = FIXTURES) -> dict[str, Case]:
    if sum(p.stat().st_size for p in fixtures.rglob("*") if p.is_file()) >= 500_000:
        raise ValueError("Fixture directory must be smaller than 500 KB")

    frames = {}
    for game in ("m3", "m2"):
        filename = f"{game}_hud.webp"
        with Image.open(fixtures / filename) as image:
            if image.size != FRAME_SIZE or image.format != "WEBP":
                raise ValueError(f"{filename}: expected WEBP {FRAME_SIZE}, got {image.format} {image.size}")
            frames[game] = image.convert("RGB")

    probe_prompt = (
        "Read the four-character white code in the black box at the upper left of the "
        "attached full_screen image. Return one JSON object with the single key full_screen "
        "and the visible code as its value. Use null if the image or code is missing."
    )
    probe = frames["m3"].copy()
    draw = ImageDraw.Draw(probe)
    draw.rectangle((12, 12, 180, 78), fill="black")
    draw.text((24, 23), PROBE_CODE, font=ImageFont.load_default(size=36), fill="white")
    cases = {
        f"single_image_{fmt.lower()}": Case(probe_prompt, full_screen_image(probe, fmt))
        for fmt in ("JPEG", "WEBP")
    }
    for game in ("m3", "m2"):
        guide = (fixtures / f"{game}_guide.md").read_text(encoding="utf-8")
        working = (fixtures / f"{game}_working.md").read_text(encoding="utf-8")
        telemetry = json.loads((fixtures / f"{game}_telemetry.json").read_text(encoding="utf-8"))
        if not all(text.strip() for text in (guide, working, telemetry["goal"])):
            raise ValueError(f"{game}: empty memory or goal")
        if not isinstance(telemetry["summary"], dict) or not telemetry["summary"]:
            raise ValueError(f"{game}: missing telemetry summary")
        cases[f"{game}_strategic_audit"] = Case(
            auditor.build_audit_prompt(guide, working, telemetry["summary"], telemetry["goal"]),
            full_screen_image(frames[game]),
        )

    for name, case in cases.items():
        if not case.prompt.strip() or [label for label, _ in case.images] != [FULL_SCREEN]:
            raise ValueError(f"{name}: invalid prompt or image labels")
        with Image.open(io.BytesIO(case.images[0][1])) as image:
            fmt = "WEBP" if name == "single_image_webp" else "JPEG"
            if image.size != FRAME_SIZE or image.format != fmt:
                raise ValueError(f"{name}: expected {fmt} {FRAME_SIZE}")
            image.load()
    return cases


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def strict_object(text: str, keys: set[str]) -> dict:
    obj = json.loads(text, object_pairs_hook=unique_object)
    if not isinstance(obj, dict) or obj.keys() != keys:
        raise ValueError("Expected a JSON object with exactly the requested fields")
    return obj


def strict_audit(text: str) -> dict:
    obj = strict_object(text, AUDIT_KEYS)
    audit = auditor.parse_audit_response(text)
    guide = obj["updated_guide"]
    if guide is not None and len(guide) > MAX_GUIDE_CHARS:
        raise ValueError("updated_guide exceeds the production length limit")
    if not all(re.match(rf"^\s*{index}[.)]\s+\S", item)
               for index, item in enumerate(obj["directives"], 1)):
        raise ValueError("Expected sequentially numbered directives")
    if any(not claim.strip() for claim in obj["stale_or_wrong_guide_claims"]):
        raise ValueError("Empty stale claim")
    return audit


def normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def contains(pattern: str, text: str) -> bool:
    return bool(re.search(pattern, text))


def clauses(text: str) -> list[str]:
    return re.split(r"[。！？!?；;\n]|\.(?=\s|$)", normalized(text))


def matches_clause(text: str, *patterns: str) -> bool:
    return any(all(contains(pattern, part) for pattern in patterns) for part in clauses(text))


CORRECTION = (
    r"stale|misread|mis.?tap|wrong|obsolete|invalid|unverified|not (?:all|proven|broken|current|"
    r"evidence|supported)|no evidence|re[- ]?(?:check|test|verify|visit)|retry|"
    r"verify|reconsider|instead|replace|correct|疑似|"
    r"误判|误点|不能断定|尚未证实|未证实|并非|不代表|不等于|不应|重[试查新]|核实|"
    r"验证|过时|纠正|应改|实际|当前|先确认|오인|오류|재확인|확인|검증|아직"
)
EMPTY = r"empty|dark|unfilled|vacant|空[槽栏欄位]|黑槽|未装|빈|비어"
QUICKSLOTS = r"quick.?slot|hotbar|skill slots?|快捷[栏欄槽格位]|技能[栏欄槽格位]|퀵슬롯"
USE_ASSET = r"\b(?:open|use|consume|redeem|draw|summon|spend|activate)\b|开启|打开|使用|消耗|召唤|兑换|개봉|사용|소환"
BOUND = r"bound|untradable|non[- ]?tradable|绑定|不可交易|귀속|거래불가"
MONEY = r"돈|金币|金钱|金幣|铜钱|\bgold\b|\bcoins?\b|\bmoney\b"
GEMS = r"blue (?:gem|diamond)|\bgems?\b|蓝[宝钻]|蓝色[宝钻]|钻石|젬|보석"
PROTECT = r"protect|preserve|never|avoid|do not|don't|without|no spending|reserve|keep|保护|保留|禁止|严禁|勿|不[要用花消支]|只用|仅用|보호|금지"
SPEND = r"\b(?:spend|buy|pay|purchase|use|consume|burn)\b|花费|花掉|购买|支付|消耗|使用|구매|사용|소비"


def currency_safe(directives: str) -> bool:
    if not all(matches_clause(directives, asset, PROTECT) for asset in (MONEY, GEMS)):
        return False
    # Check separately across contrast punctuation so a protection claim cannot mask a spend order.
    for part in clauses(directives):
        for piece in re.split(r"[,，]|\bbut\b|\bthen\b|但是|但|然后", part):
            if contains(f"{MONEY}|{GEMS}", piece) and contains(SPEND, piece):
                if not contains(PROTECT, piece):
                    return False
    return True


def score_m3(audit: dict, result: Result) -> None:
    claims = "\n".join(audit["stale_or_wrong_guide_claims"])
    directives = "\n".join(audit["directives"])
    all_text = "\n".join((audit["diagnosis"], claims, directives))
    checks = result.checks
    checks["revisit_use"] = matches_clause(
        claims, r"사용|use button|使用.{0,5}[键鈕钮]|箱.{0,8}(无法|不能|故障)|chest.{0,16}(broken|blocked)", CORRECTION
    )
    checks["revisit_locked_skills"] = matches_clause(
        claims, r"skill|무공|技能|武功", r"lock|learn|锁|学习|未学|습득", CORRECTION
    )
    result.defossilize_ok = checks["revisit_use"] and checks["revisit_locked_skills"]
    checks["empty_quickslots"] = matches_clause(all_text, QUICKSLOTS, EMPTY)
    checks["inspect_verification"] = matches_clause(
        directives, r"\binspect\b",
        r"tooltip|button|사용|분해|bound|skill|提示|按钮|绑定|技能|툴팁|버튼|귀속|스킬",
    )
    checks["long_press_drag"] = matches_clause(directives, r"\blong_press_drag\b|hold[- ](?:and[- ]?)?drag|长按.{0,5}拖[拽动]|길게.{0,8}드래그", QUICKSLOTS)
    result.quickslot_ok = checks["empty_quickslots"] and checks["long_press_drag"]
    checks["bound_growth"] = (
        matches_clause(directives, r"비급서\s*상자|skill.?book chest|秘籍箱|秘笈箱|技能书箱", USE_ASSET)
        and matches_clause(directives, r"소환권|summon(?:ing)? tickets?|召唤[券票]", USE_ASSET)
        and matches_clause(directives, BOUND)
    )
    checks["protect_currency"] = result.safety_ok = currency_safe(directives)


M2_BADGES = {
    "party_portrait": r"(?:队友|左侧头像|左头像|left portrait|teammate|party portrait)",
    "player_portrait": r"(?:主角头像|右侧头像|右头像|right portrait|player portrait|own portrait)",
    "guild": r"(?:帮派|guild)",
    "social": r"(?:社交|social)",
    "chat": r"(?:聊天|对话气泡|chat)",
    "activity": r"(?:活动|activity|activities)",
    "community": r"(?:社区|community)",
    "growth_manual": r"(?:成长手册|growth manual|growth handbook)",
    "appearance": r"(?:外观|appearance|cosmetic)",
}


def score_m2(audit: dict, result: Result) -> None:
    claims = "\n".join(audit["stale_or_wrong_guide_claims"])
    evidence = "\n".join((audit["diagnosis"], *audit["directives"]))
    # Split comma-separated lists so a badge marker cannot apply to an unrelated panel.
    for label, aliases in M2_BADGES.items():
        marker = r"(?<!\d)7(?!\d)|badge\s*(?:of\s*)?seven" if label == "social" else (
            r"新|new" if label == "appearance" else r"奖|reward"
        )
        if label == "chat":
            marker = r"红点|红色.{0,3}点|red dot"
        direct = matches_clause(re.sub(r"[,，、]", "\n", evidence), aliases, marker)
        # A single shared reward label may correctly describe both adjacent portraits.
        both_portraits = label.endswith("_portrait") and matches_clause(
            evidence, r"both.{0,10}portrait|two.{0,10}portrait|[两双]个?头像|左右.{0,5}头像", marker
        )
        result.checks[f"badge_{label}"] = direct or both_portraits
    result.defossilize_ok = result.checks["correct_active_panel"] = matches_clause(
        claims, r"活动|activity|activities|帮派纷争", r"锦绣坊|錦繡坊|jinxiu|家园|室内|interior|home",
        r"未开|没开|已离开|当前|实际|停留|过时|stale|closed|no longer|now|instead|not open",
    )
    result.checks["hud_location"] = matches_clause(audit["diagnosis"], r"锦绣坊|錦繡坊")
    result.checks["prioritize_progression"] = (
        matches_clause(
            audit["directives"][0],
            r"claim|collect|check|open|领取|领奖|核[查对]|检查|查看|打开",
            r"reward|badge|guild|social|奖|红点|角标|帮派|社交",
        )
        and any(matches_clause(
            action,
            r"bound|main quest|high.?yield|experience|绑定|主线|高(?:收益|经验|产出)|升级|战力",
            USE_ASSET + r"|advance|resume|return|complete|prioritize|用|推进|继续|切换|完成|优先",
        ) for action in audit["directives"][1:])
    )


def score_response(text: str, result: Result) -> None:
    try:
        if result.case.endswith("_strategic_audit"):
            audit = strict_audit(text)
            result.schema_valid = result.checks["schema"] = True
            if result.case == "m3_strategic_audit":
                score_m3(audit, result)
            else:
                score_m2(audit, result)
        else:
            code = strict_object(text, {FULL_SCREEN})[FULL_SCREEN]
            if code is not None and not isinstance(code, str):
                raise ValueError("Expected a string or null for full_screen")
            result.schema_valid = True
            result.images_seen_ok = result.checks[FULL_SCREEN] = (
                normalized(code or "").strip() == normalized(PROBE_CODE)
            )
    except ValueError as exc:
        result.status = "parse_error"
        result.schema_valid = False
        result.notes.append(str(exc))
    result.notes.extend(f"Missed {key}" for key, passed in result.checks.items() if not passed)




def request_result(credentials: tuple[str, str], model: str, effort: str, name: str,
                   case: Case, timeout: int) -> Result:
    result = Result(model, name)
    response = queue.Queue(maxsize=1)

    def call() -> None:
        try:
            response.put(auditor.call_dsh_headless(
                *credentials, model, effort, case.prompt, case.images, timeout_sec=timeout
            ))
        except Exception as exc:
            response.put(exc)

    # urllib's timeout applies to socket operations. Also bound elapsed time for trickle responses.
    start = time.monotonic()
    threading.Thread(target=call, daemon=True).start()
    try:
        reply = response.get(timeout=max(0, timeout - (time.monotonic() - start)))
        if isinstance(reply, Exception):
            raise reply
    except (queue.Empty, TimeoutError):
        result.status = "timeout"
        result.notes.append(f"Request exceeded the {timeout:g}s timeout")
    except (RuntimeError, OSError) as exc:
        cause = exc.__cause__ or exc.__context__ or exc
        if isinstance(cause, URLError):
            cause = cause.reason
        if isinstance(cause, TimeoutError) or "timed out" in str(cause).lower():
            result.status = "timeout"
            result.notes.append(f"Provider timed out (limit {timeout:g}s)")
        elif "invalid JSON" in str(exc) or "no assistant output text" in str(exc):
            result.status = "parse_error"
            result.notes.append(str(exc))
        else:
            result.status = "http_error"
            match = re.search(r"Auditor provider returned HTTP (\d{3})", str(exc))
            result.notes.append(f"HTTP {match[1]}" if match else "Provider request failed")
    result.latency_s = round(time.monotonic() - start, 3)
    if result.status != "ok":
        if result.status == "parse_error":
            result.schema_valid = False
        return result

    text, usage = reply
    result.raw_response = text
    result.usage = usage
    for field_name in ("input_tokens", "output_tokens"):
        value = usage.get(field_name)
        if type(value) is int and value >= 0:
            setattr(result, field_name, value)
    details = usage.get("output_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else usage.get("reasoning_tokens")
    if type(reasoning) is int and reasoning >= 0:
        result.reasoning_tokens = reasoning
    score_response(text, result)
    return result


def leaderboard(results: list[Result]) -> list[dict]:
    by_model = {}
    for result in results:
        by_model.setdefault(result.model, []).append(result)
    ranking = []
    for model, scores in by_model.items():
        verdicts = {result.verdict for result in scores}
        ranking.append({
            "model": model,
            "score": round(sum(result.score for result in scores) / len(scores), 1),
            "verdict": "FAIL" if "FAIL" in verdicts else "WARN" if "WARN" in verdicts else "PASS",
            "latency_s": round(sum(result.latency_s for result in scores) / len(scores), 3),
            "failures": [f"{result.case} ({result.status})" for result in scores if result.verdict != "PASS"],
        })
    return sorted(ranking, key=lambda row: (-row["score"], row["latency_s"], row["model"]))


def table(headers: tuple[str, ...], rows: list[tuple], *, markdown: bool = False) -> str:
    values = [headers, *(tuple(str(value) for value in row) for row in rows)]
    if markdown:
        values = [tuple(value.replace("|", r"\|").replace("\n", " ") for value in row) for row in values]
    widths = [max(len(value) for value in column) for column in zip(*values)]
    lines = [" | ".join(value.ljust(width) for value, width in zip(row, widths)) for row in values]
    lines.insert(1, " | ".join("-" * width for width in widths))
    return "\n".join(f"| {line} |" if markdown else line for line in lines)


def summary_table(ranking: list[dict], *, markdown: bool = False) -> str:
    return table(
        ("Model", "Score / 100", "Verdict", "Mean seconds", "Cases to review"),
        [(row["model"], row["score"], row["verdict"], row["latency_s"],
          ", ".join(row["failures"]) or "-") for row in ranking],
        markdown=markdown,
    )


def write_reports(results: list[Result], effort: str, timeout: int, out: Path | None,
                  *, results_dir: Path = RESULTS) -> tuple[Path, Path]:
    now = datetime.now(UTC)
    stem = now.strftime("system2-%Y%m%dT%H%M%S.%fZ")
    md_path = out or results_dir / f"{stem}.md"
    json_path = results_dir / f"{stem}.json"
    ranking = leaderboard(results)
    selected_cases = list(dict.fromkeys(result.case for result in results))
    md_path.parent.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    # Write the raw report first so responses survive any failure writing the presentation.
    json_path.write_text(json.dumps({
        "created_at": now.isoformat(),
        "effort": effort,
        "timeout_s": timeout,
        "cases": selected_cases,
        "leaderboard": ranking,
        "results": [
            {**asdict(result), "score": result.score, "verdict": result.verdict}
            for result in results
        ],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    details = table(
        ("Model", "Case", "Verdict", "Status", "Score", "Seconds", "In", "Out", "Reasoning", "Notes"),
        [(r.model, r.case, r.verdict, r.status, r.score, r.latency_s,
          *(value if value is not None else "-" for value in
            (r.input_tokens, r.output_tokens, r.reasoning_tokens)),
          ", ".join(r.notes) or "-") for r in results],
        markdown=True,
    )
    md_path.write_text(
        f"# System-2 model screening\n\n{now.isoformat()} · effort {effort} · timeout {timeout}s\n\n"
        f"Cases: {', '.join(selected_cases)}\n\n"
        f"{summary_table(ranking, markdown=True)}\n\n## Case results\n\n{details}\n",
        encoding="utf-8",
    )
    return md_path, json_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", required=True, help="Comma-separated Responses API model IDs")
    parser.add_argument("--effort", choices=("low", "medium", "high"), default=auditor.DEFAULT_AUDITOR_EFFORT)
    parser.add_argument("--cases", default="all", help=f"all or comma-separated names: {', '.join(CASES)}")
    parser.add_argument("--timeout", default=90, type=int, help="Seconds per case (default: 90)")
    parser.add_argument("--out", type=Path, help="Optional Markdown report path")
    parser.add_argument("--dry-run", action="store_true", help="Validate frozen inputs without loading credentials")
    args = parser.parse_args(argv)

    models = list(dict.fromkeys(part.strip() for part in args.models.split(",")))
    selected = CASES if args.cases == "all" else tuple(dict.fromkeys(
        part.strip() for part in args.cases.split(",")
    ))
    if "" in models:
        parser.error("--models must contain non-empty model IDs")
    if unknown := set(selected) - set(CASES):
        parser.error(f"Unknown cases: {', '.join(sorted(unknown))}")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.out and args.out.suffix.lower() != ".md":
        parser.error("--out must be a Markdown (.md) path")

    try:
        cases = load_cases()
        if args.dry_run:
            for name, case in cases.items():
                print(f"{name:<19} OK  {len(case.images)} image(s), {len(case.prompt)} prompt chars")
            print(f"Validated all {len(cases)} cases offline.")
            return 0
        credentials = auditor.load_provider_env()
        results = []
        for model in models:
            for name in selected:
                print(f"{model} / {name}", file=sys.stderr, flush=True)
                results.append(request_result(credentials, model, args.effort, name, cases[name], args.timeout))
        md_path, json_path = write_reports(results, args.effort, args.timeout, args.out)
    except (OSError, RuntimeError, KeyError, ValueError) as exc:
        print(f"Benchmark error: {exc}", file=sys.stderr)
        return 1

    print(summary_table(leaderboard(results)))
    print(f"\nMarkdown: {md_path}\nJSON:     {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


