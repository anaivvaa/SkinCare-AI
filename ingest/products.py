"""Импорт товаров в БД: скачать -> разобрать -> проверить -> сохранить -> пересчитать факты.

Файл ingest/product_urls.txt, по одной строке (комментарии начинаются с #):
    https://inkeedecoder.com/products/the-inkey-list-retinol-serum          <- достаточно ссылки
    Бренд | категория | https://inkeedecoder.com/products/...             <- если хотите задать вручную
Бренд и категория, если не заданы, берутся со страницы / определяются по названию.

Запуск (из корня проекта):
    py -m ingest.products               # новые ссылки из файла; уже загруженные пропускаются
    py -m ingest.products --limit 10    # не больше 10 новых за раз
    py -m ingest.products --refresh     # перезагрузить и уже загруженные
    py -m ingest.products --dry-run     # только показать, БД не трогать
"""
import argparse
import pathlib
import time

from app import llm
from app.catalog import ingredient_key
from app.db import get_connection
from app.search import norm
from ingest.parser import canonical_url, fetch_product
from ingest.validate import validate_product

URLS_FILE = pathlib.Path(__file__).with_name("product_urls.txt")
FAILED_FILE = pathlib.Path(__file__).with_name("failed_urls.txt")
PAUSE_SECONDS = 1.5  # вежливая пауза между запросами к чужому сайту


def ingredient_row(cur, inci: str) -> int:
    """Тот же компонент в другом написании («Water (Aqua)», «Glycerin*») новой записи не создаёт."""
    cur.execute("SELECT id FROM ingredients WHERE name_norm = %s", (norm(inci),))
    found = cur.fetchone()
    if found:
        return found[0]
    key = ingredient_key(inci)
    cur.execute("SELECT id, inci_name FROM ingredients ORDER BY id")
    same = next((i for i, name in cur.fetchall() if key and ingredient_key(name) == key), None)
    if same:
        return same
    cur.execute("INSERT INTO ingredients (inci_name, name_norm) VALUES (%s, %s) RETURNING id", (inci, norm(inci)))
    return cur.fetchone()[0]


def postprocess(conn) -> None:
    """После импорта: нормализация, классификация, дубликаты, разметка (то же, что audit --apply)."""
    from ingest import audit
    try:
        llm.check()
        model = llm.complete
    except llm.LLMError:
        model = None
        print("Ollama недоступна: неясные типы останутся 'other' (потом: py -m ingest.audit --apply --model)")
    done = audit.fix(conn, model=model)
    print(f"Обработка: тип или зона {done['categories']}, названия {done['names']}, дубликаты "
          f"{done['duplicates']}, размечено ингредиентов {done['tagged']}.")
    if done["backup"]:
        print(f"Резервная копия: {done['backup']}")


def save_product(conn, product: dict) -> int:
    """Сохраняет товар одной транзакцией. Повторный импорт обновляет состав."""
    errors = validate_product(product)
    if errors:
        raise ValueError("; ".join(errors))

    with conn, conn.cursor() as cur:
        brand = product["brand"].strip()
        cur.execute(
            """INSERT INTO brands (name, name_norm) VALUES (%s, %s)
               ON CONFLICT (name_norm) DO UPDATE SET name = brands.name
               RETURNING id""",
            (brand, norm(brand)),
        )
        brand_id = cur.fetchone()[0]

        cur.execute(
            """INSERT INTO products (brand_id, name, category, description, source_url, source_type,
                                     area, category_source, needs_review, discontinued)
               VALUES (%(brand_id)s, %(name)s, %(category)s, %(description)s, %(source_url)s, %(source_type)s,
                       %(area)s, %(category_source)s, %(needs_review)s, %(discontinued)s)
               ON CONFLICT (source_url) DO UPDATE SET
                   brand_id = EXCLUDED.brand_id,
                   name = EXCLUDED.name,
                   description = COALESCE(EXCLUDED.description, products.description),
                   -- заданный вручную тип обновление страницы не меняет
                   category = CASE WHEN products.category_source = 'manual'
                                    AND EXCLUDED.category_source IS DISTINCT FROM 'manual'
                                   THEN products.category ELSE COALESCE(EXCLUDED.category, products.category) END,
                   category_source = CASE WHEN products.category_source = 'manual' THEN 'manual'
                                          ELSE EXCLUDED.category_source END,
                   area = EXCLUDED.area,
                   needs_review = EXCLUDED.needs_review AND products.category_source IS DISTINCT FROM 'manual',
                   discontinued = products.discontinued OR EXCLUDED.discontinued
               RETURNING id""",
            {"brand_id": brand_id, "name": product["name"], "category": product.get("category"),
             "description": product.get("description"), "source_url": product["source_url"],
             "source_type": product.get("source_type", "inkeedecoder"), "area": product.get("area", "face"),
             "category_source": product.get("category_source"),
             "needs_review": product.get("needs_review", False),
             "discontinued": product.get("discontinued", False)},
        )
        product_id = cur.fetchone()[0]

        cur.execute("DELETE FROM product_ingredients WHERE product_id = %s", (product_id,))
        for ing in product["ingredients"]:
            ingredient_id = ingredient_row(cur, ing["inci_name"].strip())
            if ing.get("functions"):  # функции с сайта точнее выведенных из названия
                cur.execute("UPDATE ingredients SET functions = %s, functions_source = 'inkeedecoder' WHERE id = %s"
                            " AND (functions = '{}' OR functions_source = 'inci-family')",
                            (ing["functions"], ingredient_id))
            cur.execute(
                "INSERT INTO product_ingredients (product_id, position, ingredient_id, display_name)"
                " VALUES (%s, %s, %s, %s)",
                (product_id, ing["position"], ingredient_id, ing["display_name"]),
            )

        cur.execute("SELECT refresh_product_facts(%s)", (product_id,))
    return product_id


def read_urls(path: pathlib.Path = URLS_FILE) -> list[tuple[str | None, str | None, str]]:
    """(бренд, категория, url). Строка может быть просто ссылкой."""
    rows, seen = [], set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            brand, category, url = [part.strip() for part in line.split("|", 2)]
        else:
            brand, category, url = None, None, line
        url = canonical_url(url)
        if url in seen:
            continue
        seen.add(url)
        rows.append((brand or None, category or None, url))
    return rows


def already_imported(conn) -> set[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT source_url FROM products")
        return {r[0] for r in cur.fetchall()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url")
    ap.add_argument("--brand")
    ap.add_argument("--category")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--refresh", action="store_true", help="перезагрузить и уже загруженные товары")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    rows = [(args.brand, args.category, canonical_url(args.url))] if args.url else read_urls()
    conn = None if args.dry_run else get_connection()
    if conn is not None and not args.refresh:
        done = already_imported(conn)
        skipped = [r for r in rows if r[2] in done]
        rows = [r for r in rows if r[2] not in done]
        if skipped:
            print(f"Пропускаю уже загруженные: {len(skipped)} (добавьте --refresh, чтобы обновить)")
    if args.limit:
        rows = rows[: args.limit]
    print(f"К загрузке: {len(rows)}\n")

    ok = failed = 0
    failures: list[str] = []
    for n, (brand, category, url) in enumerate(rows, 1):
        try:
            product = fetch_product(url, brand, category)
            errors = validate_product(product)
            if errors:
                raise ValueError("; ".join(errors))
            label = f"{product['brand']} — {product['name']} [{product['category']}]: {len(product['ingredients'])} ингр."
            if conn is None:
                print(f"[{n}/{len(rows)}] [dry-run] {label}")
            else:
                pid = save_product(conn, product)
                print(f"[{n}/{len(rows)}] OK id={pid}  {label}")
            ok += 1
        except Exception as exc:  # один плохой URL не должен останавливать остальные
            failed += 1
            failures.append(url)
            print(f"[{n}/{len(rows)}] ERR {url}\n    {exc}")
        time.sleep(PAUSE_SECONDS)

    print(f"\nГотово: {ok} успешно, {failed} с ошибкой")
    if failures:
        FAILED_FILE.write_text("\n".join(failures) + "\n", encoding="utf-8")
        print(f"Ссылки с ошибками записаны в {FAILED_FILE.name}")
    if ok and conn is not None:
        postprocess(conn)
    if conn:
        conn.close()


if __name__ == "__main__":
    main()
