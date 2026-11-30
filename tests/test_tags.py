import pytest
from helpers import reset_schema

from app.db import get_connection
from app.search import Plan, search_products
from ingest.apply_tags import apply, coverage
from ingest.parser import parse_html
from ingest.products import save_product
from ingest.tag_data import TAGS

HTML = """<h1>Test Serum</h1><div id="ingredlist"><span role="listitem">Aqua</span>
<span role="listitem">Niacinamide</span><span role="listitem">Parfum</span>
<span role="listitem">Mystery Extract</span></div>"""
HTML2 = """<h1>Clean Serum</h1><div id="ingredlist"><span role="listitem">Aqua/Water</span>
<span role="listitem">Niacinamide</span><span role="listitem">Dimethicone</span></div>"""


@pytest.fixture()
def conn():
    reset_schema()
    c = get_connection()
    save_product(c, parse_html(HTML, "https://x.test/1", "B", "serum"))
    save_product(c, parse_html(HTML2, "https://x.test/2", "B", "serum"))
    yield c
    c.close()


def test_tag_data_is_well_formed():
    allowed = {"oil", "essential_oil", "fragrance", "alcohol_denat", "acid", "retinoid", "silicone", "sulfate"}
    seen = {}
    for names, ru, groups, com, irr, active in TAGS:
        assert set(groups) <= allowed, names
        assert 0 <= com <= 5 and 0 <= irr <= 5, names
        for n in names:
            assert n.lower() not in seen, f"дубль {n}"
            seen[n.lower()] = True


def test_apply_tags_and_search_by_russian_name(conn):
    stats = apply(conn)
    assert stats["tagged"] >= 5
    res = search_products(conn, Plan(must_have=["ниацинамид"], avoid_groups=["fragrance"]))
    assert [p["name"] for p in res["products"]] == ["Clean Serum"]
    # «вода» ведёт на оба варианта INCI-названия воды
    res = search_products(conn, Plan(must_have=["вода"]))
    assert len(res["products"]) == 2


def test_name_variants_are_matched(conn):
    html = """<h1>V</h1><div id="ingredlist"><span role="listitem">Glycerin*</span>
    <span role="listitem">Parfum (Fragrance)</span><span role="listitem">Laureth 23</span>
    <span role="listitem">Acrylates/C10‑30 Alkyl Acrylate Crosspolymer</span></div>"""
    save_product(conn, parse_html(html, "https://x.test/3", "B", "serum"))
    apply(conn)
    _, missing = coverage(conn)
    assert [m[0] for m in missing] == ["Mystery Extract"]
    with conn.cursor() as cur:
        cur.execute("SELECT groups FROM products WHERE name='V'")
        assert cur.fetchone()[0] == ["fragrance"]


def test_ingredient_absent_from_catalog_is_known_after_apply(conn):
    apply(conn)
    res = search_products(conn, Plan(must_have=["ретинол"]))
    assert res["unknown_terms"] == [] and res["products"] == []  # знаем ингредиент, товара с ним нет


def test_no_false_guarantee_when_composition_not_fully_tagged(conn):
    apply(conn)
    res = search_products(conn, Plan(avoid_groups=["fragrance"]))
    by_name = {p["name"]: p for p in res["products"]}
    assert "Test Serum" not in by_name                       # у него есть Parfum
    reasons = " ".join(by_name["Clean Serum"]["reasons"])
    assert "нет групп" in reasons and "не размечены" not in reasons   # там всё размечено

    html = """<h1>Unsure</h1><div id="ingredlist"><span role="listitem">Aqua</span>
    <span role="listitem">Totally Unknown Thing</span></div>"""
    save_product(conn, parse_html(html, "https://x.test/9", "B", "serum"))
    apply(conn)
    res = search_products(conn, Plan(avoid_groups=["fragrance"]))
    unsure = next(p for p in res["products"] if p["name"] == "Unsure")
    assert "не размечены" in " ".join(unsure["reasons"])
    assert unsure["score"] < next(p for p in res["products"] if p["name"] == "Clean Serum")["score"]


def test_reviewed_tags_are_not_overwritten(conn):
    apply(conn)
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE ingredient_tags SET irritation = 5, reviewed = true "
                    "WHERE ingredient_id = (SELECT id FROM ingredients WHERE name_norm='niacinamide')")
    apply(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT irritation FROM ingredient_tags WHERE ingredient_id = "
                    "(SELECT id FROM ingredients WHERE name_norm='niacinamide')")
        assert cur.fetchone()[0] == 5


def test_coverage_reports_untagged(conn):
    apply(conn)
    per_product, missing = coverage(conn)
    assert dict((n, (t, tot)) for n, t, tot in per_product)["Test Serum"] == (3, 4)
    assert [m[0] for m in missing] == ["Mystery Extract"]


def test_invisible_characters_and_slash_translations_do_not_bypass_filters(conn):
    """Так названия выглядят на сайте-источнике: после «/» стоит пробел нулевой ширины."""
    z = "\u200b"
    html = f"""<h1>Hidden</h1><div id="ingredlist"><span role="listitem">Aqua/{z}Water/{z}Eau</span>
    <span role="listitem">Parfum/{z}Fragrance</span>
    <span role="listitem">Caprylic/{z}Capric Triglyceride</span></div>"""
    parsed = parse_html(html, "https://x.test/8", "B", "serum")
    assert not any(z in i["inci_name"] for i in parsed["ingredients"])
    # состав, сохранённый до исправления парсера: символ остался в базе
    for item, raw in zip(parsed["ingredients"], ["Aqua", "Parfum", "Caprylic"]):
        item["inci_name"] = item["inci_name"].replace("/", "/" + z)
    save_product(conn, parsed)
    apply(conn)
    _, missing = coverage(conn)
    assert [m[0] for m in missing] == ["Mystery Extract"]
    for plan in (Plan(avoid_groups=["fragrance"]), Plan(avoid_ingredients=["Parfum"]),
                 Plan(avoid_ingredients=["отдушка"])):
        assert "Hidden" not in [p["name"] for p in search_products(conn, plan)["products"]]


def test_concentration_and_codes_in_brackets(conn):
    html = """<h1>Brackets</h1><div id="ingredlist"><span role="listitem">Panthenol (3,000 ppm)</span>
    <span role="listitem">Niacinamide(5%)</span>
    <span role="listitem">Parfum/Fragrance (F.I.L. C262252/1)</span></div>"""
    parsed = parse_html(html, "https://x.test/7", "B", "serum")
    assert [i["inci_name"] for i in parsed["ingredients"][:2]] == ["Panthenol", "Niacinamide"]
    save_product(conn, parsed)
    apply(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT groups FROM products WHERE name='Brackets'")
        assert cur.fetchone()[0] == ["fragrance"]
