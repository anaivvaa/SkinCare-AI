"""Разбор формулы по составу: что за компоненты, зачем они, сравнение средств, анализ ухода.

Только то, что следует из списка INCI. Концентрации, текстуру и комедогенность готового
средства по списку установить нельзя, поэтому такие выводы здесь не делаются.
"""
import re
from dataclasses import dataclass

from app import groups, skin
from app.text import canon

UV_FILTER = re.compile(
    r"avobenzone|butyl methoxydibenzoylmethane|octocrylene|ethylhexyl methoxycinnamate|octinoxate|ethylhexyl salicylate"
    r"|octisalate|homosalate|oxybenzone|benzophenone \d|ethylhexyl triazone|bis ethylhexyloxyphenol.*|methylene bis.*"
    r"|diethylamino hydroxybenzoyl.*|terephthalylidene dicamphor.*|drometrizole trisiloxane|phenylbenzimidazole.*")

PURPOSE = {
    "retinoid": "производное витамина A: обновление кожи, высыпания и морщины",
    "aha": "отшелушивает поверхность кожи", "bha": "отшелушивает и работает внутри пор",
    "pha": "мягко отшелушивает", "azelaic": "помогает при высыпаниях, покраснении и пятнах",
    "vitamin_c": "антиоксидант, выравнивает тон", "niacinamide": "поддерживает барьер, тон и баланс себума",
    "peptide": "поддерживает упругость", "bpo": "против связанных с акне бактерий",
    "sulfur": "подсушивает высыпания", "zinc": "помогает контролировать жирность",
    "brightening": "уменьшает выработку пигмента", "antioxidant": "защищает от свободных радикалов",
    "hydrator": "притягивает и удерживает воду", "glycerin": "увлажняет", "urea": "увлажняет и смягчает",
    "ceramide": "липид кожного барьера", "barrier": "липид кожного барьера",
    "squalane": "смягчает и снижает потерю влаги", "oil": "смягчает и удерживает влагу",
    "occlusive": "создаёт плёнку, которая удерживает влагу", "soothing": "успокаивает кожу",
    "uv_filter": "защищает от ультрафиолета", "uv_mineral": "минеральный УФ-фильтр",
    "fragrance": "ароматизирует; частая причина раздражения", "essential_oil": "ароматный экстракт, может раздражать",
    "alcohol_denat": "облегчает текстуру, может сушить", "sulfate": "очищает, может сушить",
    "cooling": "даёт ощущение холода, может раздражать",
    "silicone": "смягчает нанесение, образует тонкую плёнку", "wax": "делает формулу плотнее",
    "comedogenic": "в распространённых списках отмечен как способный забивать поры",
    "clay": "впитывает себум",
}
SECTIONS = (
    ("actives", "Активные компоненты", ("retinoid", "aha", "bha", "pha", "azelaic", "bpo", "sulfur", "vitamin_c",
                                        "niacinamide", "peptide", "zinc", "brightening", "antioxidant")),
    ("uv", "УФ-фильтры", ("uv_filter", "uv_mineral")),
    ("hydrating", "Увлажняющие", ("hydrator", "glycerin", "urea")),
    ("repair", "Восстанавливающие и смягчающие", ("ceramide", "barrier", "squalane", "oil", "occlusive")),
    ("soothing", "Успокаивающие", ("soothing",)),
    ("irritants", "Могут раздражать", ("fragrance", "essential_oil", "alcohol_denat", "sulfate", "cooling")),
    ("formula", "Особенности формулы", ("silicone", "wax", "comedogenic", "clay")),
)
EXFOLIANTS = ("aha", "bha", "pha")


@dataclass
class Component:
    name: str            # как на этикетке
    position: int
    code: str            # за что отнесён к разделу
    trace: bool = False  # вероятно технические количества


def codes(inci: str) -> set[str]:
    found = set(skin.traits(inci))
    if UV_FILTER.fullmatch(canon(inci)):
        found.add("uv_filter")
    return found


def sections(product: dict) -> dict[str, list[Component]]:
    """Раздел -> компоненты. product: результат catalog.details()."""
    composition = product["composition"]
    marker = min((p for p, inci, _ in composition if canon(inci) in groups.MARKERS), default=None)
    out: dict[str, list[Component]] = {key: [] for key, *_ in SECTIONS}
    for (position, inci, display), shown in zip(composition, product["inci"]):
        have = codes(inci)
        real = groups.qualifies(inci, display, position, marker, len(composition), product["name"])
        for key, _, wanted in SECTIONS:
            code = next((c for c in wanted if c in have), None)
            if code and all(c.name != shown for c in out[key]):
                trace = not real
                # токоферол в конце списка обычно защищает саму формулу
                if code == "antioxidant" and marker is not None and position > marker:
                    trace = True
                out[key].append(Component(shown, position, code, trace))
    return out


def actives(found: dict[str, list[Component]]) -> list[Component]:
    return [c for c in found["actives"] if not c.trace]


def summary(product: dict, found: dict[str, list[Component]]) -> list[str]:
    """Выводы о формуле в целом."""
    out = []
    strong = actives(found)
    if strong:
        out.append("Основные активы: " + ", ".join(c.name for c in strong[:6]) + ".")
    else:
        out.append("Выраженных активов по составу не видно: это скорее базовый уход.")
    parts = [label for key, label in (("hydrating", "увлажняющие"), ("repair", "барьерные"),
                                      ("soothing", "успокаивающие")) if found[key]]
    if parts:
        listed = " и ".join(p for p in (", ".join(parts[:-1]), parts[-1]) if p)
        out.append(f"Есть {listed} компоненты.")
    irritants = [c.name for c in found["irritants"]]
    exfoliants = [c.name for c in strong if c.code in (*EXFOLIANTS, "retinoid")]
    if irritants:
        out.append("Возможные раздражители: " + ", ".join(irritants[:5]) + ".")
    else:
        out.append("Отдушек, эфирных масел, денатурированного спирта и сульфатов по названиям не найдено.")
    if exfoliants:
        out.append("Из-за " + ", ".join(exfoliants[:4]) + " вводите средство постепенно.")
    silicones = [c.name for c in found["formula"] if c.code == "silicone"]
    if silicones:
        out.append("Содержит силиконы (" + ", ".join(silicones[:3]) + ").")
    if any(c.trace for c in found["actives"]):
        out.append("Компоненты в конце состава ("
                   + ", ".join(c.name for c in found["actives"] if c.trace)[:200]
                   + ") вероятно добавлены в небольших количествах.")
    out.append("Концентрации по списку ингредиентов определить нельзя.")
    return out


def assess_for(product: dict, rules) -> skin.Fit | None:
    if not rules:
        return None
    return skin.assess(rules, product["category"], product["name"], product["composition"])


def compare(products: list[dict], rules=None, category_labels: dict | None = None) -> dict:
    """Таблица, различия и вывод."""
    found = [sections(p) for p in products]

    def cell(items: list[Component], limit: int = 5) -> str:
        names = [c.name for c in items if not c.trace]
        return ", ".join(names[:limit]) + (f" и ещё {len(names) - limit}" if len(names) > limit else "") or "—"

    labels = category_labels or {}
    rows = [("Тип средства", [labels.get(p["category"], "не определён") for p in products])]
    for key, title, _ in SECTIONS:
        if key == "formula":
            title = "Силиконы, воски и др."
        cells = [cell(f[key]) for f in found]
        if any(c != "—" for c in cells):
            rows.append((title, cells))
    if any(p["price"] is not None for p in products):
        rows.append(("Цена", [f"{p['price']:g} {p['currency'] or ''}".strip() if p["price"] is not None
                              else "нет данных" for p in products]))
    fits = [assess_for(p, rules) for p in products]
    if rules:
        rows.append(("Для вашей кожи", [("не подходит" if f.rejected else "есть оговорки" if f.minus
                                         else "подходит" if f.plus else "нейтрально") for f in fits]))

    differences = []
    sets = [{canon(c.name): c.name for key in ("actives", "uv", "hydrating", "repair", "soothing", "irritants")
             for c in f[key] if not c.trace} for f in found]
    for n, p in enumerate(products):
        others = set().union(*(s.keys() for m, s in enumerate(sets) if m != n))
        only = [name for key, name in sets[n].items() if key not in others]
        if only:
            differences.append(f"Только в «{p['full']}»: " + ", ".join(only[:7]) + ".")
    if not differences:
        differences.append("По ключевым компонентам заметных различий нет.")
    return {"columns": [p["full"] for p in products], "rows": rows, "differences": differences,
            "recommendation": _recommend(products, found, fits, rules), "fits": fits}


def _recommend(products, found, fits, rules) -> list[str]:
    names = [p["full"] for p in products]
    if rules:
        ranked = sorted(range(len(products)), key=lambda n: (bool(fits[n].rejected), -fits[n].score,
                                                            len(fits[n].minus)))
        best, second = ranked[0], ranked[1]
        who = ", ".join(rules.labels)
        def reasons(n: int) -> list[str]:
            avoid = {**rules.avoid, **rules.extra.get(products[n]["category"] or "", {})}
            return [f"{skin.LABELS[c]} ({', '.join(found_[:3])}): {avoid.get(c, 'нежелательно')}"
                    for c, found_ in fits[n].rejected.items() if c in skin.LABELS and found_]

        if fits[best].rejected:
            return [f"Для вашего запроса ({who}) ни одно из этих средств я бы не выбрал.",
                    *(f"{names[n]}: {reasons(n)[0]}." for n in ranked if reasons(n))]
        if (not fits[second].rejected and abs(fits[best].score - fits[second].score) < 1
                and len(fits[best].minus) == len(fits[second].minus)):
            return [f"Для запроса «{who}» явного преимущества по составу нет: выбирайте по переносимости."]
        out = [f"Под запрос «{who}» больше подходит {names[best]}."]
        if fits[best].plus:
            out.append("Почему: " + "; ".join(fits[best].plus[:2]) + ".")
        worse = reasons(second) or fits[second].minus
        if worse:
            out.append(f"У {names[second]} смущает: {worse[0]}.")
        return out
    out = []
    for p, f in zip(products, found):
        goals = []
        if any(c.code in (*EXFOLIANTS, "retinoid") for c in actives(f)):
            goals.append("обновление и отшелушивание")
        if f["hydrating"]:
            goals.append("увлажнение")
        if any(c.code in ("ceramide", "barrier", "squalane") for c in f["repair"]) or f["soothing"]:
            goals.append("поддержка барьера и успокоение")
        if f["uv"]:
            goals.append("защита от солнца")
        out.append(f"{p['full']}: " + (", ".join(goals) if goals else "базовый уход") + ".")
    return [*out, "Назовите тип кожи или задачу, и я скажу, что выбрать именно вам."]
