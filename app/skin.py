"""Справочник «потребности кожи -> ингредиенты»: что помогает, что осторожно, что нельзя.

По этим правилам КОД (а не модель) отбирает и объясняет товары. ЭТО ЧЕРНОВИК, не проверенный
специалистом: правила можно править здесь, миграции не нужны.

Ориентиры:
- жирная кожа: https://www.aad.org/public/skin-hair-nails/skin-care/oily-skin
- сухая: https://www.aad.org/public/everyday-care/skin-care-basics/dry/dermatologists-tips-relieve-dry-skin
- покраснения и розацеа: https://www.aad.org/public/diseases/rosacea/triggers/tips
- акне: рекомендации AAD 2024, https://www.aad.org/news/updated-guidelines-acne-management
- комедогенность: спорная шкала (в основном опыты на кроликах), https://incidecoder.com/comedogenic-rating
"""
import re
from dataclasses import dataclass, field

from app import groups
from app.text import canon

# ---------------------------------------------------------------- признаки ингредиентов
# сверх групп из app/groups.py; регулярка по canon(INCI) целиком или по части до/после «/»
_PATTERNS = {
    "niacinamide": r"niacinamide|nicotinamide",
    "zinc": r"zinc (?:pca|gluconate|sulfate|lactate)",
    "clay": r"kaolin|bentonite|montmorillonite|illite|solum fullonum|(?:.* )?clay",
    "azelaic": r"azelaic acid|potassium azeloyl diglycinate",
    "bpo": r"benzoyl peroxide",
    "sulfur": r"(?:colloidal )?sulfur",
    "hydrator": r".*hyaluron.*|urea|trehalose|polyglutamic acid|sodium polyglutamate|sodium pca|betaine"
                r"|saccharide isomerate|beta glucan|glycereth 26",
    "urea": r"urea",
    "glycerin": r"glycerin",
    "barrier": r"cholesterol|phytosphingosine",
    "squalane": r"squalane",
    "soothing": r"panthenol|allantoin|bisabolol|beta glucan|dipotassium glycyrrhizate|glycyrrhetinic acid"
                r"|madecassoside|asiaticoside|colloidal oatmeal|centella asiatica.*|avena sativa(?!.* oil).*"
                r"|aloe barbadensis(?!.* oil).*",
    "brightening": r".*arbutin|tranexamic acid|.*kojic.*|hexylresorcinol",
    "uv_mineral": r"zinc oxide|titanium dioxide",
    "occlusive": r"petrolatum|(?:.* )?lanolin(?: .*)?",
    "wax": r"(?:.* )?wax|(?:.* )?cera(?: .*)?|beeswax|paraffin|ozokerite|ceresin",
    "cooling": r"menthol|camphor|menthyl .*",
    # комедогенные по распространённым спискам
    "comedogenic": r"isopropyl (?:myristate|palmitate|isostearate)|isostearyl (?:isostearate|neopentanoate)"
                   r"|myristyl (?:myristate|lactate)|butyl stearate|(?:iso)?decyl oleate|isocetyl stearate"
                   r"|(?:ethylhexyl|octyl) (?:palmitate|stearate)|myreth 3 myristate|laureth 4|oleyl alcohol"
                   r"|ppg 2 myristyl ether propionate|(?:.* )?lanolin(?: .*)?|coconut oil|cocos nucifera.* (?:oil|butter)"
                   r"|theobroma cacao.* butter|triticum vulgare.* germ oil|linum usitatissimum.* oil",
}
_COMPILED = {code: re.compile(rx) for code, rx in _PATTERNS.items()}

LABELS = {
    "oil": "масла и баттеры", "essential_oil": "эфирные масла", "comedogenic": "комедогенные компоненты",
    "occlusive": "вазелин и ланолин", "wax": "воски", "fragrance": "отдушки",
    "alcohol_denat": "денатурированный спирт", "silicone": "силиконы", "sulfate": "сульфатные ПАВ",
    "cooling": "ментол и камфора", "exfoliant": "отшелушивающие кислоты", "aha": "AHA-кислоты",
    "bha": "салициловая кислота (BHA)", "pha": "PHA-кислоты", "retinoid": "ретиноиды", "urea": "мочевина",
    "bpo": "бензоилпероксид", "sulfur": "сера", "niacinamide": "ниацинамид", "zinc": "цинк",
    "clay": "глина", "azelaic": "азелаиновая кислота", "hydrator": "увлажнители", "glycerin": "глицерин",
    "ceramide": "церамиды", "barrier": "липиды барьера", "squalane": "сквалан",
    "soothing": "успокаивающие компоненты", "vitamin_c": "витамин C", "brightening": "осветляющие компоненты",
    "peptide": "пептиды", "antioxidant": "антиоксиданты", "uv_mineral": "минеральные УФ-фильтры",
    "low_spf": "SPF ниже 30", "oil_base": "основа из масел",
}


def traits(inci_name: str) -> frozenset[str]:
    key = canon(inci_name)
    parts = [key, *key.split("/")] if "/" in key else [key]
    found = set(groups.classify(inci_name))
    found |= {code for code, rx in _COMPILED.items() if any(rx.fullmatch(p) for p in parts)}
    if found & {"aha", "bha", "pha"}:
        found.add("exfoliant")
    return frozenset(found)


# ---------------------------------------------------------------- профили кожи
@dataclass(frozen=True)
class Profile:
    label: str                                   # «жирная кожа»
    good: dict[str, str]                         # активы по задаче: признак -> почему
    avoid: dict[str, str] = field(default_factory=dict)     # отсеиваем
    caution: dict[str, str] = field(default_factory=dict)   # можно, но предупреждаем
    support: dict[str, str] = field(default_factory=dict)   # полезное дополнение
    extra: dict[str, dict[str, str]] = field(default_factory=dict)  # отсев для типа средства
    like: str = ""      # слова в названии товара: подходящая текстура
    dislike: str = ""
    advice: str = ""


_SPF = "Без ежедневного SPF 30+ результата не будет."
_ESSENTIAL = "частый раздражитель"
_FRAGRANCE = "частая причина раздражения"
_ALCOHOL = "сушит и раздражает"
_COMEDO = "есть в списках комедогенных; реакция индивидуальна"
_OIL_NOTE = "в формуле есть масло: следите, не добавляет ли блеска и высыпаний"
_OCCLUSIVE = "плотная плёнка, может ощущаться тяжело"
_BARRIER_PAUSE = "пока барьер восстанавливается, лучше убрать"
_RETINOID_CARE = "могут раздражать, вводите постепенно и пользуйтесь SPF; при беременности не используют"
_ACID_CARE = "могут раздражать, вводите постепенно"
_LIGHT = r"\bgel\b|foam|fluid|lotion|oil[ -]?free|mat+(?:e\b|if)|\blight|water"
_HEAVY = r"\brich\b|nourish|butter|\bbalm|ointment|\bsalve"

SKIN = {
    "oily": Profile(
        "жирная кожа",
        good={"niacinamide": "уменьшает жирный блеск и поддерживает барьер",
              "bha": "растворяется в кожном сале и очищает поры",
              "zinc": "помогает контролировать жирность",
              "clay": "впитывает излишки себума",
              "azelaic": "помогает при высыпаниях и неровном тоне",
              "retinoid": "не дают порам забиваться",
              "aha": "отшелушивают и уменьшают жирность"},
        support={"hydrator": "дают лёгкое увлажнение"},
        caution={"oil": _OIL_NOTE, "comedogenic": _COMEDO, "occlusive": _OCCLUSIVE,
                 "essential_oil": _ESSENTIAL, "alcohol_denat": _ALCOHOL, "fragrance": _FRAGRANCE,
                 "wax": "делают формулу плотнее", "retinoid": _RETINOID_CARE},
        extra={"cleanser": {"alcohol_denat": "спиртовое очищение раздражает"},
               "sunscreen": {"fragrance": _FRAGRANCE}},
        like=_LIGHT, dislike=_HEAVY,
        advice="Мягкое пенящееся умывание до двух раз в день, лёгкий увлажняющий гель или флюид, SPF 30+. "
               "На упаковке ищите «oil-free» и «non-comedogenic»."),
    "combination": Profile(
        "комбинированная кожа",
        good={"niacinamide": "выравнивает жирность и поддерживает барьер",
              "hydrator": "увлажняют сухие участки без тяжести",
              "bha": "очищает поры в Т-зоне", "zinc": "помогает контролировать жирность",
              "ceramide": "укрепляют барьер"},
        support={"squalane": "лёгкое смягчение", "glycerin": "увлажняет", "clay": "впитывает себум"},
        caution={"comedogenic": _COMEDO, "oil": "в Т-зоне могут добавлять блеск",
                 "occlusive": _OCCLUSIVE,
                 "essential_oil": _ESSENTIAL, "alcohol_denat": _ALCOHOL, "fragrance": _FRAGRANCE},
        like=_LIGHT, dislike=_HEAVY,
        advice="Лёгкие гели и флюиды; на сухие участки можно крем с церамидами. Очищать мягко, SPF 30+."),
    "dry": Profile(
        "сухая кожа",
        good={"ceramide": "восстанавливают кожный барьер", "hydrator": "притягивают и удерживают воду",
              "squalane": "смягчает и уменьшает потерю влаги", "oil": "смягчают и удерживают влагу",
              "occlusive": "запирает влагу", "soothing": "успокаивают и поддерживают барьер"},
        support={"glycerin": "увлажняет", "barrier": "дополняют церамиды"},
        avoid={"alcohol_denat": _ALCOHOL, "sulfate": "пересушивают", "fragrance": _FRAGRANCE,
               "essential_oil": _ESSENTIAL},
        caution={"retinoid": "могут усиливать сухость", "exfoliant": _ACID_CARE, "clay": "подсушивает"},
        like=r"cream|cr[eè]me|\brich\b|nourish|\bbalm|barrier|hydrat|moist|milk",
        dislike=r"foam|mat+(?:e\b|if)|clay|acne|blemish",
        advice="Мягкое очищение без сульфатов, крем на слегка влажную кожу, средства без отдушек и спирта, SPF 30+."),
    "normal": Profile(
        "нормальная кожа",
        good={"hydrator": "поддерживают увлажнённость", "antioxidant": "защищают от свободных радикалов",
              "ceramide": "поддерживают барьер", "niacinamide": "барьер и ровный тон",
              "peptide": "поддерживают упругость"},
        support={"glycerin": "увлажняет"},
        caution={"essential_oil": _ESSENTIAL, "alcohol_denat": _ALCOHOL},
        advice="Мягкое очищение, увлажнение и SPF 30+ каждый день."),
    "sensitive": Profile(
        "чувствительная кожа",
        good={"soothing": "успокаивают", "ceramide": "укрепляют барьер"},
        support={"hydrator": "увлажняют", "glycerin": "увлажняет", "barrier": "поддерживают барьер",
                 "squalane": "мягко смягчает"},
        avoid={"fragrance": _FRAGRANCE, "essential_oil": _ESSENTIAL, "alcohol_denat": _ALCOHOL,
               "sulfate": "раздражают", "cooling": "раздражают"},
        caution={"exfoliant": _ACID_CARE, "retinoid": _RETINOID_CARE, "bpo": "может раздражать"},
        dislike=r"\bpeel|scrub",
        advice="Меньше средств, всё без отдушек; новое проверяйте на небольшом участке и вводите по одному."),
}

CONCERNS = {
    "acne": Profile(
        "акне и высыпания",
        good={"bpo": "действует на связанные с акне бактерии", "retinoid": "очищают поры и снимают воспаление",
              "bha": "очищает поры", "azelaic": "уменьшает воспаления и следы",
              "sulfur": "подсушивает высыпания", "niacinamide": "уменьшает воспаление и жирность",
              "zinc": "помогает контролировать жирность"},
        caution={"comedogenic": _COMEDO, "oil": _OIL_NOTE, "occlusive": _OCCLUSIVE,
                 "essential_oil": _ESSENTIAL, "fragrance": _FRAGRANCE, "retinoid": _RETINOID_CARE},
        like=_LIGHT, dislike=_HEAVY,
        advice="Активы вводите по одному и постепенно. При выраженных или болезненных воспалениях нужен дерматолог."),
    "pores": Profile(
        "поры и чёрные точки",
        good={"bha": "растворяет себум внутри пор", "retinoid": "не дают порам забиваться",
              "clay": "вытягивает излишки себума", "niacinamide": "делает поры менее заметными",
              "aha": "убирают ороговевшие клетки"},
        caution={"comedogenic": _COMEDO, "oil": _OIL_NOTE, "occlusive": _OCCLUSIVE},
        like=_LIGHT, dislike=_HEAVY,
        advice="Поры нельзя «закрыть», но регулярный уход делает их менее заметными."),
    "pigmentation": Profile(
        "пигментация и постакне",
        good={"vitamin_c": "осветляет пятна", "azelaic": "уменьшает пигмент", "niacinamide": "выравнивает тон",
              "brightening": "уменьшают выработку пигмента", "retinoid": "ускоряют обновление",
              "aha": "отшелушивают окрашенные клетки"},
        caution={"retinoid": _RETINOID_CARE},
        advice=_SPF),
    "aging": Profile(
        "возрастные изменения",
        good={"retinoid": "самые изученные против морщин", "vitamin_c": "антиоксидант для тона и коллагена",
              "peptide": "поддерживают упругость", "antioxidant": "защищают от свободных радикалов",
              "aha": "улучшают текстуру"},
        caution={"retinoid": _RETINOID_CARE},
        advice=_SPF),
    "redness": Profile(
        "покраснения",
        good={"azelaic": "уменьшает покраснение", "niacinamide": "укрепляет барьер",
              "soothing": "успокаивают"},
        avoid={"fragrance": _FRAGRANCE, "essential_oil": _ESSENTIAL, "alcohol_denat": _ALCOHOL,
               "cooling": "провоцируют покраснение", "aha": "провоцируют покраснение", "sulfate": "раздражают"},
        caution={"retinoid": _RETINOID_CARE, "bha": _ACID_CARE, "urea": "может раздражать"},
        advice="Стойкое покраснение (в том числе розацеа) должен оценить дерматолог."),
    "barrier": Profile(
        "повреждённый барьер",
        good={"ceramide": "восстанавливают барьер", "soothing": "успокаивают", "barrier": "липиды барьера",
              "squalane": "уменьшает потерю влаги", "hydrator": "увлажняют"},
        support={"glycerin": "увлажняет"},
        avoid={"exfoliant": _BARRIER_PAUSE, "retinoid": _BARRIER_PAUSE, "alcohol_denat": _ALCOHOL,
               "fragrance": _FRAGRANCE, "essential_oil": _ESSENTIAL, "sulfate": "раздражают"},
        advice="Пока кожа раздражена, оставьте мягкое очищение, восстанавливающий крем и SPF; "
               "кислоты и ретиноиды верните позже и по одному."),
    "dehydration": Profile(
        "обезвоженность",
        good={"hydrator": "восполняют воду", "ceramide": "не дают влаге уходить", "soothing": "поддерживают барьер",
              "squalane": "уменьшает потерю влаги"},
        support={"glycerin": "увлажняет"},
        avoid={"alcohol_denat": _ALCOHOL},
        caution={"sulfate": "пересушивают", "clay": "подсушивает", "exfoliant": _ACID_CARE},
        advice="Увлажняющее наносите на влажную кожу и закрывайте кремом."),
}


@dataclass
class Rules:
    skin: list[str]
    concerns: list[str]
    avoid: dict[str, str]
    caution: dict[str, str]
    good: dict[str, tuple[str, int]]      # признак -> (почему, вес)
    key: frozenset[str]                   # без одного из них сыворотка/тоник/маска не предлагается
    extra: dict[str, dict[str, str]]
    like: list[str]
    dislike: list[str]
    heavy: bool = False                   # жирная кожа, акне, поры: формула на маслах не подходит

    @property
    def labels(self) -> list[str]:
        return [*(SKIN[s].label for s in self.skin), *(CONCERNS[c].label for c in self.concerns)]

    @property
    def advice(self) -> list[str]:
        profiles = [*(SKIN[s] for s in self.skin), *(CONCERNS[c] for c in self.concerns)]
        return list(dict.fromkeys(p.advice for p in profiles if p.advice))


def rules(skin_types=(), concerns=(), allow=(), strict=(), using=()) -> Rules | None:
    """Объединение правил. Запрет любого профиля сильнее совета другого; allow снимает запрет.
    strict: признаки, которые клиент запретил сам; using: активы, которыми он уже пользуется."""
    skin = [s for s in dict.fromkeys(skin_types) if s in SKIN]
    problems = [c for c in dict.fromkeys(concerns) if c in CONCERNS]
    if not skin and not problems and not strict and not using:
        return None
    out = Rules(skin, problems, {}, {}, {}, frozenset(), {}, [], [])
    for profile, weight in [*((CONCERNS[c], 5) for c in problems), *((SKIN[s], 3) for s in skin)]:
        for code, why in profile.avoid.items():
            out.avoid.setdefault(code, why)
        for code, why in profile.caution.items():
            out.caution.setdefault(code, why)
        for table, w in ((profile.good, weight), (profile.support, 1)):
            for code, why in table.items():
                if code not in out.good:
                    out.good[code] = (why, w)
        for category, table in profile.extra.items():
            out.extra.setdefault(category, {}).update(table)
        out.like += [profile.like] if profile.like else []
        out.dislike += [profile.dislike] if profile.dislike else []
    out.key = frozenset(code for p in ([CONCERNS[c] for c in problems] or [SKIN[s] for s in skin])
                        for code in p.good)
    out.heavy = "oily" in skin or bool({"acne", "pores"} & set(problems))
    if "acne" not in problems:
        out.avoid.setdefault("bpo", "лечебный актив от акне, без высыпаний не нужен")
    for code in allow:
        out.avoid.pop(code, None)
        for table in out.extra.values():
            table.pop(code, None)
    for code in strict:
        out.avoid[code] = "вы просили без этого"
    if {"retinoid", "exfoliant", "aha", "bha"} & set(using):
        note = "вы уже пользуетесь активами: не наносите в один вечер с ними"
        out.caution["exfoliant"] = out.caution["retinoid"] = note
    out.good = {c: v for c, v in out.good.items() if c not in out.avoid}
    out.caution = {c: v for c, v in out.caution.items() if c not in out.avoid}
    return out


# ---------------------------------------------------------------- оценка товара
@dataclass
class Fit:
    rejected: dict[str, list[str]]  # признак -> ингредиенты, из-за которых товар не подходит
    plus: list[str]
    minus: list[str]
    score: float
    asked: frozenset[str] = frozenset()  # запреты, снятые по прямой просьбе клиента


# средство, основа которого — масло («Cleansing Oil», «100% Squalane»)
_OIL_NAME = re.compile(r"(?<!anti )(?<!anti-)\boils?\b(?![ -]?(?:free|control|cut|clear|balanc|absor))")
_OIL_BASE = re.compile(r"squalane|caprylic/capric triglyceride|.* (?:oil|butter)")


def needs_active(r: "Rules", asked_category: str | None) -> bool:
    """Сыворотка, тоник, маска без нужного актива бесполезны; крем — если названа проблема."""
    if not r.key:  # заданы только запреты: требовать активы не из чего
        return False
    return asked_category in ("serum", "toner", "mask", None) or bool(r.concerns) and asked_category == "moisturizer"


def _line(code: str, names: list[str], why: str) -> str:
    shown = ", ".join(names[:3]) + (f" и ещё {len(names) - 3}" if len(names) > 3 else "")
    return f"{LABELS[code]} ({shown}): {why}"


def assess(r: Rules, category: str | None, name: str, composition: list[tuple[int, str, str | None]],
           need_active: bool = False, required: set[int] = frozenset()) -> Fit:
    """composition: (позиция, INCI, как написано). required: позиции того, что клиент сам потребовал —
    за них товар не отсеивается, но клиент получает предупреждение."""
    avoid = {**r.avoid, **r.extra.get(category or "", {})}
    markers = [pos for pos, inci, _ in composition if canon(inci) in groups.MARKERS]
    marker = min(markers, default=None)
    rejected: dict[str, list[str]] = {}
    asked: dict[str, list[str]] = {}
    found: dict[str, list[tuple[int, str]]] = {}
    # клиент сам потребовал, скажем, масло ши: «масла» этому запросу не помеха, но предупредим
    wanted = {c for position, inci, _ in composition if position in required for c in traits(inci)}
    heavy_at: list[tuple[int, set[str]]] = []  # (номер в списке, что тяжёлого)
    for index, (position, inci, display) in enumerate(composition):
        own = traits(inci)
        real = groups.qualifies(inci, display, position, marker, len(composition), name)
        for code in own & avoid.keys():
            if code in ("exfoliant", "aha", "bha") and not real:  # консервант в конце — не отшелушивание
                continue
            target = asked if code in wanted else rejected
            target.setdefault(code, []).append(inci)
        if own & {"oil", "occlusive", "comedogenic"}:
            heavy_at.append((index, own & {"oil", "occlusive", "comedogenic"}))
        for code in own:
            if code in r.caution or code in r.good and real:
                found.setdefault(code, []).append((position, inci))
    lowered = name.lower()
    if "bpo" in avoid and not required and "benzoyl peroxide" in lowered:
        rejected.setdefault("bpo", []).append("benzoyl peroxide в названии")
    asked_oil = bool(wanted & {"oil", "squalane"})
    first = canon(composition[0][1]) if composition else ""
    by_name = bool(_OIL_NAME.search(lowered) or _OIL_BASE.fullmatch(first))
    if "oil" in avoid and not asked_oil and by_name:
        rejected.setdefault("oil", []).append("основа средства — масло")
    if r.heavy and not asked_oil:
        oils = [i for i, found_ in heavy_at if found_ & {"oil", "occlusive"}]
        if by_name or any(i <= 1 for i in oils) or sum(i < 5 for i in oils) >= 2:
            rejected.setdefault("oil_base", []).append("основа средства — масла")
        elif r.concerns and any(i < 5 and "comedogenic" in f for i, f in heavy_at):
            rejected.setdefault("comedogenic", []).append("в начале состава")
    plus, minus, score = [], [], 0.0
    for code, (why, weight) in sorted(r.good.items(), key=lambda kv: -kv[1][1]):
        if code in found and not (code == "uv_mineral" and category != "sunscreen"):
            names = list(dict.fromkeys(n for _, n in found[code]))
            score += weight * (1.0 if found[code][0][0] <= 7 else 0.7)
            # несколько компонентов этой пользы и место в составе различают похожие средства
            score += 0.3 * min(len(names) - 1, 4) + weight / (4 + found[code][0][0])
            plus.append(_line(code, names, why))
    for code, why in r.caution.items():
        if code in found:
            if code in ("oil", "occlusive", "comedogenic"):  # чем выше в составе, тем весомее
                score -= 5 if any(i < 7 for i, f in heavy_at if code in f) else 2
            else:
                score -= 2
            minus.append(_line(code, list(dict.fromkeys(n for _, n in found[code])), why))
    minus = [_line(c, v, "вы сами это просили, но учтите: " + avoid[c]) for c, v in asked.items()] + minus
    score += 2 * any(re.search(p, lowered) for p in r.like) - 2 * any(re.search(p, lowered) for p in r.dislike)
    spf = re.search(r"spf\D{0,2}(\d+)", lowered)
    if category == "sunscreen" and spf and int(spf.group(1)) < 30:  # AAD советует SPF 30 и выше
        rejected.setdefault("low_spf", []).append(spf.group(0))
    if need_active and not required and not (found.keys() & r.key):
        rejected.setdefault("no_active", [])
    return Fit(rejected, plus, minus, score, frozenset(asked))


# ---------------------------------------------------------------- вердикт об ингредиенте или группе
GROUP_TRAITS = {"acid": "exfoliant", "hyaluronic": "hydrator", "centella": "soothing",
                "vitamin_e": "antioxidant"}


def verdict(r: Rules, codes: frozenset[str] | set[str]) -> tuple[str, list[str]]:
    """(avoid | caution | good | neutral, почему) для признаков одного ингредиента или группы."""
    bad = [f"{LABELS[c]}: {why}" for c, why in r.avoid.items() if c in codes]
    care = [f"{LABELS[c]}: {why}" for c, why in r.caution.items() if c in codes]
    good = [f"{LABELS[c]}: {why}" for c, (why, _) in r.good.items() if c in codes]
    if bad:
        return "avoid", bad
    if care:
        return "caution", [*care, *good]
    if good:
        return "good", good
    return "neutral", []
