"""Массовый импорт брендов: все страницы списка -> ссылки на товары -> импорт -> обработка.

    py -m ingest.brands                          бренды из ingest/brands.txt, пока в базе не станет 1200 товаров
    py -m ingest.brands cerave cosrx             только эти бренды
    py -m ingest.brands cerave --dry-run         показать, что будет загружено (базу не менять)
    py -m ingest.brands --target 1500 --per-brand 60
    py -m ingest.brands --retry-failed           повторить и окончательные ошибки

Можно прерывать и запускать снова: загруженные товары пропускаются, временные ошибки повторяются,
окончательные (нет страницы, не разобрана) запоминаются в ingest/import_state.json.
Запросы идут по одному с паузой, правила robots.txt соблюдаются.
"""
import argparse
import json
import pathlib
import re
import time
from urllib.robotparser import RobotFileParser

import requests

from app.db import get_connection
from ingest.discover import extract_product_links, next_page
from ingest.parser import HEADERS, TIMEOUT, parse_html
from ingest.products import PAUSE_SECONDS, already_imported, postprocess, save_product

SITE = "https://inkeedecoder.com"
BRANDS_FILE = pathlib.Path(__file__).with_name("brands.txt")
STATE_FILE = pathlib.Path(__file__).with_name("import_state.json")
MAX_PAGES = 60
STOP_AFTER = 8  # столько временных ошибок подряд: сайт недоступен или просит остановиться
# не уход: декоративная косметика и волосы (по словам в адресе товара)
SKIP = re.compile(r"(?<![a-z])(?:foundation|concealer|lipstick|lip-(?:gloss|tint|liner|stick|colou?r)|mascara"
                  r"|eyeshadow|eye-?liner|blush(?:er)?|bronzer|highlighter|bb-cream|cc-cream|cushion|powder-puff"
                  r"|nail|perfume|eau-de|shampoo|conditioner|hair|deodorant|antiperspirant|toothpaste|candle"
                  r"|setting-spray|makeup-primer|brow)(?![a-z])")


class Permanent(Exception):
    """Повторять бессмысленно."""


class Transient(Exception):
    """Сеть, перегрузка сайта: стоит повторить позже."""


def fetch(url: str, get=requests.get, sleep=time.sleep, attempts: int = 3) -> str:
    for attempt in range(1, attempts + 1):
        wait = 2 ** attempt
        try:
            response = get(url, headers=HEADERS, timeout=TIMEOUT)
        except requests.RequestException as exc:
            problem = f"сеть: {type(exc).__name__}"
        else:
            if response.status_code == 200:
                return response.text
            problem = f"HTTP {response.status_code}"
            if response.status_code not in (408, 425, 429) and response.status_code < 500:
                raise Permanent(problem)
            retry_after = str(getattr(response, "headers", {}).get("Retry-After", ""))
            if retry_after.isdigit():
                wait = min(int(retry_after), 120)
        if attempt < attempts:
            sleep(wait)
    raise Transient(problem)


def brand_links(slug: str, load=fetch, pause: float = PAUSE_SECONDS) -> list[str]:
    """Все ссылки на товары бренда со всех страниц списка."""
    url, seen, links = f"{SITE}/brands/{slug}", set(), {}
    while url and url not in seen and len(seen) < MAX_PAGES:
        seen.add(url)
        html = load(url)
        new = [u for u in extract_product_links(html, url) if u not in links]
        if not new:
            break
        links.update(dict.fromkeys(new))
        url = next_page(html, url)
        time.sleep(pause)
    return list(links)


def read_brands(path: pathlib.Path = BRANDS_FILE) -> list[str]:
    lines = (line.split("#")[0].strip() for line in path.read_text(encoding="utf-8").splitlines())
    return list(dict.fromkeys(line.rstrip("/").split("/")[-1] for line in lines if line))


def load_state(path: pathlib.Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def run(conn, slugs: list[str], target: int = 1200, per_brand: int = 60, retry_failed: bool = False,
        everything: bool = False, dry_run: bool = False, load=fetch, state_file: pathlib.Path = STATE_FILE,
        pause: float = PAUSE_SECONDS, allowed=lambda url: True) -> dict:
    done = already_imported(conn)
    failed = load_state(state_file)  # адрес -> причина (только окончательные ошибки)
    stats = {"imported": 0, "failed": 0, "later": 0, "total": len(done), "stopped": False}
    in_a_row = 0
    for slug in slugs:
        if stats["total"] >= target or stats["stopped"]:
            break
        page = f"{SITE}/brands/{slug}"
        if not allowed(page):
            print(f"{slug}: запрещено robots.txt, пропускаю")
            continue
        try:
            links = brand_links(slug, load, pause)
        except (Permanent, Transient) as exc:
            print(f"{slug}: список не загружен ({exc})")
            in_a_row = in_a_row + 1 if isinstance(exc, Transient) else 0
            stats["stopped"] = in_a_row >= STOP_AFTER
            continue
        queue = [u for u in links if u not in done and (retry_failed or u not in failed)
                 and (everything or not SKIP.search(u.rsplit("/", 1)[-1])) and allowed(u)]
        have = sum(u in done for u in links)
        queue = queue[: max(0, min(per_brand - have, target - stats["total"]))]
        print(f"{slug}: товаров в списке {len(links)}, уже в базе {have}, загружаю {len(queue)}")
        if dry_run:
            print("".join(f"   {u}\n" for u in queue), end="")
            stats["total"] += len(queue)
            continue
        for number, url in enumerate(queue, 1):
            try:
                try:
                    product = parse_html(load(url), url)
                    save_product(conn, product)
                except ValueError as exc:  # страница не разобрана или не прошла проверку
                    raise Permanent(str(exc)) from exc
            except Permanent as exc:
                failed[url] = str(exc)
                stats["failed"] += 1
                in_a_row = 0
                print(f"   [{number}/{len(queue)}] ошибка: {url}: {exc}")
            except Transient as exc:
                stats["later"] += 1
                in_a_row += 1
                print(f"   [{number}/{len(queue)}] позже: {url}: {exc}")
            else:
                done.add(url)
                failed.pop(url, None)
                stats["imported"] += 1
                stats["total"] += 1
                in_a_row = 0
                print(f"   [{number}/{len(queue)}] {product['brand']} {product['name']} [{product['category']}]")
            state_file.write_text(json.dumps(failed, ensure_ascii=False, indent=1), encoding="utf-8")
            if in_a_row >= STOP_AFTER:
                stats["stopped"] = True
                break
            time.sleep(pause)
    return stats


def robots(get=requests.get):
    """Проверка адреса по robots.txt сайта; если его не прочитать, импорт не начинается."""
    parser = RobotFileParser()
    parser.parse(fetch(f"{SITE}/robots.txt", get=get).splitlines())
    return lambda url: parser.can_fetch(HEADERS["User-Agent"], url)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("brands", nargs="*", help="адреса брендов; без них берётся ingest/brands.txt")
    ap.add_argument("--target", type=int, default=1200, help="сколько товаров должно стать в базе")
    ap.add_argument("--per-brand", type=int, default=60, help="не больше стольких товаров на бренд")
    ap.add_argument("--all", action="store_true", help="брать и декоративную косметику, и волосы")
    ap.add_argument("--retry-failed", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    try:
        allowed = robots()
    except (Permanent, Transient) as exc:
        raise SystemExit(f"Не удалось прочитать robots.txt ({exc}). Проверьте интернет и повторите.")
    conn = get_connection()
    stats = {"imported": 0}
    try:
        stats = run(conn, args.brands or read_brands(), args.target, args.per_brand, args.retry_failed,
                    args.all, args.dry_run, allowed=allowed)
        print(f"\nЗагружено {stats['imported']}, окончательных ошибок {stats['failed']}, отложено "
              f"{stats['later']}. Товаров в базе: {stats['total']}"
              + (" (с учётом запланированных)" if args.dry_run else ""))
        if stats["stopped"]:
            print("Остановлено: слишком много ошибок подряд. Запустите ту же команду позже.")
    except KeyboardInterrupt:
        conn.rollback()
        print("\nПрервано. Загруженное сохранено.")
        stats["imported"] = 1
    finally:
        if stats["imported"] and not args.dry_run:
            postprocess(conn)
        conn.close()


if __name__ == "__main__":
    main()
