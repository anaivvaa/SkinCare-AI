"""Применяет стартовую разметку из tag_data.py к ингредиентам в БД и пересчитывает факты товаров.

- Варианты написания (звёздочки, скобки, дефисы, перевод через «/») сопоставляются автоматически.
- Если ингредиента из справочника ещё нет в БД (например, ниацинамида нет ни в одном товаре),
  он создаётся: бот должен знать его и отвечать «такого товара нет», а не «не знаю такого».
- Безопасно запускать много раз: строки с reviewed=true не перезаписываются.

    py -m ingest.apply_tags
"""
import re
from collections import defaultdict

from app import groups as taxonomy
from app.db import get_connection
from app.search import canon, norm
from ingest.tag_data import FAMILIES, TAGS

_FAMILIES = [(re.compile(rx), functions, enough) for rx, functions, enough in FAMILIES]
# группы, допустимые в ingredient_tags (миграция 001)
_TAG_GROUPS = {"oil", "essential_oil", "fragrance", "alcohol_denat", "acid", "retinoid", "silicone", "sulfate"}


def family(name: str) -> tuple[list[str], bool]:
    """(функции по названию, достаточно ли для разметки). Неизвестное название -> ([], False)."""
    key = canon(name)
    found = [(functions, enough) for rx, functions, enough in _FAMILIES if rx.fullmatch(key)]
    return (list(dict.fromkeys(f for functions, _ in found for f in functions)),
            any(enough for _, enough in found))


def apply_families(cur) -> dict:
    """Заполняет только пустое: справочные функции и ручную разметку не трогает."""
    cur.execute("""SELECT i.id, i.inci_name, i.functions = '{}', t.ingredient_id IS NULL
                   FROM ingredients i LEFT JOIN ingredient_tags t ON t.ingredient_id = i.id""")
    described = tagged = 0
    for ing_id, name, empty, untagged in cur.fetchall():
        key = name
        if canon(name).split("/")[0] in ("aqua", "water", "eau"):
            key = "water"
        functions, enough = family(key)
        if functions and empty:
            cur.execute("UPDATE ingredients SET functions = %s, functions_source = 'inci-family' WHERE id = %s",
                        (functions, ing_id))
            described += 1
        if enough and untagged:
            codes = {"acid" if c in ("aha", "bha", "pha") else c for c in taxonomy.classify(name)}
            cur.execute("INSERT INTO ingredient_tags (ingredient_id, groups) VALUES (%s, %s) "
                        "ON CONFLICT DO NOTHING", (ing_id, sorted(codes & _TAG_GROUPS)))
            tagged += cur.rowcount
    return {"described": described, "family_tagged": tagged}


def apply(conn) -> dict:
    tagged = aliases = created = 0
    with conn, conn.cursor() as cur:
        cur.execute("SELECT id, inci_name FROM ingredients")
        rows = cur.fetchall()
        by_canon: dict[str, list[int]] = defaultdict(list)
        for ing_id, name in rows:
            by_canon[canon(name)].append(ing_id)
        # canon сначала убирает скобки: в «Parfum/Fragrance (F.I.L. C1/1)» внутри тоже есть «/»
        compound = [(ing_id, set(key.split("/")))
                    for ing_id, key in ((i, canon(n)) for i, n in rows) if "/" in key]

        for names, ru, groups, com, irr, active in TAGS:
            keys = {canon(n) for n in names}
            ids = {i for key in keys for i in by_canon.get(key, [])}
            # «Parfum/Fragrance», «Aqua/Water/Eau»: перевод через «/», если известны хотя бы две части.
            # Сами части становятся синонимами, чтобы «без parfum» исключало и такую запись.
            for ing_id, parts in compound:
                known = parts & keys
                if len(known) >= 2:
                    ids.add(ing_id)
                    for part in known:
                        cur.execute("INSERT INTO ingredient_aliases (alias_norm, ingredient_id) "
                                    "VALUES (%s, %s) ON CONFLICT DO NOTHING", (part, ing_id))
                        aliases += cur.rowcount
            ids = sorted(ids)
            if not ids:
                primary = names[0].title()
                cur.execute(
                    """INSERT INTO ingredients (inci_name, name_norm) VALUES (%s, %s)
                       ON CONFLICT (name_norm) DO UPDATE SET inci_name = ingredients.inci_name
                       RETURNING id""", (primary, norm(primary)))
                new_id = cur.fetchone()[0]
                by_canon[canon(primary)].append(new_id)
                ids = [new_id]
                created += 1
            for ing_id in ids:
                cur.execute(
                    """INSERT INTO ingredient_tags
                           (ingredient_id, groups, comedogenic, irritation, is_active, reviewed)
                       VALUES (%s, %s, %s, %s, %s, false)
                       ON CONFLICT (ingredient_id) DO UPDATE SET
                           groups = EXCLUDED.groups, comedogenic = EXCLUDED.comedogenic,
                           irritation = EXCLUDED.irritation, is_active = EXCLUDED.is_active
                       WHERE NOT ingredient_tags.reviewed""",
                    (ing_id, groups, com, irr, active))
                tagged += 1
                for alias in ru:
                    cur.execute(
                        "INSERT INTO ingredient_aliases (alias_norm, ingredient_id) VALUES (%s, %s)"
                        " ON CONFLICT DO NOTHING", (norm(alias), ing_id))
                    aliases += cur.rowcount
        families = apply_families(cur)
        cur.execute("SELECT refresh_all_product_facts()")
    return {"tagged": tagged, "aliases": aliases, "created": created, **families}


def coverage(conn) -> tuple[list[tuple], list[tuple]]:
    """(по товарам: название, размечено, всего), (чаще всего встречающиеся без разметки)."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT p.name, count(t.ingredient_id), count(*)
            FROM products p
            JOIN product_ingredients pi ON pi.product_id = p.id
            LEFT JOIN ingredient_tags t ON t.ingredient_id = pi.ingredient_id
            GROUP BY p.id, p.name ORDER BY p.id""")
        per_product = cur.fetchall()
        cur.execute("""
            SELECT i.inci_name, count(*) AS n
            FROM product_ingredients pi
            JOIN ingredients i ON i.id = pi.ingredient_id
            LEFT JOIN ingredient_tags t ON t.ingredient_id = i.id
            WHERE t.ingredient_id IS NULL
            GROUP BY i.inci_name ORDER BY n DESC, i.inci_name LIMIT 40""")
        missing = cur.fetchall()
    return per_product, missing


def main() -> None:
    conn = get_connection()
    stats = apply(conn)
    print(f"Размечено: {stats['tagged']}, создано новых ингредиентов из справочника: "
          f"{stats['created']}, добавлено русских названий: {stats['aliases']}")
    print(f"По названиям INCI: функции добавлены {stats['described']}, размечено {stats['family_tagged']}")
    per_product, missing = coverage(conn)
    print("\nПокрытие разметкой по товарам:")
    for name, tagged, total in per_product:
        print(f"  {tagged}/{total}  {name}")
    if missing:
        print("\nВстречаются в товарах, но не размечены (добавьте в ingest/tag_data.py):")
        for name, n in missing:
            print(f"  {n}x  {name}")
    conn.close()


if __name__ == "__main__":
    main()
