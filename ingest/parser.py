"""Разбор страницы товара на inkeedecoder.com (перенесено из старого scraper/parser.py)."""
import re
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from app.text import canon, clean_text
from ingest.categorize import classify
from ingest.normalize import brand_name, clean_name

HEADERS = {"User-Agent": "SkinCareAI-StudentProject/0.1"}
TIMEOUT = 25

# Slug ссылки на ингредиент надёжнее текста на странице.
SPECIAL_NAMES = {
    "ascorbic-acid": "Ascorbic Acid",
    "tocopherol": "Tocopherol",
    "ferulic-acid": "Ferulic Acid",
}


def normalize_inci(display_name: str, ingredient_url: str | None = None) -> str:
    if ingredient_url:
        slug = urlparse(ingredient_url).path.rstrip("/").split("/")[-1]
        if slug in SPECIAL_NAMES:
            return SPECIAL_NAMES[slug]
    # Концентрацию и значки «органический» (* †) убираем из INCI,
    # исходный текст остаётся в display_name.
    name = re.sub(r"\(\s*[\d.,]+\s*(?:%|pp[mb])\s*\)", "", display_name, flags=re.I)  # «(5%)», «(3,000 ppm)»
    name = re.sub(r"\s+\d+(?:[.,]\d+)?\s*%", "", name)
    return clean_text(re.sub(r"[*†]", "", name)).strip()


def extract_ingredient(item, page_url: str) -> dict | None:
    link = item.select_one('a[href*="/ingredients/"]')
    if link:
        display_name = link.get_text(" ", strip=True)
        ingredient_url = urljoin(page_url, link["href"])
    else:
        clone = BeautifulSoup(str(item), "lxml")
        for el in clone.select("button, .info-circle, script, style"):
            el.decompose()
        display_name = clone.get_text(" ", strip=True)
        display_name = display_name.replace("[more]", "").replace("[less]", "").strip(" ,;")
        ingredient_url = None
    display_name = clean_text(display_name)
    if not display_name:
        return None
    return {
        "display_name": display_name,
        "inci_name": normalize_inci(display_name, ingredient_url),
        "ingredient_url": ingredient_url,
    }


def canonical_url(url: str) -> str:
    """Один адрес для одного товара: старый домен incidecoder.com и новый inkeedecoder.com,
    без параметров и хвостового слэша."""
    p = urlparse(url.strip())
    host = p.netloc.lower().removeprefix("www.")
    if host == "incidecoder.com":
        host = "inkeedecoder.com"
    return f"{p.scheme or 'https'}://{host}{p.path.rstrip('/')}"


def extract_description(soup) -> str | None:
    """Описание товара со страницы (если разметка источника изменится, просто не будет описания)."""
    block = soup.select_one("#product-details, [itemprop=description]")
    if not block:
        return None
    text = re.sub(r"\[(?:more|less)\]", " ", clean_text(block.get_text(" ", strip=True)))
    return " ".join(text.split())[:1500] or None


def extract_functions(soup, page_url: str) -> dict[str, list[str]]:
    """Адрес ингредиента -> функции из таблицы на странице (только то, что там написано)."""
    out: dict[str, list[str]] = {}
    for row in soup.select("tr"):
        link = row.select_one('a[href*="/ingredients/"]')
        functions = [canon(a.get_text(" ", strip=True)).upper()
                     for a in row.select('a[href*="/ingredient-functions/"]')]
        if link and any(functions):
            out[canonical_url(urljoin(page_url, link["href"]))] = list(dict.fromkeys(filter(None, functions)))
    return out


def parse_html(html: str, url: str, brand: str | None = None, category: str | None = None) -> dict:
    soup = BeautifulSoup(html, "lxml")
    title = soup.find("h1")
    if not title:
        raise ValueError("Название продукта не найдено")
    block = soup.select_one("#ingredlist-short, #ingredlist")
    if not block:
        raise ValueError("Блок INCI не найден")

    ingredients, functions = [], extract_functions(soup, url)
    for item in block.select('[role="listitem"]'):
        ing = extract_ingredient(item, url)
        if ing:
            ing["position"] = len(ingredients) + 1
            link = ing["ingredient_url"]
            ing["functions"] = functions.get(canonical_url(link), []) if link else []
            ingredients.append(ing)
    if not ingredients:
        raise ValueError("Список ингредиентов пуст")

    # Бренд на странице — отдельная ссылка в заголовке: <h1><a href="/brands/...">Бренд</a> Название</h1>
    name = title.get_text(" ", strip=True)
    brand_link = title.select_one('a[href*="/brands/"]')
    detected = brand_link.get_text(" ", strip=True) if brand_link else None
    if detected and name.lower().startswith(detected.lower()):
        name = name[len(detected):].strip() or name
    brand = detected or (brand or "").strip()
    if not brand:
        raise ValueError("Бренд не найден на странице, укажите его в файле: Бренд | категория | URL")

    brand = brand_name(brand)
    name = clean_name(name, brand)
    description = extract_description(soup)
    guess = classify(name, [i["inci_name"] for i in ingredients], description)
    return {
        "brand": brand,
        "name": name,
        "description": description,
        "category": category or guess.category,
        "area": guess.area,
        "category_source": "manual" if category else guess.source,
        "needs_review": False if category else guess.needs_review,
        "discontinued": bool(re.search(r"discontinued", f"{name} {description or ''}", re.I)),
        "source_url": canonical_url(url),
        "ingredients": ingredients,
    }


def fetch_product(url: str, brand: str | None = None, category: str | None = None) -> dict:
    response = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    response.raise_for_status()
    return parse_html(response.text, url, brand, category)
