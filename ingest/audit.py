"""Проверка качества данных: что мешает правильному поиску, составам и подбору.

    py -m ingest.audit                      предварительный просмотр, база не меняется
    py -m ingest.audit --apply              применить с резервной копией: названия и бренды, типы и
                                            зоны применения, снятые с производства, дубликаты,
                                            функции и разметка ингредиентов
    py -m ingest.audit --apply --model      то же, а неясные типы дополнительно спросить у Ollama
    py -m ingest.audit --restore <файл>     вернуть товары и бренды из резервной копии

Ничего не удаляется: дубликат (то же название и тот же состав) только помечается, разные составы
остаются версиями. Типы, заданные вручную (product_urls.txt, category_source='manual'), не меняются.
"""
import argparse
import json
import pathlib
import re
from collections import Counter, defaultdict
from datetime import datetime

from app import groups, llm
from app.catalog import Catalog, ingredient_key
from app.db import get_connection
from app.search import norm, product_key
from ingest.apply_tags import apply, coverage
from ingest.categorize import ask_model, classify
from ingest.normalize import brand_key, brand_name, clean_name
from ingest.products import URLS_FILE, read_urls

BACKUPS = pathlib.Path(__file__).resolve().parent.parent / "backups"
OLD = re.compile(r"discontinued|old version|\(old\)|eu version|reformulat", re.IGNORECASE)
# только прямое указание: «старая версия» не значит «снят с производства»
GONE = re.compile(r"discontinued|снят[оа]? с производства", re.IGNORECASE)
COLUMNS = ("id", "brand_id", "name", "category", "area", "category_source", "needs_review", "discontinued",
           "duplicate_of")
# служебные коды поставщика и обрывки страницы внутри названия компонента
SUSPICIOUS = re.compile(r"\(\d{3,}\)|F\.I\.L\.|may contain|ingredients|\+/-|https?:|www\.", re.IGNORECASE)


def products(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(f"""SELECT {", ".join("p." + c for c in COLUMNS)}, p.source_url, p.description,
                   COALESCE(b.name, '') AS brand,
                   COALESCE((SELECT array_agg(i.inci_name ORDER BY pi.position) FROM product_ingredients pi
                             JOIN ingredients i ON i.id = pi.ingredient_id WHERE pi.product_id = p.id), '{{}}') AS inci
            FROM products p LEFT JOIN brands b ON b.id = p.brand_id ORDER BY p.id""")
        names = [c[0] for c in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def classification(row: dict, name: str, manual: set[str], model=None) -> tuple:
    """(категория, зона, откуда, проверить) для товара."""
    current, source, review = row["category"], row["category_source"], row["needs_review"]
    guess = classify(name, row["inci"], row["description"])
    if row["source_url"] in manual or source == "manual":
        return current, guess.area, "manual", False
    known = current not in (None, "other")
    if guess.source == "name" or guess.source and not known:
        return guess.category, guess.area, guess.source, guess.needs_review
    if known or source == "ollama":  # уже известный тип косвенные признаки не меняют
        return current, guess.area, source, review
    if model and guess.area == "face":
        answer = ask_model(name, row["inci"], row["description"], model)
        if answer:
            return answer, guess.area, "ollama", True
    return "other", guess.area, None, True


def _words(row: dict) -> set[str]:
    name = re.sub(r"\([^()]*\)", " ", norm(row["name"])).replace("moisturis", "moisturiz")
    return set(re.findall(r"[a-zа-яё0-9]+", name)) - set(re.findall(r"[a-zа-яё0-9]+", norm(row["brand"])))


def _same_product(a: dict, b: dict) -> bool:
    """Одно средство под двумя названиями («Jelly Joker» и «Jelly Joker Low pH Gentle Cleanser»):
    одно название входит в другое, а составы совпадают или почти совпадают."""
    first, second = _words(a), _words(b)
    if a["area"] != b["area"] or not first or not second or not (first <= second or second <= first):
        return False
    x, y = ({ingredient_key(n) for n in row["inci"]} for row in (a, b))
    if x == y:
        return True
    # почти тот же состав; разные цифры в названии — это разные концентрации
    return (len(x & y) / len(x | y) >= 0.9 and not any(c.isdigit() for word in first ^ second for c in word)
            and product_key(a["brand"], a["name"]) != product_key(b["brand"], b["name"]))


def duplicates(rows: list[dict]) -> dict[int, int]:
    """id копии -> id основной записи. Копии: то же название и состав, либо одно средство под двумя
    названиями. Разные формулы под одним названием копиями не считаются: подбор и так покажет одну."""
    parent = {row["id"]: row["id"] for row in rows}

    def root(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    brands = defaultdict(list)
    for row in rows:
        if row["inci"]:
            brands[brand_key(row["brand"])].append(row)
    for group in brands.values():
        for n, a in enumerate(group):
            for b in group[n + 1:]:
                exact = (product_key(a["brand"], a["name"]) == product_key(b["brand"], b["name"])
                         and [ingredient_key(i) for i in a["inci"]] == [ingredient_key(i) for i in b["inci"]])
                if exact or _same_product(a, b):
                    parent[root(a["id"])] = root(b["id"])
    families = defaultdict(list)
    for row in rows:
        families[root(row["id"])].append(row)
    out = {}
    for group in families.values():  # видимой остаётся выпускаемая запись с самым полным названием
        main = min(group, key=lambda r: (r["discontinued"], -len(_words(r)), r["id"]))
        out |= {r["id"]: main["id"] for r in group if r["id"] != main["id"]}
    return out


def plan(conn, model=None) -> list[dict]:
    """Строки товаров, какими они должны стать: [{"old": ..., "new": ...}] только для изменяемых."""
    manual = {url for _, category, url in read_urls() if category} if URLS_FILE.exists() else set()
    rows = products(conn)
    new_rows = []
    for row in rows:
        new = dict(row)
        new["brand"] = brand_name(row["brand"])
        new["name"] = clean_name(row["name"], new["brand"])
        new["category"], new["area"], new["category_source"], new["needs_review"] = classification(
            row, new["name"], manual, model)
        new["discontinued"] = bool(row["discontinued"] or GONE.search(f"{row['name']} {row['description'] or ''}"))
        new_rows.append(new)
    copies = duplicates(new_rows)
    out = []
    for old, new in zip(rows, new_rows):
        new["duplicate_of"] = copies.get(new["id"])
        if any(old[c] != new[c] for c in COLUMNS):
            out.append({"old": old, "new": new})
    return out


def brand_changes(conn) -> list[tuple[str, str, int, list[int]]]:
    """(лишнее написание, основное, id основного бренда, id товаров). Основное — где больше товаров."""
    with conn.cursor() as cur:
        cur.execute("""SELECT b.id, b.name, COALESCE(array_agg(p.id) FILTER (WHERE p.id IS NOT NULL), '{}')
                       FROM brands b LEFT JOIN products p ON p.brand_id = b.id GROUP BY b.id ORDER BY b.id""")
        rows = cur.fetchall()
    same = defaultdict(list)
    for brand_id, name, items in rows:
        same[brand_key(name)].append((brand_id, name, items))
    out = []
    for variants in same.values():
        main = max(variants, key=lambda v: (len(v[2]), len(v[1])))
        out += [(name, brand_name(main[1]), main[0], items) for brand_id, name, items in variants
                if brand_id != main[0] and items]
    return out


def renames(conn) -> list[tuple[int, str, str]]:
    """Бренды, у которых меняется только написание: (id, сейчас, должно быть)."""
    merged = {old for old, *_ in brand_changes(conn)}
    with conn.cursor() as cur:
        cur.execute("SELECT id, name, name_norm FROM brands ORDER BY id")
        rows = cur.fetchall()
    taken = {n for _, _, n in rows}
    return [(i, name, brand_name(name)) for i, name, current in rows
            if name not in merged and brand_name(name) != name
            and (norm(brand_name(name)) == current or norm(brand_name(name)) not in taken)]


def backup(conn, product_ids: list[int], folder: pathlib.Path = BACKUPS) -> pathlib.Path:
    with conn.cursor() as cur:
        cur.execute(f"SELECT {', '.join(COLUMNS)} FROM products WHERE id = ANY(%s) ORDER BY id", (product_ids,))
        rows = [dict(zip(COLUMNS, r)) for r in cur.fetchall()]
        cur.execute("SELECT id, name, name_norm FROM brands ORDER BY id")
        saved = {"products": rows, "brands": [dict(zip(("id", "name", "name_norm"), r)) for r in cur.fetchall()]}
    folder.mkdir(exist_ok=True)
    path = folder / f"audit-{datetime.now():%Y%m%d-%H%M%S-%f}.json"
    path.write_text(json.dumps(saved, ensure_ascii=False, indent=1), encoding="utf-8")
    if json.loads(path.read_text(encoding="utf-8")) != saved:  # без проверенной копии ничего не меняем
        raise RuntimeError(f"Резервная копия не читается: {path}")
    return path


def fix(conn, folder: pathlib.Path = BACKUPS, model=None) -> dict:
    changes, merges, spelled = plan(conn, model), brand_changes(conn), renames(conn)
    touched = sorted({c["old"]["id"] for c in changes} | {i for m in merges for i in m[3]})
    path = backup(conn, touched, folder) if touched or spelled else None
    conn.commit()
    with conn, conn.cursor() as cur:
        for change in changes:
            new = change["new"]
            cur.execute("UPDATE products SET " + ", ".join(f"{c} = %({c})s" for c in COLUMNS[2:])
                        + " WHERE id = %(id)s", new)
        for _, main, brand_id, product_ids in merges:
            cur.execute("UPDATE products SET brand_id = %s WHERE id = ANY(%s)", (brand_id, product_ids))
        for brand_id, _, name in [*spelled, *((m[2], "", m[1]) for m in merges)]:
            cur.execute("""UPDATE brands SET name = %(n)s, name_norm = %(k)s WHERE id = %(id)s AND NOT EXISTS
                           (SELECT 1 FROM brands WHERE name_norm = %(k)s AND id <> %(id)s)""",
                        {"n": name, "k": norm(name), "id": brand_id})
    tags = apply(conn)

    def differs(*columns):
        return sum(any(c["old"][k] != c["new"][k] for k in columns) for c in changes)
    return {"categories": differs("category", "area"), "names": differs("name"),
            "brands": sum(len(m[3]) for m in merges) + len(spelled),
            "discontinued": differs("discontinued"), "duplicates": differs("duplicate_of"),
            "described": tags["described"], "tagged": tags["family_tagged"], "backup": path}


def restore(conn, path: pathlib.Path) -> int:
    saved = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(saved, list):  # копия прежнего формата
        saved = {"products": saved, "brands": []}
    with conn, conn.cursor() as cur:
        for row in saved["brands"]:
            cur.execute("UPDATE brands SET name = %(name)s, name_norm = %(name_norm)s WHERE id = %(id)s", row)
        for row in saved["products"]:
            cur.execute("UPDATE products SET " + ", ".join(f"{c} = %({c})s" for c in row if c != "id")
                        + " WHERE id = %(id)s", row)
    return len(saved["products"])


def preview(changes: list[dict]) -> dict[str, list[str]]:
    out = {"types": [], "names": [], "gone": [], "copies": [], "review": []}
    for change in changes:
        old, new = change["old"], change["new"]
        label = f"{new['brand']} {new['name']} (id {new['id']})"
        if (old["category"], old["area"]) != (new["category"], new["area"]):
            source = f" [{new['category_source']}]" if new["category_source"] else ""
            out["types"].append(f"{old['category'] or '—'}/{old['area']} -> {new['category']}/{new['area']}{source}: "
                                f"{label}")
        if old["name"] != new["name"]:
            out["names"].append(f"«{old['name']}» -> «{new['name']}»")
        if new["discontinued"] and not old["discontinued"]:
            out["gone"].append(label)
        if new["duplicate_of"] and new["duplicate_of"] != old["duplicate_of"]:
            out["copies"].append(f"{label} — копия id {new['duplicate_of']}")
        if new["needs_review"]:
            out["review"].append(f"{new['category']}: {label}")
    return out


def report(conn) -> dict:
    catalog = Catalog.load(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT id, price FROM products")
        no_price = sum(price is None for _, price in cur.fetchall())
        cur.execute("""SELECT pi.product_id, pi.position, i.id, i.inci_name, pi.display_name
                       FROM product_ingredients pi JOIN ingredients i ON i.id = pi.ingredient_id
                       ORDER BY pi.product_id, pi.position""")
        links = cur.fetchall()
        cur.execute("SELECT count(*), count(*) FILTER (WHERE functions <> '{}') FROM ingredients")
        ingredients, described = cur.fetchone()
        cur.execute("SELECT area, count(*) FROM products GROUP BY area ORDER BY 2 DESC")
        areas = cur.fetchall()
        cur.execute("""SELECT concat_ws(' ', b.name, p.name), p.category, p.id FROM products p
                       LEFT JOIN brands b ON b.id = p.brand_id WHERE p.needs_review ORDER BY p.id""")
        review = [f"{c}: {n} (id {i})" for n, c, i in cur.fetchall()]
    conn.commit()
    names, positions, inside = defaultdict(list), defaultdict(list), defaultdict(list)
    variants, uses, suspicious = defaultdict(set), Counter(), []
    for product_id, position, ing_id, inci, shown in links:
        names[product_id].append(inci)
        positions[product_id].append(position)
        inside[(product_id, ing_id)].append(position)
        uses[inci] += 1
        text = shown or inci
        if SUSPICIOUS.search(text) or len(text) > 80:
            suspicious.append(f"id {product_id}, позиция {position}: {text}")
    for item in catalog.items.values():
        for key, inci in zip(item.composition, names[item.id]):
            variants[key].add(inci)
    same = defaultdict(list)
    for item in catalog.items.values():
        same[product_key(item.brand, item.name)].append(item)
    copies, versions = [], []
    for group in same.values():
        if len(group) > 1:
            line = " | ".join(f"{i.full} (id {i.id}, {len(i.composition)} комп.)" for i in group)
            (copies if len({i.composition for i in group}) == 1 else versions).append(line)
    items = catalog.items.values()
    return {
        "products": len(catalog.items),
        "areas": areas,
        "review": review,
        "categories": Counter(i.category for i in items),
        "no_price": no_price,
        "short": [f"{i.full}: {len(i.composition)}" for i in items if 0 < len(i.composition) < 10],
        "empty": [f"{i.full} (id {i.id})" for i in items if not i.composition],
        "broken_order": [f"id {p}" for p, order in positions.items() if order != list(range(1, len(order) + 1))],
        "repeated": [f"id {p}: {names[p][positions[p].index(at[0])]} на позициях {', '.join(map(str, at))}"
                     for (p, _), at in inside.items() if len(at) > 1],
        "old": [f"{i.full} (id {i.id})" for i in items if OLD.search(i.name)],
        "copies": copies, "versions": versions,
        "spellings": [" = ".join(sorted(v)) for v in variants.values() if len(v) > 1],
        "suspicious": suspicious,
        "unclassified": Counter({name: n for name, n in uses.items() if not groups.classify(name)}),
        "ingredients": ingredients, "described": described,
        "groups": Counter(code for composition in names.values()
                          for code in {c for n in composition for c in groups.classify(n)}),
    }


def show(title: str, lines: list[str], limit: int = 10) -> None:
    print(f"{title}: {len(lines)}")
    for line in lines[:limit]:
        print("   " + line)
    if len(lines) > limit:
        print(f"   … ещё {len(lines) - limit} (--all покажет всё)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", "--fix", dest="apply", action="store_true", help="применить исправления")
    ap.add_argument("--model", action="store_true", help="неясные типы спросить у Ollama")
    ap.add_argument("--restore", type=pathlib.Path)
    ap.add_argument("--all", action="store_true", help="не сокращать списки")
    args = ap.parse_args()
    conn = get_connection()
    if args.restore:
        print(f"Восстановлено товаров: {restore(conn, args.restore)}")
        return conn.close()
    model = None
    if args.model:
        try:
            llm.check()
            model = llm.complete
        except llm.LLMError as exc:
            print(f"{exc} Продолжаю без модели.")
    if args.apply:
        done = fix(conn, model=model)
        print(f"Применено. Тип или зона: {done['categories']}, названия: {done['names']}, бренды: {done['brands']}, "
              f"снятые: {done['discontinued']}, дубликаты: {done['duplicates']}; ингредиенты: функции "
              f"{done['described']}, разметка {done['tagged']}.")
        if done["backup"]:
            print(f"Резервная копия: {done['backup']} (отмена: py -m ingest.audit --restore <этот файл>)")
        print()
    r = report(conn)
    _, missing = coverage(conn)
    limit = 10_000 if args.all else 10
    print(f"Товаров: {r['products']}. Типы: " + ", ".join(f"{k} {v}" for k, v in r["categories"].most_common()))
    print(f"Без цены: {r['no_price']} (при запросе с бюджетом они не предлагаются)")
    print("Зоны применения: " + ", ".join(f"{a} {n}" for a, n in r["areas"]))
    if not args.apply:
        found = preview(plan(conn, model))
        print("\nБудет изменено командой --apply:")
        show("Тип или зона применения", found["types"], limit)
        show("Названия", found["names"], limit)
        show("Бренды", [f"«{old}» -> «{main}»: товаров {len(ids)}" for old, main, _, ids in brand_changes(conn)]
             + [f"«{old}» -> «{new}»" for _, old, new in renames(conn)], limit)
        show("Отметить снятыми с производства", found["gone"], limit)
        show("Отметить дубликатами (не удаляются)", found["copies"], limit)
        show("Тип определён косвенно или неизвестен, стоит проверить", found["review"], limit)
        print()
    else:
        show("Тип определён косвенно или неизвестен, стоит проверить", r["review"], limit)
    show("Одинаковые товары с одним составом (в подборе виден один)", r["copies"], limit)
    show("Версии одного товара с разными составами (клиент выбирает, не объединять)", r["versions"], limit)
    show("Старые, снятые или региональные версии", r["old"], limit)
    show("Товары без состава", r["empty"], limit)
    show("Нарушен порядок позиций состава", r["broken_order"], limit)
    show("Компонент повторяется в одном составе (сверьте с упаковкой)", r["repeated"], limit)
    show("Короткий состав (<10, проверьте, не оборван ли)", r["short"], limit)
    show("Подозрительные названия компонентов (сверьте с источником)", r["suspicious"], limit)
    show("Один компонент несколькими записями (поиск их объединяет, удалять не нужно)", r["spellings"], limit)
    print(f"Ингредиентов: {r['ingredients']}, из них с описанием функций: {r['described']}"
          + ("  <- справочник не перенесён (ingest/migrate_old_knowledge.py)" if not r["described"] else ""))
    show("Компоненты в составах без группы (по частоте)",
         [f"{name}: {n}" for name, n in r["unclassified"].most_common()], limit)
    print("Товаров с группой в составе (любое количество):")
    for code, component in groups.COMPONENTS.items():
        print(f"   {component.label}: {r['groups'][code]}")
    print("Часто встречаются без разметки комедогенности/раздражения и групп из tag_data.py: "
          + ", ".join(name for name, _ in missing[:15]))
    conn.close()


if __name__ == "__main__":
    main()
