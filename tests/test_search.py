"""Тесты поиска на реальном PostgreSQL (тестовая база, см. conftest.py)."""
import pytest
from helpers import reset_schema

from app.db import get_connection
from app.search import Plan, norm, search_products


@pytest.fixture(scope="module")
def conn():
    reset_schema()
    c = get_connection()
    seed(c)
    yield c
    c.close()


def seed(c):
    with c, c.cursor() as cur:
        def ing(name, groups=(), com=0, irr=0, active=False, alias=None):
            cur.execute("INSERT INTO ingredients (inci_name, name_norm) VALUES (%s,%s) RETURNING id",
                        (name, norm(name)))
            i = cur.fetchone()[0]
            cur.execute("INSERT INTO ingredient_tags (ingredient_id, groups, comedogenic, irritation, is_active)"
                        " VALUES (%s,%s,%s,%s,%s)", (i, list(groups), com, irr, active))
            if alias:
                cur.execute("INSERT INTO ingredient_aliases VALUES (%s,%s)", (norm(alias), i))
            return i

        water = ing("Aqua")
        niac = ing("Niacinamide", active=True, alias="ниацинамид")
        panth = ing("Panthenol", active=True, alias="пантенол", irr=0)
        parf = ing("Parfum", ["fragrance"], irr=3)
        coco = ing("Cocos Nucifera Oil", ["oil"], com=4)

        cur.execute("INSERT INTO brands (name, name_norm) VALUES ('B','b') RETURNING id")
        b = cur.fetchone()[0]

        def product(name, cat, ings, price):
            cur.execute("INSERT INTO products (brand_id,name,category,source_url,price) "
                        "VALUES (%s,%s,%s,%s,%s) RETURNING id", (b, name, cat, "u/" + name, price))
            pid = cur.fetchone()[0]
            for pos, i in enumerate(ings, 1):
                cur.execute("INSERT INTO product_ingredients VALUES (%s,%s,%s,NULL)", (pid, pos, i))
            cur.execute("SELECT refresh_product_facts(%s)", (pid,))

        product("clean-gel", "moisturizer", [water, niac, panth], 10)
        product("perfumed", "moisturizer", [water, niac, parf], 12)
        product("oily-rich", "moisturizer", [water, coco, niac], 30)
        product("serum", "serum", [water, niac], 20)


def names(result):
    return [p["name"] for p in result["products"]]


def test_exclude_fragrance_group(conn):
    r = search_products(conn, Plan(category="moisturizer", avoid_groups=["fragrance"]))
    assert "perfumed" not in names(r)
    assert {"clean-gel", "oily-rich"} <= set(names(r))


def test_must_have_russian_alias_requires_all(conn):
    r = search_products(conn, Plan(must_have=["ниацинамид", "пантенол"]))
    assert names(r) == ["clean-gel"]


def test_oily_skin_never_offers_oils(conn):
    r = search_products(conn, Plan(category="moisturizer", must_have=["niacinamide"],
                                   skin_types=["oily"]))
    assert "oily-rich" not in names(r) and "clean-gel" in names(r)


def test_max_price_and_category(conn):
    r = search_products(conn, Plan(category="moisturizer", max_price=15))
    assert set(names(r)) == {"clean-gel", "perfumed"}


def test_unknown_terms_are_reported_not_ignored(conn):
    r = search_products(conn, Plan(must_have=["бакучиол"]))
    assert r["unknown_terms"] == ["бакучиол"]
    assert names(r) == []  # требуемое не подтверждено ни у одного товара — никого не предлагаем
    either = search_products(conn, Plan(must_have=["бакучиол", "ниацинамид"], any_of=True))
    assert names(either)  # «или»: хватает второго


def test_any_spelling_variant_satisfies_must_have_and_is_excluded(conn):
    """Один алиас -> два INCI: нужен любой из них, а исключаются оба."""
    with conn, conn.cursor() as cur:
        cur.execute("INSERT INTO ingredients (inci_name, name_norm) VALUES ('Water','water') RETURNING id")
        cur.execute("INSERT INTO ingredient_aliases SELECT 'вода', id FROM ingredients "
                    "WHERE name_norm IN ('aqua','water')")
    assert len(names(search_products(conn, Plan(must_have=["вода"])))) == 4
    assert names(search_products(conn, Plan(avoid_ingredients=["вода"]))) == []


def test_avoid_matches_spelling_variants_of_inci(conn):
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE ingredients SET inci_name='Parfum (Fragrance)', name_norm='parfum (fragrance)' "
                    "WHERE name_norm='parfum'")
    assert "perfumed" not in names(search_products(conn, Plan(avoid_ingredients=["Parfum"])))


def test_unknown_avoid_term_is_reported_separately(conn):
    r = search_products(conn, Plan(must_have=["бакучиол"], avoid_ingredients=["лунная пыль"]))
    assert r["not_excluded"] == ["лунная пыль"]
    assert r["unknown_terms"] == ["бакучиол", "лунная пыль"]
