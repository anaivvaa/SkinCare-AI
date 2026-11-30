"""Ручной запуск поиска из терминала (без LLM). Примеры:

    py -m app.try_search --category serum --must ниацинамид
    py -m app.try_search --category serum --avoid-group fragrance --skin oily
    py -m app.try_search --show-all
"""
import argparse

from app.db import get_connection
from app.search import Plan, search_products


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--category")
    ap.add_argument("--must", nargs="*", default=[])
    ap.add_argument("--avoid", nargs="*", default=[], help="ингредиенты, которых не должно быть")
    ap.add_argument("--avoid-group", nargs="*", default=[],
                    help="oil essential_oil fragrance alcohol_denat acid retinoid silicone sulfate")
    ap.add_argument("--skin", nargs="*", default=[], help="oily dry combination sensitive normal")
    ap.add_argument("--max-price", type=float)
    ap.add_argument("--show-all", action="store_true", help="показать все товары с их фактами")
    a = ap.parse_args()

    conn = get_connection()
    plan = Plan(category=a.category, must_have=a.must, avoid_ingredients=a.avoid,
                avoid_groups=a.avoid_group, skin_types=a.skin, max_price=a.max_price, limit=10)
    result = search_products(conn, plan)

    if a.show_all:
        with conn.cursor() as cur:
            cur.execute("SELECT name, category, groups, actives, max_comedogenic, max_irritation "
                        "FROM products ORDER BY id")
            for name, cat, groups, actives, com, irr in cur.fetchall():
                print(f"- {name} [{cat}]\n    группы: {groups}  активы: {actives}  "
                      f"комедогенность≤{com}  раздражение≤{irr}")
        return

    if result["unknown_terms"]:
        print("Не нашла в справочнике:", ", ".join(result["unknown_terms"]), "\n")
    if result["not_excluded"]:
        print("Исключить не удалось:", ", ".join(result["not_excluded"]), "\n")
    if not result["products"]:
        print("Ничего не найдено.")
    for i, p in enumerate(result["products"], 1):
        print(f"{i}. {p['brand']} — {p['name']}  (score {float(p['score']):.1f})")
        for r in p["reasons"]:
            print("     •", r)
    conn.close()


if __name__ == "__main__":
    main()
