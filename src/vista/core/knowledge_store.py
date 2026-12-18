"""Progressive-disclosure topic knowledge store for game-agnostic memory."""

from __future__ import annotations

import os
from pathlib import Path

from .session import atomic_write_text

MAX_TOPIC_CHARS = 8 * 1024

KNOWLEDGE_TOPICS: dict[str, str] = {
    "roadmap": (
        "Dynamic menu/feature unlock gates (what appears or unlocks with level, stage, "
        "or newly acquired items) and lookahead Main/Side/Hidden quest & milestone "
        "roadmap (entry level/prerequisites, previewed guaranteed rewards/gear boxes, "
        "and optimal sequencing to avoid duplicate crafting or wasted effort)."
    ),
    "resources": (
        "Currencies, resource tiers, binding markers, mixed-stack consumption priority, "
        "shop daily/weekly caps, and market/trade fees or rules."
    ),
    "items": (
        "Catalog of discovered bag items, chests/containers, fragments, and materials: "
        "name, binding, purpose, how to inspect/use/navigate (e.g. long-press or use-link), "
        "and verified outcomes."
    ),
    "progression": (
        "Crafting/forging dependency chains & menu routes, scope-bound upgrade safety limits "
        "(exact item/tier/level only—never blanket bans), unequipped item value-add rules, "
        "and permanent power systems (skills, cores, collections)."
    ),
    "farming": (
        "Zones, dungeons, bosses, observed EXP/loot rate, potion/supply burn, survival "
        "thresholds, entry fees/locks, and retry stop conditions."
    ),
}

# Generic, game-agnostic multilingual keywords for host-side JIT topic routing.
_TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "roadmap": (
        "quest", "main", "side", "hidden", "chapter", "milestone", "unlock", "locked",
        "reward", "roadmap", "achievement", "menu", "tab", "prerequisite", "requirement",
        "主线", "支线", "隐藏", "任务", "章节", "里程碑", "解锁", "未解锁", "开放",
        "奖励", "成就", "菜单", "前置", "等级要求", "运筹",
        "퀘스트", "메인", "서브", "히든", "숨겨진", "챕터", "업적", "해금", "잠금",
        "보상", "메뉴", "조건", "선행", "달성",
        "クエスト", "メイン", "サブ", "隠し", "チャプター", "解放", "報酬", "実績",
    ),
    "items": (
        "bag", "inventory", "chest", "box", "crate", "pouch", "ticket", "fragment",
        "shard", "scroll", "material", "consumable", "tooltip",
        "背包", "箱子", "宝箱", "碎片", "材料", "道具", "物品", "礼盒", "自选箱",
        "인벤토리", "가방", "상자", "조각", "재료", "아이템", "보관함",
        "バッグ", "インベントリ", "箱", "欠片", "素材", "アイテム",
    ),
    "progression": (
        "craft", "forge", "synth", "synthesis", "recipe", "blueprint", "upgrade",
        "enhance", "enchant", "refine", "breakthrough", "gear", "equip", "equipment",
        "weapon", "armor", "accessory", "skill", "talent", "collection", "archive",
        "制作", "合成", "打造", "图纸", "配方", "强化", "突破", "装备", "养成",
        "技能", "图鉴", "收藏", "武器", "防具", "饰品", "升星", "精炼",
        "제작", "도안", "합성", "강화", "돌파", "장비", "성장", "스킬", "도감",
        "컬렉션", "수집", "오버기어드", "무기", "방어구", "장신구",
        "製作", "合成", "強化", "装備", "スキル", "図鑑",
    ),
    "resources": (
        "gold", "coin", "currency", "diamond", "gem", "token", "shop", "store",
        "exchange", "market", "auction", "trade", "tradable", "bound", "listing",
        "price", "tax", "fee", "buy", "sell", "settlement",
        "金币", "货币", "钻石", "代币", "商店", "商城", "交易", "交易所", "拍卖",
        "上架", "税率", "手续费", "绑定", "可交易", "购买", "出售", "结算",
        "골드", "코인", "다이아", "재화", "상점", "교환", "거래소", "거래",
        "귀속", "판매", "구매", "정산", "수수료",
        "ゴールド", "通貨", "ショップ", "取引", "帰属",
    ),
    "farming": (
        "map", "zone", "field", "dungeon", "raid", "boss", "stage",
        "farm", "hunt", "grind", "afk", "combat", "battle", "potion",
        "death", "revive", "teleport", "world",
        "地图", "区域", "野外", "副本", "首领", "关卡",
        "挂机", "刷怪", "打怪", "战斗", "药水", "死亡", "复活", "传送",
        "맵", "지도", "월드맵", "지역", "던전", "보스", "사냥",
        "전투", "물약", "사망", "부활", "텔레포트", "자동",
        "マップ", "ダンジョン", "ボス", "狩り", "戦闘",
    ),
}


def _bounded(text: str, budget: int) -> str:
    if len(text.encode("utf-8")) <= budget:
        return text
    return text.encode("utf-8")[: max(0, budget - 3)].decode("utf-8", errors="ignore") + "..."


class KnowledgeStore:
    """Manages topic-scoped markdown files for progressive-disclosure game memory."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @classmethod
    def for_memory_dir(cls, fallback: Path) -> KnowledgeStore:
        memory_dir = os.environ.get("VISTA_MEMORY_DIR", "").strip()
        base = Path(memory_dir) if memory_dir else fallback
        return cls(base / "knowledge")

    @staticmethod
    def validate_topic(topic: str) -> str:
        key = str(topic or "").strip().casefold()
        if key not in KNOWLEDGE_TOPICS:
            allowed = ", ".join(KNOWLEDGE_TOPICS)
            raise ValueError(f"Unknown knowledge topic {topic!r}. Use one of: {allowed}.")
        return key

    def path_for(self, topic: str) -> Path:
        return self.root / f"{self.validate_topic(topic)}.md"

    def read(self, topic: str) -> str:
        path = self.path_for(topic)
        try:
            return path.read_text(encoding="utf-8", errors="replace").strip()
        except FileNotFoundError:
            return ""

    def write(self, topic: str, content: str, *, mode: str = "replace") -> str:
        key = self.validate_topic(topic)
        if mode not in ("replace", "append"):
            raise ValueError("Knowledge write mode must be 'replace' or 'append'.")
        cleaned = str(content or "").strip()
        if not cleaned:
            raise ValueError("Knowledge content must be non-empty.")
        if mode == "append":
            existing = self.read(key)
            if existing:
                if cleaned in existing:
                    combined = existing
                else:
                    combined = f"{existing}\n\n{cleaned}"
            else:
                combined = cleaned
        else:
            combined = cleaned
        if len(combined) > MAX_TOPIC_CHARS:
            raise ValueError(
                f"Knowledge topic '{key}' exceeds {MAX_TOPIC_CHARS} characters "
                f"({len(combined)}). Prune or replace stale entries."
            )
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        normalized = combined + "\n"
        atomic_write_text(self.path_for(key), normalized, mode=0o600)
        return normalized

    def index_summary(self) -> str:
        lines = [
            "## Progressive Knowledge Index (load on demand via read_guide(topic=...); "
            "update via write_guide(topic=..., mode='append'|'replace', content=...))",
        ]
        for topic, description in KNOWLEDGE_TOPICS.items():
            text = self.read(topic)
            status = f"{len(text)} chars" if text else "empty"
            lines.append(f"- `{topic}` ({status}): {description}")
        return "\n".join(lines)

    @classmethod
    def infer_topics(cls, context: str) -> tuple[str, ...]:
        lowered = str(context or "").strip().casefold()
        if not lowered:
            return ()
        scored: list[tuple[int, int, str]] = []
        for idx, (topic, keywords) in enumerate(_TOPIC_KEYWORDS.items()):
            hits = sum(1 for kw in keywords if kw in lowered)
            if hits > 0:
                scored.append((hits, -idx, topic))
        scored.sort(reverse=True)
        return tuple(topic for _, _, topic in scored)

    def jit_snippet(self, context: str, *, budget: int = 2400) -> str:
        for topic in self.infer_topics(context):
            content = self.read(topic)
            if content:
                header = f"[Knowledge: {topic}.md]\n"
                return header + _bounded(content, max(120, budget - len(header.encode("utf-8"))))
        return ""

    def snapshot_for_auditor(self, *, per_topic_budget: int = 3500) -> dict[str, str]:
        snapshot: dict[str, str] = {}
        for topic in KNOWLEDGE_TOPICS:
            content = self.read(topic)
            if content:
                snapshot[topic] = _bounded(content, per_topic_budget)
        return snapshot
