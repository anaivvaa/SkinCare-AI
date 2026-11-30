"""Классификация ингредиентов: что входит в группы, которые клиент может потребовать
(кислоты, ретиноиды, антиоксиданты, пептиды, церамиды и т.д.).

Работает по названию INCI прямо во время поиска: миграции и повторная разметка не нужны,
новые товары классифицируются сразу. ЭТО ЧЕРНОВИК, не проверенный специалистом:
правила можно править здесь.

Два разных вопроса:
- «без кислот» (исключение): считается ЛЮБОЕ вхождение, плюс разметка из tag_data.py;
- «с кислотами» (требование): вхождение должно быть подтверждено. Некоторые вещества бывают
  техническими (молочная кислота регулирует pH, салициловая консервирует, токоферол защищает
  формулу), поэтому в конце состава они требованием не считаются (см. qualifies).
"""
import re
from dataclasses import dataclass

from app.text import canon


@dataclass(frozen=True)
class Component:
    label: str      # как называть клиенту
    about: str      # что входит в группу
    inci: str       # регулярка по canon(INCI)
    words: str      # регулярка по тексту клиента (нижний регистр)
    strict: bool = False  # требование не засчитывается по следовым вхождениям


_AHA = r"(?:(?:l|d|dl) )?(?:glycolic|lactic|mandelic|tartaric|malic) acid"
_BHA = r"salicylic acid|capryloyl salicylic acid|betaine salicylate"
_PHA = r"gluconolactone|lactobionic acid|maltobionic acid"
_AZELAIC = r"azelaic acid"
_VIT_C = r".*ascorb.*"
_VIT_E = r".*(?:tocopher|tocotrienol).*"
_ANTIOXIDANT = (_VIT_C + "|" + _VIT_E + r"|.*(?:ferulic acid|resveratrol|resveratryl|ubiquinone|ubiquinol|idebenone"
                r"|thioctic acid|lipoic acid|glutathione|ergothioneine|astaxanthin|superoxide dismutase|quercetin"
                r"|\brutin\b|epigallocatechin|hydroxytyrosol|ethylbisiminomethylguaiacol).*"
                r"|(?:camellia sinensis|vitis vinifera).*(?:leaf|seed) extract")

_W = r"(?<![a-zа-яё0-9])"   # начало слова


def _acid_word(prefix: str) -> str:
    return _W + r"(?:" + prefix + r")(?![a-zа-яё])(?:[\s-]*(?:кислот[а-яё]*|acids?))?"


# порядок важен: сначала составные названия («гиалуроновая кислота»), общие «кислоты» последними
COMPONENTS: dict[str, Component] = {
    "hyaluronic": Component(
        "гиалуроновая кислота",
        "Гиалуроновая кислота и её формы (гиалуронат натрия и другие). Это увлажнители, "
        "а не отшелушивающие кислоты.",
        r".*hyaluron.*", _W + r"(?:гиалурон[а-яё]*(?:[\s-]+кислот[а-яё]*)?|hyaluron[a-z]*(?:\s+acid)?)"),
    "vitamin_c": Component(
        "витамин C",
        "Аскорбиновая кислота и производные (аскорбилглюкозид, аскорбилфосфаты, этиласкорбиновая "
        "кислота и т.д.).",
        _VIT_C, _W + r"(?:витамин[а-яё]*\s*[cс]|vitamin\s*c)(?![a-zа-яё])(?!\s+[а-яё]+(?:ом|ем|ами|ями)(?![а-яё]))",
        strict=True),
    "vitamin_e": Component(
        "витамин E", "Токоферолы, токотриенолы и их эфиры.",
        _VIT_E, _W + r"(?:витамин[а-яё]*\s*[eе]|vitamin\s*e)(?![a-zа-яё])"),
    "vitamins": Component(
        "витамины",
        "Витамины в уходе: C и E с производными, B3 (ниацинамид), B5 (пантенол), A (ретиноиды).",
        r".*(?:ascorb|tocopher|tocotrienol|niacinamide|panthenol|\bretin(?:ol|al|yl)\b).*",
        _W + r"витамин(?:ы|ов|ами|ах|ам|ный|ная|ную|ной|ные|ными)(?![а-яё])(?!\s*[a-zа-яё]\d?(?![a-zа-яё]))",
        strict=True),
    "aha": Component(
        "AHA-кислоты",
        "Альфа-гидроксикислоты: гликолевая, молочная, миндальная, винная, яблочная. "
        "Отшелушивают поверхность кожи.",
        _AHA, _acid_word(r"aha|аха|альфа[\s-]*гидрокси[\s-]*кислот[а-яё]*|фруктов[а-яё]+(?=[\s-]*кислот)"), True),
    "bha": Component(
        "BHA-кислоты",
        "Бета-гидроксикислоты: салициловая и её производные (каприлоил салициловая, бетаин салицилат). "
        "Жирорастворимы.",
        _BHA, _acid_word(r"bha|бха|бета[\s-]*гидрокси[\s-]*кислот[а-яё]*"), True),
    "pha": Component(
        "PHA-кислоты",
        "Полигидроксикислоты: глюконолактон, лактобионовая, мальтобионовая. Обычно считаются мягче AHA.",
        _PHA, _acid_word(r"pha|пха|поли[\s-]*гидрокси[\s-]*кислот[а-яё]*"), True),
    "peptide": Component(
        "пептиды",
        "Короткие цепочки аминокислот, в составе обычно со словом peptide (Palmitoyl Tripeptide-1, "
        "Acetyl Hexapeptide-8, Copper Tripeptide-1). Гидролизованные белки сюда не входят.",
        r".*peptide.*", _W + r"(?:пептид[а-яё]*|peptide[a-z]*)"),
    "ceramide": Component(
        "церамиды",
        "Липиды кожного барьера: Ceramide NP, AP, EOP и другие. Холестерин и фитосфингозин "
        "церамидами не являются.",
        r".*ceramide.*",
        _W + r"(?:церамид[а-яё]*(?![а-яё])|ceramides?(?![a-z]))(?!\s*(?:np|ap|eop|ng|ns|as|\d)(?![a-z]))"),
    "retinoid": Component(
        "ретиноиды",
        "Производные витамина A: ретинол, ретиналь, эфиры ретинола, гидроксипинаколон ретиноат. "
        "Бакучиол ретиноидом не является.",
        r".*(?:\bretin(?:ol|al|aldehyde|yl)\b|retinoate|retinoic acid|retinoyl|tretinoin|adapalene).*",
        _W + r"(?:ретиноид[а-яё]*|retinoid[a-z]*)"),
    "antioxidant": Component(
        "антиоксиданты",
        "Витамины C и E с производными, феруловая кислота, ресвератрол, коэнзим Q10, альфа-липоевая "
        "кислота, глутатион, эрготионеин, астаксантин, экстракты листьев зелёного чая и косточек "
        "винограда и другие.",
        _ANTIOXIDANT, _W + r"(?:антиоксидант[а-яё]*|antioxidant[a-z]*)", strict=True),
    "centella": Component(
        "центелла",
        "Экстракты центеллы азиатской и её вещества: азиатикозид, мадекассосид, азиатиковая "
        "и мадекассовая кислоты.",
        r".*(?:centella asiatica|asiaticoside|madecassoside|asiatic acid|madecassic acid).*",
        _W + r"(?:центелл[а-яё]*|centella|цик[аиуой]{1,2}(?![а-яё])|cica(?![a-z]))"),
    "acid": Component(
        "кислоты-эксфолианты",
        "Отшелушивающие и активные кислоты: AHA (гликолевая, молочная, миндальная, винная, яблочная), "
        "BHA (салициловая и производные), PHA (глюконолактон, лактобионовая) и азелаиновая. "
        "Гиалуроновая, лимонная, аскорбиновая и жирные кислоты сюда не входят.",
        "|".join((_AHA, _BHA, _PHA, _AZELAIC)),
        _W + r"(?:кислот(?:ами|ах|ам|ой|ою|ы|а|у|е)?(?![а-яё])|кислотн(?!ост)[а-яё]+|acids?(?![a-z])"
             r"|эксфолиант[а-яё]*)", True),
}
_INCI = {code: re.compile(c.inci) for code, c in COMPONENTS.items()}


# группы, которые бывают только в исключениях (наполняются разметкой из tag_data.py)
BASE_GROUPS = {"oil": "масла", "essential_oil": "эфирные масла", "fragrance": "отдушки",
               "alcohol_denat": "денатурированный спирт", "silicone": "силиконы", "sulfate": "сульфаты"}


# базовые группы по названию INCI (дополняют разметку: работают и для неразмеченных ингредиентов)
_ESSENTIAL = (r"(?!.*(?:seed|kernel) oil)(?:(?:lavandula|melaleuca|mentha|eucalyptus|rosmarinus|pelargonium|anthemis"
              r"|chamomilla|artemisia|pinus|abies|picea|cedrus|cupressus|juniperus|cymbopogon|thymus|ocimum|origanum"
              r"|boswellia|santalum|cinnamomum|cananga|jasminum|litsea|vetiveria|myrtus|zingiber|eugenia|illicium"
              r"|pogostemon|gaultheria|aniba|citrus|salvia officinalis|salvia sclarea|rosa damascena|rosa centifolia)"
              r"\b.*\boil\b.*|.*\bpeel oil\b.*|.*essential oil.*"
              r"|(?:lavender|tea tree|peppermint|bergamot|eucalyptus|rosemary|lemon|orange|geranium) oil)")
_BASE = {
    "essential_oil": _ESSENTIAL,
    "oil": r".*\b(?:oil|butter)\b.*|paraffinum liquidum|huile minerale",
    "fragrance": r".*\b(?:parfum|parfume|fragrance|perfume)\b.*|aroma|flavor|(?:d )?limonene|linalool|linalyl acetate"
                 r"|citronellol|geraniol|citral|eugenol|isoeugenol|coumarin|benzyl salicylate|benzyl benzoate|farnesol"
                 r"|(?:hexyl |amyl )?cinnamal|cinnamyl alcohol|alpha isomethyl ionone|butylphenyl methylpropional"
                 r"|hydroxycitronellal",
    "alcohol_denat": r"alcohol|alcohol denat|denatured alcohol|sd alcohol(?: .*)?|ethanol|ethyl alcohol|isopropyl alcohol",
    "silicone": r".*(?:methicone|siloxane|siloxy|dimethiconol|silsesquioxane|polysilicone).*",
    "sulfate": r".*(?:lauryl|laureth|coco|myreth|trideceth) sulfate.*",
}
_BASE_RX = {code: re.compile(rx) for code, rx in _BASE.items()}
# «PEG-40 Hydrogenated Castor Oil», «Olive Oil PEG-7 Esters», экстракты — не масла
_NOT_OIL = re.compile(r"\bpeg\b|polymer|\besters?\b|glycerides|extract|unsaponifiables|polyglyceryl|sorbitan")


def label(code: str) -> str:
    return COMPONENTS[code].label if code in COMPONENTS else BASE_GROUPS.get(code, code)


def components_in(text: str, skip: tuple[str, ...] = ()) -> tuple[list[tuple[str, int]], str]:
    """Группы, названные в тексте: [(код, позиция)], и текст без этих слов."""
    found = []
    for code, component in COMPONENTS.items():
        if code in skip:
            continue

        def blank(match, code=code):
            found.append((code, match.start()))
            return " " * len(match.group())
        text = re.sub(component.words, blank, text)
    return found, text


def pure_component(term: str) -> str | None:
    """«кислоты», «пептидами» -> код группы; название отдельного ингредиента -> None."""
    term = " ".join(term.lower().split())
    return next((code for code, c in COMPONENTS.items() if re.fullmatch(c.words, term)), None)


def classify(inci_name: str) -> list[str]:
    """Коды групп, в которые входит ингредиент."""
    key = canon(inci_name)
    # «Tocopherol/Glycine Soja Oil»: проверяем и всё название, и части
    parts = [key, *key.split("/")] if "/" in key else [key]
    base = [code for code, rx in _BASE_RX.items() if any(rx.fullmatch(p) for p in parts)]
    if "essential_oil" in base or _NOT_OIL.search(key):
        base = [c for c in base if c != "oil"]
    if "copolymer" in key or "polymer" in parts[0].split():
        parts = []
    return [code for code, rx in _INCI.items() if any(rx.fullmatch(p) for p in parts)] + base


# ---------------------------------------------------------------- следовые количества
# вещества, обычно содержащиеся не больше ~1%: всё после них в списке, как правило, тоже ≤1%
MARKERS = frozenset(canon(n) for n in (
    "Phenoxyethanol", "Ethylhexylglycerin", "Xanthan Gum", "Carbomer", "Disodium EDTA",
    "Tetrasodium EDTA", "Potassium Sorbate", "Sodium Benzoate", "Chlorphenesin", "Methylparaben",
    "Hydroxyethylcellulose", "Sclerotium Gum", "Caprylyl Glycol"))

# вещество -> как оно может упоминаться в названии товара, если оно там актив
_DUAL_USE = {
    "salicylic acid": r"salicyl|beta hydroxy|\bbha\b",
    "lactic acid": r"lactic|alpha hydroxy|\baha\b",
    "glycolic acid": r"glycolic|alpha hydroxy|\baha\b",
    "tartaric acid": r"tartaric|alpha hydroxy|\baha\b",
    "malic acid": r"malic|alpha hydroxy|\baha\b",
    "gluconolactone": r"glucono|\bpha\b",
    "tocopherol": r"vitamin e|tocopher|antioxidant",
    "tocopheryl acetate": r"vitamin e|tocopher|antioxidant",
    "ascorbyl palmitate": r"vitamin c|ascorb|antioxidant",
    "sodium ascorbate": r"vitamin c|ascorb|antioxidant",
}
_PH_ADJUSTERS = {"lactic acid", "tartaric acid", "malic acid"}


def qualifies(inci_name: str, display_name: str | None, position: int, marker: int | None,
              total: int, product_name: str) -> bool:
    """Похоже ли, что вещество здесь работает как актив, а не добавлено в технических дозах.
    Эвристика: концентрации в составе обычно не указаны."""
    key = canon(inci_name)
    hint = _DUAL_USE.get(key)
    if hint is None:
        return True
    name = (product_name or "").lower().replace("-", " ")
    if re.search(hint, name) or ("acid" in hint or "hydroxy" in hint) and re.search(r"peel|exfoliat", name):
        return True
    percent = re.search(r"(\d+(?:[.,]\d+)?)\s*%", display_name or "")
    if percent:
        return float(percent.group(1).replace(",", ".")) >= 0.5
    if marker is not None and marker > 3 and position > marker:
        return False
    return not (key in _PH_ADJUSTERS and position > max(5, total / 2))
