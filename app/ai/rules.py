"""Keyword triage in English and Arabic: the always-available fallback when Claude is not.

Deterministic, instant and explainable. It also supplies the safety floor applied on top of the
model: if a description mentions fire, gas, smoke, flooding or someone trapped in a lift, the
ticket is an emergency whatever the model says.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.ai.embeddings import normalize_text
from app.modules.tickets.domain import Category, Priority

CATEGORY_KEYWORDS: dict[Category, tuple[str, ...]] = {
    Category.AC_HVAC: (
        "ac",
        "a/c",
        "aircon",
        "air con",
        "air conditioner",
        "air conditioning",
        "cooling",
        "hvac",
        "thermostat",
        "chiller",
        "fan coil",
        "fcu",
        "duct",
        "vent",
        "warm air",
        "hot air",
        "مكيف",
        "تكييف",
        "التكييف",
        "المكيف",
        "تبريد",
        "يبرد",
        "ثرموستات",
        "هواء حار",
    ),
    Category.PLUMBING: (
        "leak",
        "leaking",
        "water",
        "pipe",
        "drain",
        "blocked",
        "clogged",
        "toilet",
        "flush",
        "sink",
        "tap",
        "faucet",
        "shower",
        "water heater",
        "geyser",
        "sewage",
        "overflow",
        "تسريب",
        "تسرب",
        "ماء",
        "مياه",
        "انبوب",
        "مجاري",
        "انسداد",
        "مسدود",
        "مرحاض",
        "سخان",
        "حنفيه",
        "صنبور",
        "دش",
        "تصريف",
    ),
    Category.ELECTRICAL: (
        "power",
        "electric",
        "electricity",
        "socket",
        "outlet",
        "switch",
        "light",
        "lights",
        "bulb",
        "breaker",
        "tripping",
        "trips",
        "short circuit",
        "spark",
        "sparks",
        "wiring",
        "fuse",
        "كهرباء",
        "الكهرباء",
        "مقبس",
        "فيش",
        "اضاءه",
        "ضوء",
        "لمبه",
        "قاطع",
        "شراره",
        "اسلاك",
    ),
    Category.LIFT: (
        "lift",
        "lifts",
        "elevator",
        "elevators",
        "مصعد",
        "المصعد",
        "المصاعد",
        "اسانسير",
    ),
    Category.PEST_CONTROL: (
        "cockroach",
        "cockroaches",
        "roaches",
        "ants",
        "rat",
        "rats",
        "mice",
        "mouse",
        "pest",
        "pests",
        "insects",
        "bed bugs",
        "bedbugs",
        "termites",
        "صراصير",
        "صرصور",
        "نمل",
        "فئران",
        "فار",
        "حشرات",
        "بق",
        "قوارض",
    ),
    Category.CLEANING: (
        "dirty",
        "cleaning",
        "garbage",
        "trash",
        "rubbish",
        "bin",
        "chute",
        "smell",
        "odor",
        "odour",
        "stain",
        "mess",
        "dust",
        "نظافه",
        "تنظيف",
        "قمامه",
        "زباله",
        "رائحه",
        "اوساخ",
        "متسخ",
        "غبار",
    ),
    Category.CIVIL: (
        "crack",
        "cracks",
        "door",
        "window",
        "wall",
        "ceiling",
        "tile",
        "tiles",
        "paint",
        "seepage",
        "damp",
        "mold",
        "mould",
        "lock",
        "handle",
        "glass",
        "balcony",
        "plaster",
        "شق",
        "تشقق",
        "باب",
        "نافذه",
        "شباك",
        "جدار",
        "سقف",
        "بلاط",
        "دهان",
        "رطوبه",
        "عفن",
        "قفل",
    ),
}

EMERGENCY_KEYWORDS = (
    "fire",
    "smoke",
    "burning",
    "gas",
    "flood",
    "flooding",
    "sparks",
    "sparking",
    "electric shock",
    "shock",
    "trapped",
    "stuck in the lift",
    "stuck in lift",
    "stuck in the elevator",
    "someone inside",
    "people inside",
    "short circuit",
    "collapse",
    "collapsed",
    "حريق",
    "دخان",
    "غاز",
    "فيضان",
    "صعق",
    "محبوس",
    "محتجز",
    "عالق في المصعد",
    "انهيار",
    "شراره",
    "شرارة",
)
HIGH_KEYWORDS = (
    "not working",
    "no water",
    "no power",
    "not cooling",
    "no cooling",
    "leak",
    "leaking",
    "broken",
    "urgent",
    "asap",
    "outage",
    "stuck",
    "overflow",
    "blocked toilet",
    "out of service",
    "لا يعمل",
    "معطل",
    "عاطل",
    "لا يوجد ماء",
    "لا توجد مياه",
    "انقطاع",
    "لا يبرد",
    "تسريب",
    "عاجل",
    "مكسور",
)
LOW_KEYWORDS = (
    "cosmetic",
    "scratch",
    "minor",
    "small",
    "when convenient",
    "whenever",
    "not urgent",
    "squeaky",
    "touch up",
    "بسيط",
    "غير عاجل",
    "خدش",
    "عندما يناسب",
)

CATEGORY_LABELS: dict[Category, tuple[str, str]] = {
    Category.AC_HVAC: ("AC / HVAC", "التكييف"),
    Category.PLUMBING: ("Plumbing", "السباكة"),
    Category.ELECTRICAL: ("Electrical", "الكهرباء"),
    Category.LIFT: ("Lift", "المصعد"),
    Category.PEST_CONTROL: ("Pest control", "مكافحة الحشرات"),
    Category.CLEANING: ("Cleaning", "النظافة"),
    Category.CIVIL: ("Civil works", "الأعمال المدنية"),
    Category.OTHER: ("General", "عام"),
}
PRIORITY_LABELS_AR = {
    Priority.EMERGENCY: "طارئة",
    Priority.HIGH: "عالية",
    Priority.NORMAL: "عادية",
    Priority.LOW: "منخفضة",
}
_PRIORITY_RANK = {Priority.LOW: 0, Priority.NORMAL: 1, Priority.HIGH: 2, Priority.EMERGENCY: 3}
SUMMER_MONTHS = frozenset({5, 6, 7, 8, 9, 10})  # Dubai: 40 C+ from May to October

_ARABIC = re.compile(r"[؀-ۿ]")


@dataclass(frozen=True, slots=True)
class RulesVerdict:
    category: Category
    priority: Priority
    confidence: float
    summary_en: str
    summary_ar: str
    emergency_floor: bool


def _contains(text: str, keyword: str) -> bool:
    keyword = normalize_text(keyword)
    if _ARABIC.search(keyword):
        return keyword in text
    return re.search(rf"(?<![\w/]){re.escape(keyword)}(?![\w/])", text) is not None


def max_priority(a: Priority, b: Priority) -> Priority:
    return a if _PRIORITY_RANK[a] >= _PRIORITY_RANK[b] else b


def is_arabic(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    return bool(letters) and sum(1 for ch in letters if _ARABIC.match(ch)) / len(letters) > 0.4


def _excerpt(description: str, limit: int = 80) -> str:
    first = re.split(r"(?<=[.!?؟\n])\s", description.strip(), maxsplit=1)[0].strip()
    first = re.sub(r"\s+", " ", first)
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def rules_triage(
    description: str,
    *,
    location_en: str,
    location_ar: str,
    month: int,
    hint: Category | None = None,
) -> RulesVerdict:
    text = normalize_text(description)
    scores = {
        category: sum(1 for keyword in keywords if _contains(text, keyword))
        for category, keywords in CATEGORY_KEYWORDS.items()
    }
    best = max(scores, key=lambda category: scores[category])
    matched = scores[best]
    category = best if matched else (hint or Category.OTHER)
    if hint and scores.get(hint, 0) >= matched:
        category = hint

    emergency = any(_contains(text, keyword) for keyword in EMERGENCY_KEYWORDS)
    if emergency:
        priority = Priority.EMERGENCY
    elif any(_contains(text, keyword) for keyword in HIGH_KEYWORDS):
        priority = Priority.HIGH
    elif any(_contains(text, keyword) for keyword in LOW_KEYWORDS):
        priority = Priority.LOW
    else:
        priority = Priority.NORMAL
    if category == Category.AC_HVAC and month in SUMMER_MONTHS and priority == Priority.NORMAL:
        priority = Priority.HIGH  # a dead AC in a Dubai summer is not a "normal" ticket
    if category == Category.LIFT and priority in (Priority.NORMAL, Priority.LOW):
        priority = Priority.HIGH

    label_en, label_ar = CATEGORY_LABELS[category]
    if is_arabic(description):
        summary_en = f"{label_en} issue reported at {location_en}"
        summary_ar = f"{label_ar}: {_excerpt(description)}"
    else:
        summary_en = f"{label_en}: {_excerpt(description)}"
        summary_ar = f"بلاغ {label_ar} في {location_ar} (أولوية {PRIORITY_LABELS_AR[priority]})"

    confidence = 0.35 if not matched else min(0.5 + 0.1 * matched, 0.8)
    return RulesVerdict(
        category=category,
        priority=priority,
        confidence=round(confidence, 2),
        summary_en=summary_en[:200],
        summary_ar=summary_ar[:200],
        emergency_floor=emergency,
    )
