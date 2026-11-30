"""Единое написание брендов и названий товаров. Составы не переписываются: варианты одного
компонента объединяются ключом app.catalog.ingredient_key."""
import html
import re

from app.text import clean_text

# ключ (без пробелов и знаков) -> принятое написание; для брендов не из списка берётся как есть
BRANDS = (
    "The Ordinary", "The Inkey List", "CeraVe", "La Roche-Posay", "COSRX", "Purito SEOUL", "Beauty of Joseon",
    "Geek & Gorgeous", "Bioderma", "SkinCeuticals", "Caudalie", "Pestle & Mortar", "Paula's Choice", "Eucerin",
    "Avene", "Vichy", "Neutrogena", "Kiehl's", "Clinique", "Cetaphil", "Aveeno", "Byoma", "Naturium",
    "Good Molecules", "Dr. Jart+", "Round Lab", "SKIN1004", "Some By Mi", "L'Oréal Paris", "Hada Labo",
    "Drunk Elephant", "First Aid Beauty", "Glow Recipe", "Medik8", "Isntree", "Anua", "Torriden", "Klairs",
    "Innisfree", "Laneige", "Missha", "Uriage", "SVR", "A-Derma", "Ducray", "Nivea", "Garnier", "Olay",
)
ALIASES = {  # другое написание -> ключ принятого
    "inkeylist": "inkeylist", "purito": "puritoseoul", "drjart": "drjart", "drjartplus": "drjart",
    "dearklairs": "klairs", "loreal": "lorealparis", "geekandgorgeous": "geekgorgeous",
    "pestleandmortar": "pestlemortar",
}
ACRONYMS = {"aha": "AHA", "bha": "BHA", "pha": "PHA", "ha": "HA", "spf": "SPF", "egf": "EGF", "pdrn": "PDRN",
            "uv": "UV", "uva": "UVA", "uvb": "UVB", "pa": "PA"}
TYPOS = {"claming": "calming", "moisturing": "moisturizing", "cleasing": "cleansing"}


def brand_key(name: str) -> str:
    text = re.sub(r"^the\s+", "", clean_text(name).lower().strip()).replace("é", "e").replace("è", "e")
    key = re.sub(r"[^a-zа-я0-9]", "", text)
    return ALIASES.get(key, key)


_DISPLAY = {brand_key(b): b for b in BRANDS}


def brand_name(name: str) -> str:
    name = " ".join(html.unescape(clean_text(name)).split())
    return _DISPLAY.get(brand_key(name), name)


def _same_case(old: str, new: str) -> str:
    return new.upper() if old.isupper() else new.capitalize() if old[:1].isupper() else new


def clean_name(name: str, brand: str = "") -> str:
    text = " ".join(html.unescape(clean_text(name)).split()).strip(" -–|,;")
    prefix = brand.strip() + " "
    # «COSRX COSRX Snail…» и «CeraVe Foaming Cleanser» у бренда CeraVe
    while brand and text.lower().startswith(prefix.lower()) and len(text[len(prefix):].split()) >= 2:
        text = text[len(prefix):].strip()
    if text.isupper() and len(text.split()) > 1 or text.islower():
        text = text.title()
    text = re.sub(r"(?i)\b(spf|fps) ?(\d)", lambda m: f"{m[1].upper()} {m[2]}", text)
    text = re.sub(r"(\d) %", r"\1%", text)
    for wrong, right in TYPOS.items():
        text = re.sub(rf"(?i)\b{wrong}\b", lambda m: _same_case(m[0], right), text)
    return re.sub(r"(?<![\w'-])(?:" + "|".join(ACRONYMS) + r")(?![\w'+-])",
                  lambda m: ACRONYMS[m[0].lower()] if m[0][0].isupper() else m[0], text, flags=re.I)
