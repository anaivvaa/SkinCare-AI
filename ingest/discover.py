"""Собирает ссылки на товары со страниц-списков (бренд, категория, «новинки») и дописывает их
в ingest/product_urls.txt. Сами товары не загружает: это делает ingest.products.

    py -m ingest.discover https://inkeedecoder.com/brands/the-inkey-list
    py -m ingest.discover URL1 URL2 --max 30
    py -m ingest.discover URL --dry-run          # только показать, файл не менять
"""
import argparse
import re
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from ingest.parser import HEADERS, TIMEOUT, canonical_url
from ingest.products import PAUSE_SECONDS, URLS_FILE, read_urls

PRODUCT_PATH = re.compile(r"^/products/[^/?#]+$")


def extract_product_links(html: str, page_url: str) -> list[str]:
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    for a in soup.select("a[href]"):
        url = canonical_url(urljoin(page_url, a["href"]))
        host = urlparse(url).netloc
        if host == "inkeedecoder.com" and PRODUCT_PATH.match(urlparse(url).path) and url not in found:
            found.append(url)
    return found


def next_page(html: str, page_url: str) -> str | None:
    """Ссылка «Next page >>» в списке бренда."""
    soup = BeautifulSoup(html, "lxml")
    link = next((a for a in soup.select("a[href]") if "next page" in a.get_text(" ", strip=True).lower()), None)
    if not link:
        return None
    url = urljoin(page_url, link["href"])
    return url if urlparse(url).netloc == urlparse(page_url).netloc else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("pages", nargs="+", help="адреса страниц со списками товаров")
    ap.add_argument("--max", type=int, default=50, help="сколько новых ссылок добавить максимум")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    known = {url for _, _, url in read_urls()} if URLS_FILE.exists() else set()
    new: list[str] = []
    for page in args.pages:
        try:
            r = requests.get(page, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
        except requests.RequestException as exc:
            print(f"ERR {page}\n    {exc}")
            continue
        links = extract_product_links(r.text, page)
        fresh = [u for u in links if u not in known and u not in new]
        print(f"{page}: найдено товаров {len(links)}, новых {len(fresh)}")
        new.extend(fresh)
        time.sleep(PAUSE_SECONDS)

    new = new[: args.max]
    if not new:
        print("Новых ссылок нет.")
        return
    if args.dry_run:
        print("\n".join(new))
        return
    with URLS_FILE.open("a", encoding="utf-8") as f:
        f.write("\n" + "\n".join(new) + "\n")
    print(f"\nДобавлено в {URLS_FILE.name}: {len(new)}. Теперь: py -m ingest.products")


if __name__ == "__main__":
    main()
