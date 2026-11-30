"""Нормализация названий: общая для поиска, классификации и импорта."""
import re
import unicodedata

# невидимые символы (пробел нулевой ширины и т.п.): сайт-источник вставляет их после «/»
INVISIBLE = dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\u2060\ufeff"))


def clean_text(text: str) -> str:
    return str(text or "").translate(INVISIBLE)


def norm(text: str) -> str:
    return " ".join(clean_text(text).lower().split())


def canon(name: str) -> str:
    """Ключ для сравнения вариантов написания одного INCI: регистр, дефисы, точки,
    значки * † и пояснения в скобках не важны («Parfum (Fragrance)» == «parfum»)."""
    text = unicodedata.normalize("NFKC", clean_text(name)).lower()
    stripped = text
    while True:
        shorter = re.sub(r"\([^()]*\)", " ", stripped)
        if shorter == stripped:
            break
        stripped = shorter
    if stripped.strip(" *†‡."):  # всё название в скобках -> скобки не выбрасываем
        text = stripped
    text = re.sub(r"[-\u2010-\u2015\u2212*†‡.()]", " ", text)
    return re.sub(r" ?/ ?", "/", " ".join(text.split()))
