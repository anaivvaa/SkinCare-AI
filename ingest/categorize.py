"""Тип средства и зона применения: по названию, описанию, составу, а в спорных случаях — моделью.

Порядок доверия: тип, заданный вручную в product_urls.txt > название > описание источника > состав
> ответ Ollama (проверяется по составу). Неуверенно -> 'other' и пометка «проверить».
"""
import json
import re
from dataclasses import dataclass

from app import llm
from app.catalog import ingredient_key
from ingest.validate import CATEGORIES

AREAS = ("face", "body", "hair", "eyes", "lips", "spot")

AREA_RULES = (  # порядок = приоритет
    ("hair", r"shampoo|conditioner\b|\bhair\b|scalp|anti[ -]?dandruff"),
    ("lips", r"\blips?\b"),
    ("eyes", r"\beyes?\b|eyelash|\blash(?:es)?\b|under[ -]?eye|\bbrows?\b|yeux|contorno de ojos"),
    ("spot", r"(?<!eye )patch(?:es)?\b|pimple|drying lotion"
             r"|(?<!dark )(?<!dark-)(?<!age )(?<!anti-)(?<!anti )\bspot (?:treatment|drying|gel|cream|control)"),
    ("body", r"\bbody\b|\bcorps\b|\bhands?\b|\bfoot\b|\bfeet\b|deodorant|antiperspirant|sanitizer|\bbaby\b|babies"
             r"|\babc(?:derm)?\b|pediatril|diaper|nappy|\bbath\b|stretch mark|intimate|toothpaste"),
)
FACE_WORD = r"\bface\b|facial|visage"

NAME_RULES = (
    ("sunscreen", r"sunscreen|sun screen|\bspf|\bfps ?\d|sunblock|sun cream|sun fluid|sun stick|sun serum"
                  r"|sun milk|anthelios|uv (?:shield|protect)"),
    ("cleanser", r"cleans(?:er|ing)|face ?wash|facial wash|body wash|cream wash|\bwash\b|\bsoap\b|shower|gel douche"
                 r"|de douche|micellar|foaming|make-?up remover|d[eé]maquillant|limpiador|lavante|\bscrub\b|wipes"),
    ("mask", r"\bmasks?\b|masque|sleeping pack|\bpack\b|\bpeel(?:ing)?\b|eye patch"),
    ("toner", r"\btoner\b|\btonic\b|\bessence\b|\bmist\b|\bpads?\b|\bspray\b|softener"),
    ("serum", r"s[eé]rum|\bamp(?:o)?ule\b|booster|\bconcentrate\b|\bdrops\b"),
    ("moisturizer", r"cream|cr[eè]me|moisturi[sz]er|moisturi[sz]ing (?:gel|fluid|milk)|lotion|emulsion|\bbalm\b"
                    r"|\bbaume\b|hydrator|ointment|\bsalve\b|\bmilk\b|hydratant|water gel|gel[ -]cream"),
    ("toner", r"\bliquid\b"),
    ("serum", r"\bsolution\b|beta hydroxy acid|treatment|corrector"),
)

DESCRIBED = re.compile(  # «… is a lightweight gel cleanser …»
    r"\b(?:is an?|an?)\s+(?:[\w'-]+[\s,]+){0,5}?"
    r"(sunscreen|cleansing (?:balm|oil|gel|milk|foam)|cleanser|face wash|serum|ampoule|toner|essence"
    r"|moisturi[sz](?:er|ing cream)|face cream|gel[ -]cream|mask)\b")
DESCRIBED_AS = {"face wash": "cleanser", "ampoule": "serum", "essence": "toner", "face cream": "moisturizer"}

# ------------------------------------------------------------ состав
_UV = re.compile(r"ethylhexyl methoxycinnamate|butyl methoxydibenzoylmethane|octocrylene|ethylhexyl salicylate"
                 r"|homosalate|bis ethylhexyloxyphenol methoxyphenyl triazine|ethylhexyl triazone"
                 r"|diethylamino hydroxybenzoyl hexyl benzoate|methylene bis benzotriazolyl tetramethylbutylphenol"
                 r"|tris biphenyl triazine|drometrizole trisiloxane|terephthalylidene dicamphor sulfonic acid"
                 r"|phenylbenzimidazole sulfonic acid|polysilicone 15|isoamyl p methoxycinnamate")
_MINERAL = re.compile(r"zinc oxide|titanium dioxide")
SURFACTANT = re.compile(
    r"(?:sodium|ammonium) (?:laureth|lauryl) sulfate|sodium c14 16 olefin sulfonate|coco betaine|lauryl betaine"
    r"|cocamidopropyl (?:betaine|hydroxysultaine)|lauryl hydroxysultaine|(?:sodium|potassium) (?:cocoyl|lauroyl) "
    r"(?:isethionate|glutamate|glycinate|sarcosinate|methyl isethionate|apple amino acids)|sodium cocoamphoacetate"
    r"|disodium (?:cocoyl glutamate|laureth sulfosuccinate|cocoamphodiacetate)|potassium (?:cocoate|myristate|laurate)"
    r"|(?:decyl|lauryl|coco|caprylyl/capryl) glucoside|sodium methyl cocoyl taurate|myristic acid")
_RINSE_EMULSIFIER = re.compile(
    r"peg 20 glyceryl triisostearate|peg 7 glyceryl cocoate|peg \d+ (?:glyceryl )?(?:iso)?stearate"
    r"|.*peg 7 esters|polyglyceryl 10 dioleate|sorbeth 30 tetraoleate|polyglyceryl 2 sesquicaprylate"
    r"|peg 6 caprylic/capric glycerides|poloxamer 184|peg 200 hydrogenated glyceryl palmate")
_TREATMENT = re.compile(r"retinol|retinal|adapalene|tretinoin|azelaic acid|glycolic acid|mandelic acid"
                        r"|salicylic acid|ascorbic acid|bakuchiol|benzoyl peroxide")
_EMULSIFIER = re.compile(
    r"(?:cetyl|cetearyl|stearyl|behenyl|arachidyl) alcohol|cetearyl olivate|sorbitan olivate|glyceryl stearate.*"
    r"|polyglyceryl \d+ .*|ceteareth \d+|ceteth \d+.*|steareth \d+|polysorbate 60|peg 100 stearate|.*cetyl phosphate"
    r"|hydrogenated lecithin|.*acryloyldimethyl ?taurate.*|acrylates/c10 30 alkyl acrylate crosspolymer"
    r"|sodium stearoyl glutamate|sucrose stearate")
_EMOLLIENT = re.compile(
    r"squalane|caprylic/capric triglyceride|.*\b(?:oil|butter)\b.*|dicaprylyl (?:carbonate|ether)|.*alkane"
    r"|.*isononanoate|.*ethylhexanoate|ethylhexyl palmitate|isopropyl (?:palmitate|myristate)|c12 15 alkyl benzoate"
    r"|isosorbide dicaprylate|triheptanoin|oleyl erucate|.*methicone|cyclopentasiloxane|petrolatum"
    r"|paraffinum liquidum.*|mineral oil|coco caprylate.*|c10 18 triglycerides|octyldodecanol|hydrogenated poly.*")
_WATER_BASE = re.compile(r"water|propanediol|.* (?:leaf|fruit|flower) (?:water|juice)|snail secretion filtrate"
                         r"|.*ferment filtrate|ethoxydiglycol|glycerin")


def guess_area(name: str, description: str | None = None) -> str:
    text = (name or "").lower()
    for area, pattern in AREA_RULES:
        if re.search(pattern, text):
            return "face" if area in ("body", "eyes") and re.search(FACE_WORD, text) else area
    first = (description or "").split(". ")[0].lower()  # «An eye cream …», «A body lotion …»
    found = re.search(r"\b(eye (?:cream|serum|gel)|body (?:lotion|cream|wash)|lip balm|shampoo|hand cream)\b", first)
    return guess_area(found.group(1)) if found else "face"


def guess_category(name: str) -> str:
    """Только по названию; 'other', если название не говорит о типе."""
    return _by_name(name, guess_area(name))


def _by_name(name: str, area: str) -> str:
    text = (name or "").lower()
    if area in ("hair", "spot") or re.search(r"deodorant|antiperspirant|sanitizer|toothpaste", text):
        return "other"
    return next((c for c, pattern in NAME_RULES if re.search(pattern, text)), "other")


def _by_description(description: str | None) -> str | None:
    found = DESCRIBED.search((description or "").lower()[:400])
    if not found:
        return None
    word = found.group(1)
    if word.startswith("cleansing"):
        return "cleanser"
    if word.startswith(("moisturi", "gel")):
        return "moisturizer"
    return DESCRIBED_AS.get(word, word)


def signals(inci: list[str]) -> dict:
    """Что в составе указывает на тип (позиции с нуля)."""
    keys = [ingredient_key(n).strip(" .") for n in inci]

    def at(rx, limit: int) -> int:
        return sum(bool(rx.fullmatch(k)) for k in keys[:limit])
    return {"keys": keys, "uv": at(_UV, len(keys)), "mineral": at(_MINERAL, 6),
            "surfactant": at(SURFACTANT, 6), "rinse": at(_RINSE_EMULSIFIER, 6),
            "treatment": any(re.fullmatch(r"retinol|retinal|adapalene|tretinoin", k) for k in keys)
            or bool(at(_TREATMENT, 8)),
            "emulsifier": at(_EMULSIFIER, 16), "emollient": at(_EMOLLIENT, 7),
            "water": "water" in keys[:3], "water_base": bool(keys) and bool(_WATER_BASE.fullmatch(keys[0]))}


def _by_composition(name: str, inci: list[str]) -> str | None:
    if not inci:
        return None
    s = signals(inci)
    if s["uv"] >= 2 or s["uv"] and s["mineral"]:
        return "sunscreen"
    if s["surfactant"] and s["water"] or not s["water"] and s["rinse"] or s["rinse"] >= 2:
        return "cleanser"
    if s["treatment"] and len(s["keys"]) > 1:
        return "serum"
    if s["water"] and s["emulsifier"] and s["emollient"] >= 2:
        return "moisturizer"
    # «Alpha Arbutin 2% + HA»: водная основа и названные активы
    if s["water_base"] and re.search(r"\d ?%|\+|peptide|factors?\b|\bacids?\b|complex|vitamin", name.lower()):
        return "serum"
    return None


@dataclass(frozen=True)
class Guess:
    category: str
    area: str
    source: str | None  # None: уверенного признака нет

    @property
    def needs_review(self) -> bool:
        return self.source in (None, "composition", "ollama")


def classify(name: str, inci: list[str] = (), description: str | None = None) -> Guess:
    area = guess_area(name, description)
    category = _by_name(name, area)
    text = name.lower()
    if category != "other" or area in ("hair", "spot") or re.search(r"deodorant|antiperspirant|sanitizer", text):
        return Guess(category, area, "name")
    described = _by_description(description)
    if described:
        return Guess(described, area, "description")
    inci = list(inci)
    s = signals(inci)
    # чистое масло или порошок: это не крем и не сыворотка
    if re.search(r"\bpowder\b", text) or not s["water"] and not s["rinse"] and (
            re.search(r"\boil\b|squalane", text)):
        return Guess("other", area, "name")
    found = _by_composition(name, inci)
    return Guess(found, area, "composition") if found else Guess("other", area, None)


# ------------------------------------------------------------ модель (только для неясных случаев)
SCHEMA = {"type": "object", "properties": {
    "category": {"type": "string", "enum": sorted(CATEGORIES)},
    "confidence": {"type": "string", "enum": ["high", "medium", "low"]}},
    "required": ["category", "confidence"]}
SYSTEM = ("You classify a skincare product by its name, description and INCI list. Answer with JSON only. "
          "category: cleanser (rinsed off), toner, serum (leave-on treatment), moisturizer (cream or lotion), "
          "sunscreen, mask, other. If unsure, use confidence low.")


def check_answer(answer: str, inci: list[str]) -> str | None:
    """Категория из ответа модели, если она не противоречит составу."""
    try:
        data = json.loads(answer)
        category, confidence = data["category"], data["confidence"]
    except (ValueError, KeyError, TypeError):
        return None
    if category not in CATEGORIES or category == "other" or confidence == "low":
        return None
    s = signals(inci)
    if (category == "cleanser" and not (s["surfactant"] or s["rinse"])
            or category == "sunscreen" and not (s["uv"] or s["mineral"])
            or category in ("serum", "toner", "moisturizer") and s["surfactant"] >= 2):
        return None
    return category


def ask_model(name: str, inci: list[str], description: str | None = None, complete=None) -> str | None:
    """None: модель не уверена, ответила неверно или недоступна."""
    question = f"Name: {name}\nDescription: {(description or '-')[:600]}\nINCI: {', '.join(inci[:30])}"
    try:
        answer = (complete or llm.complete)(SYSTEM, question, schema=SCHEMA, max_tokens=60)
    except llm.LLMError:
        return None
    return check_answer(answer, inci)
