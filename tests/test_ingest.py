import pytest
from helpers import reset_schema

from app.db import get_connection
from app.search import Plan, search_products
from ingest.migrate_old_knowledge import is_glued, migrate, parse_content
from ingest.parser import parse_html
from ingest.products import read_urls, save_product
from ingest.validate import validate_product

HTML = """
<html><body><h1>C E Ferulic</h1>
<div id="ingredlist-short">
  <span role="listitem"><a href="/ingredients/aqua">Aqua</a></span>
  <span role="listitem"><a href="/ingredients/ascorbic-acid">L-Ascorbic Acid 15%</a></span>
  <span role="listitem">Parfum <button>[more]</button></span>
</div></body></html>
"""


def test_parse_html_strips_concentration_and_ui():
    p = parse_html(HTML, "https://x.test/p/1", "SkinCeuticals", "serum")
    assert p["name"] == "C E Ferulic"
    assert [i["inci_name"] for i in p["ingredients"]] == ["Aqua", "Ascorbic Acid", "Parfum"]
    assert p["ingredients"][1]["display_name"] == "L-Ascorbic Acid 15%"
    assert [i["position"] for i in p["ingredients"]] == [1, 2, 3]
    assert validate_product(p) == []


def test_parser_strips_organic_markers():
    html = '<h1>X</h1><div id="ingredlist"><span role="listitem">Glycerin*</span><span role="listitem">*Sodium Hyaluronate</span></div>'
    p = parse_html(html, "https://x.test/1", "B")
    assert [i["inci_name"] for i in p["ingredients"]] == ["Glycerin", "Sodium Hyaluronate"]
    assert p["ingredients"][0]["display_name"] == "Glycerin*"


def test_canon():
    from app.search import canon
    assert canon("Parfum (Fragrance)") == "parfum"
    assert canon("Laureth-23") == canon("Laureth 23") == "laureth 23"
    assert canon("Glycerin*") == canon("*Glycerin") == "glycerin"
    assert canon("Alcohol Denat.") == "alcohol denat"


def test_validate_catches_glued_ingredients_and_bad_category():
    p = parse_html(HTML, "https://x.test/p/1", "B", "serum")
    p["ingredients"][0]["inci_name"] = "NIACINAMIDE. GLUCONOLACTONE"
    p["category"] = "krem"
    errs = validate_product(p)
    assert any("два ингредиента" in e for e in errs)
    assert any("категория" in e for e in errs)


def test_read_urls_file():
    rows = read_urls()
    assert len(rows) >= 3 and all(url.startswith("https://inkeedecoder.com/products/") for _, _, url in rows)


@pytest.fixture()
def conn():
    reset_schema()
    c = get_connection()
    yield c
    c.close()


def test_save_product_is_idempotent_and_computes_facts(conn):
    product = parse_html(HTML, "https://x.test/p/1", "SkinCeuticals", "serum")
    pid1 = save_product(conn, product)
    pid2 = save_product(conn, product)  # повторный импорт не плодит дубли
    assert pid1 == pid2
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM product_ingredients WHERE product_id=%s", (pid1,))
        assert cur.fetchone()[0] == 3
        cur.execute("SELECT count(*) FROM products")
        assert cur.fetchone()[0] == 1
        # разметим «Parfum» и убедимся, что факты товара пересчитываются
        cur.execute("INSERT INTO ingredient_tags (ingredient_id, groups) "
                    "SELECT id, ARRAY['fragrance'] FROM ingredients WHERE name_norm='parfum'")
        cur.execute("SELECT refresh_product_facts(%s)", (pid1,))
    conn.commit()
    res = search_products(conn, Plan(avoid_groups=["fragrance"]))
    assert res["products"] == []


def test_parse_content_and_glued_filter():
    content = ("Original INCI: Glycerin\n\nMatched ingredient: GLYCERIN\n\n"
               "Cosmetic functions: Humectant, Skin conditioning\n\n"
               "Chemical description: A simple polyol.\n\n"
               "Cosmetic functions do not establish clinical effectiveness or product safety.\n\n"
               "Source: https://cosingchecker.com/x")
    functions, desc = parse_content(content)
    assert functions == ["HUMECTANT", "SKIN CONDITIONING"]
    assert desc == "A simple polyol."
    assert is_glued("NIACINAMIDE. GLUCONOLACTONE")
    assert not is_glued("Niacinamide")


def test_migrate_from_old_db(conn):
    import os
    import psycopg2
    admin = get_connection("postgres")
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("DROP DATABASE IF EXISTS sk_old_test")
        cur.execute("CREATE DATABASE sk_old_test")
    admin.close()
    old = get_connection("sk_old_test")
    with old, old.cursor() as cur:
        cur.execute("CREATE TABLE ingredients (id serial primary key, inci_name text)")
        cur.execute("CREATE TABLE knowledge_chunks (id serial primary key, ingredient_id int, content text)")
        cur.execute("INSERT INTO ingredients (inci_name) VALUES ('Glycerin'),('NIACINAMIDE. GLUCONOLACTONE'),('Aqua')")
        cur.execute("INSERT INTO knowledge_chunks (ingredient_id, content) VALUES "
                    "(1,'Cosmetic functions: Humectant\n\nSource: https://c'),"
                    "(2,'Cosmetic functions: Skin conditioning'),"
                    "(3,'nothing useful here')")
    stats = migrate(old, conn)
    old.close()
    assert stats["saved"] == 1 and stats["skipped_glued"] == ["NIACINAMIDE. GLUCONOLACTONE"]
    assert stats["skipped_empty"] == 1
    with conn.cursor() as cur:
        cur.execute("SELECT functions FROM ingredients WHERE name_norm='glycerin'")
        assert cur.fetchone()[0] == ["HUMECTANT"]


BRAND_HTML = """<h1><a href="/brands/the-inkey-list">The Inkey List</a> Retinol Serum</h1>
<div id="ingredlist"><span role="listitem">Aqua</span></div>"""


def test_brand_and_category_detected_automatically():
    p = parse_html(BRAND_HTML, "https://incidecoder.com/products/x/?utm=1")
    assert p["brand"] == "The Inkey List" and p["name"] == "Retinol Serum"
    assert p["category"] == "serum"
    assert p["source_url"] == "https://inkeedecoder.com/products/x"  # старый домен и параметры убраны


def test_brand_required_when_page_has_none():
    with pytest.raises(ValueError, match="Бренд"):
        parse_html(HTML.replace("SkinCeuticals", ""), "https://x.test/p", None)


def test_guess_category():
    from ingest.categorize import guess_category
    assert guess_category("Daily SPF 50 Sunscreen") == "sunscreen"
    assert guess_category("Gentle Foaming Cleanser") == "cleanser"
    assert guess_category("Hydrating Gel Cream") == "moisturizer"
    assert guess_category("Mystery Thing") == "other"


def test_read_urls_accepts_bare_links_and_pipe_format(tmp_path):
    f = tmp_path / "u.txt"
    f.write_text("# c\nhttps://incidecoder.com/products/a\nBrand | serum | https://inkeedecoder.com/products/b\n"
                 "https://inkeedecoder.com/products/a/\n", encoding="utf-8")
    rows = read_urls(f)
    assert rows == [(None, None, "https://inkeedecoder.com/products/a"),
                    ("Brand", "serum", "https://inkeedecoder.com/products/b")]


def test_discover_extracts_only_product_links():
    from ingest.discover import extract_product_links
    html = """<a href="/products/a">A</a><a href="/products/a?x=1">A again</a>
    <a href="https://incidecoder.com/products/b">B</a><a href="/brands/x">brand</a>
    <a href="/ingredients/water">w</a><a href="https://other.com/products/c">c</a>"""
    assert extract_product_links(html, "https://inkeedecoder.com/brands/x") == [
        "https://inkeedecoder.com/products/a", "https://inkeedecoder.com/products/b"]
