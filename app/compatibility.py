"""Сочетаемость средств и ингредиентов. ЭТО ЧЕРНОВИК, не проверенный специалистом.

Три уровня: evidence — описанное взаимодействие веществ; irritation — возможное суммарное
раздражение (не запрет); ok — обычно сочетаются. Переносимость всегда индивидуальна,
а концентрации и pH по составу неизвестны, поэтому категоричных запретов здесь почти нет.

Ориентиры: British Skin Foundation (ретиноиды с кислотами и бензоилпероксидом)
https://www.britishskinfoundation.org.uk/resources/which-pharmaceutical-skincare-you-shouldnt-mix-and-why
Martin B. et al., Br J Dermatol 1998 (третиноин разрушается рядом с бензоилпероксидом, адапален устойчив)
https://pubmed.ncbi.nlm.nih.gov/9990414/
"""
import re
from dataclasses import dataclass, field

from app import analysis, groups, skin
from app.text import canon

LABELS = {"tretinoin": "третиноин", "retinoid": "ретиноид", "aha": "AHA-кислоты", "bha": "BHA-кислота",
          "pha": "PHA-кислоты", "azelaic": "азелаиновая кислота", "bpo": "бензоилпероксид",
          "vitamin_c": "витамин C", "niacinamide": "ниацинамид"}
STRONG = ("tretinoin", "retinoid", "aha", "bha", "pha", "azelaic", "bpo", "vitamin_c")
ACIDS = ("aha", "bha", "pha")

# (классы A, классы B, уровень, пояснение, как сочетать)
RULES = [
    (("tretinoin",), ("bpo",), "evidence",
     "бензоилпероксид окисляет третиноин и снижает его действие (особенно на свету)",
     "Не наносите вместе: бензоилпероксид утром, третиноин вечером, или по схеме врача."),
    (("retinoid", "tretinoin"), ("bpo",), "irritation",
     "вместе чаще сушат и раздражают кожу; часть ретиноидов бензоилпероксид может ослаблять",
     "Разнесите: бензоилпероксид утром, ретиноид вечером."),
    (("retinoid", "tretinoin"), ("aha", "bha"), "irritation",
     "оба ускоряют обновление кожи, поэтому вместе выше риск покраснения и шелушения",
     "Лучше чередовать по вечерам или использовать кислоту утром, а ретиноид вечером."),
    (("retinoid", "tretinoin"), ("pha", "azelaic"), "irritation",
     "это более мягкие кислоты, но вместе с ретиноидом раздражение всё же возможно",
     "Начните с разных вечеров; при хорошей переносимости можно совмещать."),
    (("retinoid", "tretinoin"), ("retinoid", "tretinoin"), "irritation",
     "два ретиноида дублируют друг друга и повышают риск раздражения", "Оставьте один из них."),
    (ACIDS, ACIDS, "irritation",
     "несколько отшелушивающих кислот складываются: возможно чрезмерное отшелушивание",
     "Используйте в разные дни или оставьте одно кислотное средство."),
    (("azelaic",), (*ACIDS, "bpo"), "irritation",
     "вместе кожа может реагировать сильнее", "Вводите по одному; при жжении разнесите на утро и вечер."),
    (("bpo",), ACIDS, "irritation",
     "вместе чаще сушат и раздражают кожу", "Разнесите на утро и вечер или по разным дням."),
    (("vitamin_c",), (*ACIDS, "retinoid", "tretinoin"), "irritation",
     "у формул с витамином C низкий pH, поэтому вместе с другим активом возможны жжение и раздражение",
     "Витамин C удобно использовать утром, кислоты или ретиноид вечером."),
    (("vitamin_c",), ("bpo",), "irritation",
     "бензоилпероксид — окислитель и может ослаблять витамин C", "Разнесите на разное время суток."),
    (("niacinamide",), ("retinoid", "tretinoin"), "ok",
     "ниацинамид обычно хорошо сочетается с ретиноидами и помогает их переносить", ""),
    (("niacinamide",), ("vitamin_c",), "ok",
     "распространённый запрет на это сочетание для готовой косметики обычно считают устаревшим", ""),
    (("niacinamide",), (*ACIDS, "azelaic"), "ok", "обычно сочетается без проблем", ""),
]


@dataclass
class Side:
    label: str
    classes: dict[str, list[str]] = field(default_factory=dict)  # класс -> ингредиенты
    traces: list[str] = field(default_factory=list)
    irritants: list[str] = field(default_factory=list)
    support: list[str] = field(default_factory=list)             # увлажняющие, барьерные, успокаивающие
    category: str | None = None
    is_product: bool = False

    @property
    def rinse_off(self) -> bool:
        return self.category in ("cleanser", "mask")


def _classes(inci: str) -> list[str]:
    key = canon(inci)
    if re.search(r"tretinoin|^retinoic acid$", key):
        return ["tretinoin"]
    found = analysis.codes(inci)
    out = [c for c in ("retinoid", "aha", "bha", "pha", "azelaic", "bpo", "niacinamide") if c in found]
    if re.fullmatch(r"(?:l )?ascorbic acid", key):
        out.append("vitamin_c")
    return out


def from_product(product: dict) -> Side:
    side = Side(product["full"], category=product["category"], is_product=True)
    composition = product["composition"]
    marker = min((p for p, inci, _ in composition if canon(inci) in groups.MARKERS), default=None)
    for (position, inci, display), shown in zip(composition, product["inci"]):
        real = groups.qualifies(inci, display, position, marker, len(composition), product["name"])
        for code in _classes(inci):
            if real:
                side.classes.setdefault(code, []).append(shown)
            else:
                side.traces.append(shown)
        have = skin.traits(inci)
        if have & {"fragrance", "essential_oil", "alcohol_denat"}:
            side.irritants.append(shown)
        if have & {"ceramide", "barrier", "soothing", "squalane", "hydrator"}:
            side.support.append(shown)
    return side


def from_ingredient(label: str, inci_names: list[str]) -> Side:
    side = Side(label)
    for name in inci_names:
        for code in _classes(name):
            if label not in side.classes.setdefault(code, []):
                side.classes[code].append(label)
        have = skin.traits(name)
        if have & {"fragrance", "essential_oil", "alcohol_denat"} and label not in side.irritants:
            side.irritants.append(label)
        if have & {"ceramide", "barrier", "soothing", "squalane", "hydrator"} and label not in side.support:
            side.support.append(label)
    return side


def from_group(code: str, label: str) -> Side:
    parts = {"acid": ["aha", "bha"], "retinoid": ["retinoid"], "aha": ["aha"], "bha": ["bha"], "pha": ["pha"]}
    side = Side(label, {c: [label] for c in parts.get(code, [])})
    if code in ("ceramide", "peptide", "hyaluronic", "centella"):
        side.support = [label]
    return side


def _named(side: Side, code: str) -> str:
    """«ретиноид (Retinal)»; название, повторяющее класс, в скобках не дублируется."""
    names = [n for n in side.classes[code][:2] if n.lower() not in LABELS[code].lower()]
    return LABELS[code] + (f" ({', '.join(names)})" if names else "")


def check(a: Side, b: Side) -> dict:
    """Разбор пары: уровень (evidence | irritation | ok | none), вывод, объяснения, советы."""
    points: list[tuple[str, str]] = []
    advice: list[str] = []
    seen: set[str] = set()
    for first, second, level, why, how in RULES:
        pairs = [(x, y) for x in a.classes for y in b.classes
                 if (x in first and y in second) or (x in second and y in first)]
        pairs = [(x, y) for x, y in pairs if (x, y) not in seen]
        if not pairs:
            continue
        seen.update(pairs)
        x, y = pairs[0]
        names = f"{_named(a, x)} и {_named(b, y)}"
        points.append((level, f"{names}: {why}."))
        if how:
            advice.append(how)
    duplicates = [c for c in a.classes if c in b.classes and c in ("bha", "aha", "pha", "retinoid", "bpo")]
    if duplicates and not any(level != "ok" for level, _ in points):
        points.append(("irritation", "Дублируется " + ", ".join(LABELS[c] for c in duplicates)
                       + ": суммарная нагрузка выше."))
    if duplicates and a.is_product and not b.is_product:
        advice.insert(0, f"В средстве уже есть {', '.join(LABELS[c] for c in duplicates)} — отдельный "
                         f"{b.label} продублирует его.")
    levels = {level for level, _ in points}
    level = next((x for x in ("evidence", "irritation", "ok") if x in levels), "none")
    strong_a, strong_b = [c for c in a.classes if c in STRONG], [c for c in b.classes if c in STRONG]
    softer = level == "irritation" and (a.rinse_off or b.rinse_off)
    if level == "evidence":
        verdict = "Одновременно наносить не стоит."
    elif level == "irritation":
        verdict = ("Можно с осторожностью: одно из средств смывается, поэтому риск ниже." if softer
                   else "Сочетать можно, но лучше разнести по времени: возможно раздражение.")
    elif level == "ok":
        verdict = "Да, это обычно хорошо сочетается."
    else:
        verdict = "Конфликтующих активов по составу не видно: сочетать можно."
    notes = []
    traces = [*a.traces, *b.traces]
    if traces:
        notes.append("В конце состава есть " + ", ".join(dict.fromkeys(traces))
                     + ": скорее всего, количество мало и на вывод почти не влияет.")
    for side in (a, b):
        if side.irritants and side.is_product:
            notes.append(f"В «{side.label}» есть возможные раздражители ({', '.join(side.irritants[:3])}).")
    if strong_a or strong_b:
        notes.append("Концентрации и pH по составу неизвестны, а переносимость индивидуальна.")
    support = list(dict.fromkeys([*a.support, *b.support]))
    if (strong_a or strong_b) and support:
        advice.append("Увлажняющие и успокаивающие компоненты (" + ", ".join(support[:4])
                      + ") помогают коже переносить активы.")
    how = []
    classes = {*a.classes, *b.classes}
    if level in ("irritation", "evidence"):
        if classes & {"retinoid", "tretinoin"}:
            how.append("Вечер 1 — ретиноид, вечер 2 — только увлажнение или другой актив; ретиноид начинают "
                       "с 2–3 вечеров в неделю.")
        how += advice
    else:
        if a.is_product or b.is_product:
            how.append("Можно в одну процедуру: от более лёгкой текстуры к более плотной, дайте слою впитаться.")
        if classes & {"retinoid", "tretinoin"}:
            how.append("Ретиноид наносите вечером, начиная с 2–3 раз в неделю.")
        how += advice
    if classes & {"retinoid", "tretinoin", "aha"}:
        how.append("Утром обязательно SPF 30+.")
    return {"level": level, "verdict": verdict, "points": [text for _, text in points],
            "kinds": [kind for kind, _ in points], "notes": notes, "how": list(dict.fromkeys(how)),
            "a": a.label, "b": b.label}
