"""Классификация, нормализация, дубликаты, импорт брендов."""
import json

import pytest
from helpers import reset_schema

from app.db import get_connection
from app.search import Plan, search_products
from ingest import audit, brands
from ingest.apply_tags import family
from ingest.categorize import check_answer, classify
from ingest.normalize import brand_key, brand_name, clean_name
from ingest.parser import parse_html
from ingest.products import save_product

CREAM = ["Water", "C15-19 Alkane", "Glycerin", "Caprylic/Capric Triglyceride", "Isosorbide Dicaprylate",
         "Hydroxyethyl Acrylate/Sodium Acryloyldimethyl Taurate Copolymer", "Ectoin"]
RICH = ["Water", "Squalane", "Glycerin", "Dicaprylyl Carbonate", "Polyglyceryl-3 Methylglucose Distearate",
        "Cetearyl Alcohol", "Ceramide NG"]
JELLY = ["Aqua (Water)", "PEG-6 Caprylic/Capric Glycerides", "Propanediol", "Methyl Gluceth-20", "Poloxamer 184"]
BALM = ["Ethylhexyl Palmitate", "Oleyl Erucate", "Olive Oil PEG-7 Esters", "PEG-20 Glyceryl Triisostearate"]


@pytest.mark.parametrize("name,inci,category", [
    ("Hydration Station", CREAM, "moisturizer"), ("Happier Barrier", RICH, "moisturizer"),
    ("Jelly Joker", JELLY, "cleanser"), ("Mighty Melt", BALM, "cleanser"),
    ("100% Plant-Derived Squalane", ["Squalane"], "other"),
    ("Aall Clear", ["Water", "Azelaic Acid", "Propanediol"], "serum"),
    ("Daily Shield", ["Water", "Octocrylene", "Homosalate", "Glycerin"], "sunscreen"),
])
def test_classify_by_composition(name, inci, category):
    assert classify(name, inci).category == category


@pytest.mark.parametrize("name,area", [
    ("Retinol Eye Cream", "eyes"), ("Peptide Lip Balm", "lips"), ("Anti-dandruff Shampoo", "hair"),
    ("AC Collection Acne Patch", "spot"), ("Ultimate Spot Cream", "spot"), ("Dark Spot Serum", "face"),
    ("Blemish Spot Clearing Serum", "face"), ("Shea Butter Body Lotion", "body"),
    ("Face & Body Sunscreen SPF 50", "face"), ("Hydrating Cream", "face"), ("Vitamin C Eye Patch", "eyes"),
])
def test_area(name, area):
    assert classify(name).area == area


def test_description_decides_unclear_name():
    guess = classify("Cloud Nine", ["Water"], "Cloud Nine is a lightweight gel cleanser for daily use.")
    assert (guess.category, guess.source) == ("cleanser", "description")


def test_model_answer_is_validated():
    good = json.dumps({"category": "moisturizer", "confidence": "high"})
    assert check_answer(good, RICH) == "moisturizer"
    assert check_answer(good, ["Water", "Sodium Laureth Sulfate", "Coco-Betaine"]) is None  # противоречит составу
    assert check_answer(json.dumps({"category": "cleanser", "confidence": "high"}), RICH) is None
    assert check_answer(json.dumps({"category": "sunscreen", "confidence": "high"}), RICH) is None
    assert check_answer(json.dumps({"category": "serum", "confidence": "low"}), RICH) is None
    assert check_answer("мусор", RICH) is None


def test_normalization():
    assert brand_key("Inkey list") == brand_key("The Inkey List")
    assert brand_name("la roche posay") == "La Roche-Posay"
    assert clean_name("cosrx  oat  moisturing cream spf50", "COSRX") == "Oat Moisturizing Cream SPF 50"
    assert clean_name("Oat In Claming Gel Cream") == "Oat In Calming Gel Cream"
    assert clean_name("Alpha Arbutin 2 % + Ha") == "Alpha Arbutin 2% + HA"


def test_families_do_not_invent():
    assert family("Cetearyl Alcohol") == (["EMOLLIENT", "VISCOSITY CONTROLLING"], True)
    assert family("Camellia Sinensis Leaf Extract") == (["SKIN CONDITIONING"], False)
    assert family("Retinyl Palmitate") == ([], False)
    assert family("Totally Unknown Thing") == ([], False)


@pytest.fixture()
def conn():
    reset_schema()
    c = get_connection()
    yield c
    c.close()


def item(url, name, inci, brand="Inkey list", category=None):
    guess = classify(name, inci)
    return {"brand": brand, "name": name, "category": category or "other", "area": "face",
            "source_url": f"https://x.test/{url}",
            "ingredients": [{"position": n, "display_name": i, "inci_name": i} for n, i in enumerate(inci, 1)],
            "category_source": "manual" if category else guess.source}


def rows(conn, sql="SELECT name, category, area, discontinued, duplicate_of IS NOT NULL FROM products ORDER BY id"):
    with conn.cursor() as cur:
        cur.execute(sql)
        found = cur.fetchall()
    conn.commit()
    return found


def test_audit_preview_apply_restore(conn, tmp_path):
    save_product(conn, item("a", "Happier Barrier", RICH))
    save_product(conn, item("b", "happier barrier", RICH, "The Inkey List"))            # копия
    save_product(conn, item("c", "Happier Barrier", RICH + ["Urea"], "The Inkey List"))  # другая формула
    save_product(conn, item("d", "Old Cream (Discontinued)", RICH))
    save_product(conn, item("e", "Body Lotion", RICH))
    before = rows(conn)
    assert audit.preview(audit.plan(conn))["types"] and rows(conn) == before  # просмотр ничего не меняет
    done = audit.fix(conn, tmp_path)
    assert [r[1:] for r in rows(conn)] == [
        ("moisturizer", "face", False, False), ("moisturizer", "face", False, True),
        ("moisturizer", "face", False, False), ("moisturizer", "face", True, False),
        ("moisturizer", "body", False, False)]
    assert len(rows(conn, "SELECT DISTINCT brand_id FROM products")) == 1
    again = audit.fix(conn, tmp_path)
    assert not any(again[k] for k in ("categories", "names", "duplicates", "tagged")) and again["backup"] is None
    found = search_products(conn, Plan(category="moisturizer"))
    assert found["found_total"] == 1  # без копии, снятого и средства для тела; формулы под одним именем
    audit.restore(conn, done["backup"])
    assert [r[:3] for r in rows(conn)] == [r[:3] for r in before]


def test_manual_category_is_kept(conn, tmp_path):
    save_product(conn, item("a", "Happier Barrier", RICH, category="serum"))
    audit.fix(conn, tmp_path)
    assert rows(conn)[0][1] == "serum"


def test_same_ingredient_in_other_spelling_is_reused(conn):
    save_product(conn, item("a", "A Cream", ["Water", "Glycerin"]))
    save_product(conn, item("b", "B Cream", ["Aqua (Water)", "Glycerin*"]))
    assert rows(conn, "SELECT count(*) FROM ingredients")[0][0] == 2


PAGE = """<h1><a href="/brands/x">CeraVe</a> {name}</h1>
<span id="product-details">This is a gentle foaming cleanser. [more]</span>
<div id="ingredlist-short"><span role="listitem"><a href="/ingredients/glycerin">Glycerin</a></span></div>
<table><tr><td><a href="/ingredients/glycerin">Glycerin</a></td>
<td><a href="/ingredient-functions/humectant">moisturizer/humectant</a></td></tr></table>"""


def test_parser_reads_description_and_functions(conn):
    product = parse_html(PAGE.format(name="Daily Thing"), "https://inkeedecoder.com/products/t")
    assert product["category"] == "cleanser" and product["category_source"] == "description"
    save_product(conn, product)
    assert rows(conn, "SELECT functions, functions_source FROM ingredients") == [
        (["MOISTURIZER/HUMECTANT"], "inkeedecoder")]


def test_brand_import_pages_errors_and_rerun(conn, tmp_path):
    site = "https://inkeedecoder.com"
    pages = {
        f"{site}/brands/cerave": '<a href="/products/one">1</a><a href="/products/bad">x</a>'
                                 '<a href="/products/some-shampoo">s</a><a href="?offset=1">Next page &gt;&gt;</a>',
        f"{site}/brands/cerave?offset=1": '<a href="/products/two">2</a><a href="/products/later">l</a>',
        f"{site}/products/one": PAGE.format(name="One Cream"),
        f"{site}/products/two": PAGE.format(name="Two Cream"),
        f"{site}/products/bad": "<p>пусто</p>",
    }
    asked = []

    def load(url):
        asked.append(url)
        if url not in pages:
            raise brands.Transient("HTTP 503")
        return pages[url]

    state = tmp_path / "state.json"
    first = brands.run(conn, ["cerave"], load=load, state_file=state, pause=0)
    assert (first["imported"], first["failed"], first["later"]) == (2, 1, 1)
    assert f"{site}/products/some-shampoo" not in asked
    asked.clear()
    second = brands.run(conn, ["cerave"], load=load, state_file=state, pause=0)
    assert (second["imported"], second["failed"], second["later"]) == (0, 0, 1)
    assert f"{site}/products/one" not in asked and f"{site}/products/bad" not in asked
    assert len(rows(conn)) == 2


def test_fetch_retries_only_temporary_errors():
    class Reply:
        def __init__(self, code):
            self.status_code, self.text, self.headers = code, "ok", {}

    answers = [Reply(503), Reply(200)]
    assert brands.fetch("u", get=lambda *a, **k: answers.pop(0), sleep=lambda s: None) == "ok"
    calls = []
    with pytest.raises(brands.Permanent):
        brands.fetch("u", get=lambda *a, **k: calls.append(1) or Reply(404), sleep=lambda s: None)
    assert len(calls) == 1


def test_same_product_under_two_names_is_one_recommendation():
    def row(i, name, inci, area="face"):
        return {"id": i, "brand": "Geek", "name": name, "inci": inci, "area": area, "discontinued": False}

    base = ["Aqua", "Propanediol", "Glycerin", "Panthenol", "Allantoin", "Xylitol", "Poloxamer 184",
            "Citric Acid", "Phenoxyethanol", "Ethylhexylglycerin"]
    rows = [row(1, "Jelly Joker", [*base, "Glucose"]), row(2, "Jelly Joker Low pH Gentle Cleanser", base),
            row(3, "A-Game 5 0.05% Serum", base), row(4, "A-Game 10 0.1% Serum", base),
            row(5, "Calm", base), row(6, "Calm Retinal 1% Cream", [*base, "Retinal"]),
            row(7, "Calm Body", base, area="body"), row(8, "Jelly Joker", ["Aqua", "Retinol"])]
    assert audit.duplicates(rows) == {1: 2}
