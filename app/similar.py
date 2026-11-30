"""Аналоги: взвешенное сходство составов.

Сходство считается по трём слоям формулы:
  - активы: что определяет действие (ретиноиды, кислоты, ниацинамид, УФ-фильтры, ПАВ в очищении…);
  - основа ухода: увлажняющие, смягчающие, барьерные и успокаивающие компоненты;
  - сам список INCI с учётом позиций — без воды и вспомогательных веществ (консерванты, загустители,
    регуляторы pH): их совпадение аналогом не делает.
Если у оригинала есть главный актив, а у кандидата его нет даже в другой форме, кандидат не аналог по составу.
Сходство списков INCI НЕ означает одинакового эффекта и той же текстуры: концентраций в списке нет.
Пороги подобраны на размеченных парах реальных формул: tests/data/analog_labels.json, evals/analogs.py.
"""
import re
from dataclasses import dataclass, field

from app import groups, skin
from app.analysis import codes
from app.catalog import ingredient_key
from app.text import canon, clean_text

# вес функции: насколько компонент определяет действие средства
WEIGHT = {"retinoid": 10, "bpo": 10, "aha": 8, "bha": 8, "azelaic": 8, "pha": 7, "sulfur": 7, "vitamin_c": 7,
          "uv_mineral": 7, "uv_filter": 6, "niacinamide": 6, "brightening": 6, "peptide": 5, "ceramide": 5,
          "clay": 5, "zinc": 4, "urea": 4, "soothing": 3, "barrier": 3, "squalane": 3, "hydrator": 2.5,
          "occlusive": 2.5, "antioxidant": 2, "oil": 1.5, "alcohol_denat": 1.5, "sulfate": 1.5,
          "surfactant": 6, "fragrance": 1, "essential_oil": 1, "glycerin": 0.8, "silicone": 0.8, "wax": 0.5,
          "cooling": 1, "oil_cleanse": 6}
# что определяет действие средства
ACTIVE = frozenset({"retinoid", "bpo", "aha", "bha", "azelaic", "pha", "sulfur", "vitamin_c", "uv_mineral",
                    "uv_filter", "niacinamide", "brightening", "peptide", "clay", "zinc", "surfactant",
                    "oil_cleanse"})
# в смываемом очищении действие определяют ПАВ или масла и только сильные активы
CLEANSER_MAIN = frozenset({"bpo", "bha", "aha", "pha", "sulfur", "surfactant", "oil_cleanse"})
# основа ухода: увлажнение, смягчение, барьер, успокоение
CARE = frozenset({"ceramide", "barrier", "squalane", "urea", "hydrator", "glycerin", "occlusive", "oil",
                  "soothing", "antioxidant", "wax", "silicone"})
# УФ-фильтры, ПАВ и кислоты одного вида взаимозаменяемы чаще, чем разные активы
FAMILY = {"uv_mineral": "uv", "uv_filter": "uv", "aha": "exfoliant", "bha": "exfoliant", "pha": "exfoliant"}
KEY = 2.0          # с этого веса компонент считается ключевым
SURFACTANT = re.compile(r".*(?:cocoyl|lauroyl) .*|.*(?:lauryl|laureth|olefin) (?:sulfate|sulfonate).*|.*coco betaine"
                        r"|.*(?:amidopropyl betaine|hydroxysultaine|lauryl betaine)|.*cocoamph.*acetate"
                        r"|(?:decyl|lauryl|coco|caprylyl/capryl) glucoside|.*sulfosuccinate")
# основа формулы: почти не говорит о действии
AUXILIARY = re.compile(
    r"phenoxyethanol|ethylhexylglycerin|.*paraben|sodium benzoate|potassium sorbate|chlorphenesin|benzyl alcohol"
    r"|.*\bedta\b.*|sodium phytate|citric acid|sodium citrate|(?:sodium|potassium) hydroxide|triethanolamine"
    r"|tromethamine|sodium chloride|carbomer|xanthan gum|sclerotium gum|.*cellulose.*|.*(?:acrylate|polyacryl|"
    r"acryloyldimethyl).*|(?:butylene|propylene|dipropylene|pentylene) glycol|propanediol|1,2 hexanediol"
    r"|caprylyl glycol|hydroxyacetophenone|ethyl hexanediol|arginine|tocopherol|.*dimethicone crosspolymer")
# масляная основа очищения (бальзамы, гидрофильные масла)
OILY = re.compile(r".*(?:\boil\b|triglyceride|palmitate|ethylhexanoate|erucate|isostearate|esters|squalane"
                  r"|isononanoate|stearate|cocoate).*")
# актив назван в названии, но в списке ингредиентов его нет (у безрецептурных средств его пишут отдельно)
NAMED = (("benzoyl peroxide", "bpo"), ("salicylic", "bha"), ("glycolic", "aha"), ("lactic acid", "aha"),
         ("mandelic", "aha"), ("azelaic", "azelaic"), ("retinol", "retinoid"), ("retinal", "retinoid"),
         ("adapalene", "retinoid"), ("niacinamide", "niacinamide"), ("vitamin c", "vitamin_c"),
         ("ascorbic", "vitamin_c"), ("arbutin", "brightening"), ("tranexamic", "brightening"), ("sulfur", "sulfur"))
# сильные активы: если у базового оригинала их нет, средство с ними — уже другое по действию
STRONG = frozenset(c for c, w in WEIGHT.items() if w >= 7)
IRRITANTS = {"fragrance": "отдушки", "essential_oil": "эфирные масла", "alcohol_denat": "денатурированный спирт"}
PERCENT = re.compile(r"(\d+(?:[.,]\d+)?)\s?%")
# пороги: см. evals/analogs.py (оценка на размеченных реальных парах)
MINIMUM = 0.30     # ниже — не аналог по составу (у оригинала есть активы)
BASE_MINIMUM = 0.35   # то же для базового ухода без активов (на разметке лучший F1)
HIGH, MEDIUM = 0.60, 0.42
SAME = 0.90        # почти тот же список: та же формула под другим названием
FUNCTION_MINIMUM = 0.35   # аналог по действию: общие функции


def label(code: str) -> str:
    return skin.LABELS.get(code) or {"uv_filter": "УФ-фильтры", "uv_mineral": "минеральные УФ-фильтры",
                                     "surfactant": "очищающие ПАВ", "clay": "глина",
                                     "oil_cleanse": "масляное очищение"}.get(code, code)


@dataclass
class Formula:
    ingredients: dict[str, float] = field(default_factory=dict)  # значимые ингредиенты -> вес
    everything: set[str] = field(default_factory=set)            # все ингредиенты, кроме воды
    key: dict[str, float] = field(default_factory=dict)          # ключевые ингредиенты
    actives: dict[str, float] = field(default_factory=dict)      # ингредиенты-активы
    active_codes: dict[str, float] = field(default_factory=dict)  # функция актива -> вес
    care: dict[str, float] = field(default_factory=dict)         # функция основы -> вес
    functions: dict[str, float] = field(default_factory=dict)    # все функции -> вес
    names: dict[str, str] = field(default_factory=dict)          # ингредиент -> как показать
    percent: dict[str, str] = field(default_factory=dict)        # ингредиент -> «2%», если указано
    all_codes: set[str] = field(default_factory=set)
    main: str | None = None                                      # главный актив (функция)

    @property
    def has_actives(self) -> bool:
        return bool(self.active_codes)


def formula(name: str, category: str | None, composition: list[tuple]) -> Formula:
    """composition: (позиция, INCI, как написано)."""
    out = Formula()
    marker = min((p for p, inci, _ in composition if canon(inci) in groups.MARKERS), default=None)
    for position, inci, display in composition:
        key = ingredient_key(inci)
        plain = canon(inci)
        found = codes(inci)
        if category == "cleanser" and SURFACTANT.fullmatch(plain):
            found.add("surfactant")
        if category != "cleanser":
            found.discard("sulfate")
            found.discard("surfactant")
        if "uv_mineral" in found and category != "sunscreen":
            found.discard("uv_mineral")  # диоксид титана как краситель
        if category == "cleanser" and position <= 3 and ("oil" in found or OILY.fullmatch(plain)):
            found.add("oil_cleanse")          # гидрофильное масло, бальзам
        pct = PERCENT.search(display or "")
        # концентрация на этикетке или вещество в названии — значит, это заявленный актив
        real = bool(pct) or groups.qualifies(inci, display, position, marker, len(composition), name) \
            or (len(plain) > 5 and plain in canon(name))
        if "antioxidant" in found and marker is not None and position > marker:
            real = False
        place = 1 / (1 + (position - 1) / 30)           # чем выше в списке, тем весомее
        share = 1.0 if real else 0.35
        if key != "water":
            out.everything.add(key)
        out.names.setdefault(key, clean_text(display or inci).strip().strip("*†‡ "))
        if pct:
            out.percent[key] = pct[1].replace(",", ".") + "%"
        out.all_codes |= found
        functional = max((WEIGHT.get(c, 0) for c in found), default=0)
        if key == "water" or (AUXILIARY.fullmatch(plain) and not functional):
            continue
        weight = (functional or 0.4) * place * share
        out.ingredients[key] = max(weight, out.ingredients.get(key, 0))
        if functional >= KEY and real:
            out.key[key] = max(weight, out.key.get(key, 0))
        if found & ACTIVE and real:
            out.actives[key] = max(weight, out.actives.get(key, 0))
        for code in found:
            if not WEIGHT.get(code):
                continue
            value = WEIGHT[code] * place * share
            out.functions[code] = max(value, out.functions.get(code, 0))
            target = out.active_codes if code in ACTIVE and real else out.care if code in CARE else None
            if target is not None:
                target[code] = max(value, target.get(code, 0))
    title = canon(name)
    for term, code in NAMED:
        if term in title and code not in out.active_codes:
            key = "named:" + term
            out.names[key] = term.capitalize() + " (указан в названии)"
            out.ingredients[key] = out.actives[key] = out.key[key] = WEIGHT[code]
            out.active_codes[code] = out.functions[code] = WEIGHT[code]
            out.everything.add(key)
            out.all_codes.add(code)
    candidates = [c for c in out.active_codes if category != "cleanser" or c in CLEANSER_MAIN]
    if candidates:
        out.main = max(candidates, key=lambda c: (WEIGHT[c], out.active_codes[c], c))
    return out


def overlap(a: dict[str, float], b: dict[str, float]) -> float:
    """Взвешенный коэффициент Жаккара."""
    top = sum(max(a.get(k, 0), b.get(k, 0)) for k in a.keys() | b.keys())
    return sum(min(a[k], b[k]) for k in a.keys() & b.keys()) / top if top else 0.0


def _family(weights: dict[str, float]) -> dict[str, float]:
    out: dict[str, float] = {}
    for code, w in weights.items():
        out[FAMILY.get(code, code)] = max(w, out.get(FAMILY.get(code, code), 0))
    return out


def has_main(source: Formula, other: Formula) -> bool:
    """Главный актив оригинала есть у кандидата — тем же веществом или веществом того же вида."""
    if not source.main:
        return True
    return FAMILY.get(source.main, source.main) in _family(other.active_codes)


def compare(source: Formula, other: Formula) -> dict:
    actives = 0.6 * overlap(_family(source.active_codes), _family(other.active_codes)) \
        + 0.4 * overlap(source.actives, other.actives)
    care = overlap(source.care, other.care)
    inci = overlap(source.ingredients, other.ingredients)
    if source.main:
        score = 0.5 * actives + 0.2 * care + 0.3 * inci
    else:   # базовый уход: важны основа и список, активы кандидата — только отличие
        score = 0.6 * care + 0.4 * inci
    main = has_main(source, other)
    if not main:
        score *= 0.5
    if not source.main and other.main in STRONG:   # к базовому уходу добавился сильный актив
        score *= 0.5
    every = source.everything | other.everything
    same = bool(every) and len(source.everything & other.everything) / len(every) >= SAME and main

    def top(keys, weights: dict, limit: int) -> list[str]:
        return sorted(keys, key=lambda k: (-weights[k], k))[:limit]

    shared = top(source.key.keys() & other.ingredients.keys(), source.key, 5)
    missing = top(source.actives.keys() - other.ingredients.keys(), source.actives, 4)
    missing += top(source.key.keys() - source.actives.keys() - other.ingredients.keys(), source.key, 4 - len(missing))
    extra = top(other.actives.keys() - source.ingredients.keys(), other.actives, 3)
    both = source.functions.keys() & other.functions.keys()
    functions = [label(c) for c in sorted(both, key=lambda c: (-min(source.functions[c], other.functions[c]), c))
                 if c not in IRRITANTS and WEIGHT[c] >= 0.8][:5]
    lost = [label(c) for c in sorted(_family(source.active_codes).keys() - _family(other.active_codes).keys())
            if c in WEIGHT]
    notes = []
    for code, text in IRRITANTS.items():
        if code in other.all_codes and code not in source.all_codes:
            notes.append(f"в отличие от оригинала есть {text}")
        elif code in source.all_codes and code not in other.all_codes:
            notes.append(f"без компонентов группы «{text}», которые есть в оригинале")
    level = ("та же формула" if same else "высокое" if score >= HIGH else "среднее" if score >= MEDIUM
             else "частичное")
    return {"score": round(score, 4), "based_on": "actives" if source.main else "base", "parts": {"actives": round(actives, 3), "care": round(care, 3),
                                                 "inci": round(inci, 3), "key": round(actives, 3)},
            "level": level, "same_formula": same, "main_active": main,
            "common": len(source.everything & other.everything), "total": len(source.everything),
            "shared": [other.names[k] for k in shared], "functions": functions,
            "missing": [source.names[k] for k in missing], "lost_functions": lost,
            "extra": [other.names[k] for k in extra], "notes": notes}


def close_enough(result: dict) -> bool:
    """Аналог по составу: близкий список, главный актив на месте, совпадает не одна основа."""
    if result["same_formula"]:
        return True
    floor = MINIMUM if result["parts"]["actives"] or result["based_on"] == "actives" else BASE_MINIMUM
    return result["score"] >= floor and result["main_active"] and (
        result["parts"]["actives"] > 0 or result["parts"]["care"] >= 0.3)


def functional(source: Formula, other: Formula, purpose: set[str] | None = None) -> dict:
    """Аналог по действию: те же функции, даже если вещества другие (ниацинамид ↔ азелаиновая кислота нет;
    гликолевая ↔ молочная кислота да). purpose — функции, ради которых средство выбирают."""
    want = _family({c: w for c, w in source.functions.items() if c in ACTIVE | CARE})
    have = _family({c: w for c, w in other.functions.items() if c in ACTIVE | CARE})
    if purpose:
        want = {c: w for c, w in want.items() if c in purpose} or {c: WEIGHT.get(c, 1) for c in purpose}
    score = overlap(want, {c: w for c, w in have.items() if c in want}) if want else 0.0
    covered = [label(c) for c in sorted(want.keys() & have.keys(), key=lambda c: -want[c])][:5]
    missing = [label(c) for c in sorted(want.keys() - have.keys(), key=lambda c: -want[c])][:4]
    return {"score": round(score, 4), "covered": covered, "missing": missing}
