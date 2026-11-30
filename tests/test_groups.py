"""Классификация ингредиентов и строгий отбор по тому, что требует клиент."""
import pytest
from helpers import Talk, reset_schema

from app import guard, groups, llm
from app.db import get_connection
from app.search import Plan, search_products
from app.tools import Toolbox
from evals.run import seed
from ingest.categorize import guess_category
from ingest.products import save_product


@pytest.fixture()
def conn():
    reset_schema()
    c = get_connection()
    seed(c)
    yield c
    c.close()


@pytest.mark.parametrize("name,inside,outside", [
    ("Salicylic Acid (2%)", ["acid", "bha"], ["aha"]),
    ("Gluconolactone", ["acid", "pha"], []),
    ("Hyaluronic Acid", ["hyaluronic"], ["acid"]),
    ("Citric Acid", [], ["acid", "aha"]),
    ("Stearic Acid", [], ["acid"]),
    ("Ascorbic Acid", ["vitamin_c", "antioxidant"], ["acid"]),
    ("Lactic Acid/Glycolic Acid Copolymer", [], ["acid", "aha"]),
    ("Retinal (1,000 Ppm)", ["retinoid"], []),
    ("Hydroxypinacolone Retinoate", ["retinoid"], []),
    ("Bakuchiol", [], ["retinoid"]),
    ("Palmitoyl Tripeptide-1", ["peptide"], []),
    ("Hydrolyzed Collagen", [], ["peptide"]),
    ("Ceramide 6 II", ["ceramide"], []),
    ("Phytosphingosine", [], ["ceramide"]),
    ("Madecassoside", ["centella"], ["acid"]),
])
def test_classification(name, inside, outside):
    found = groups.classify(name)
    assert set(inside) <= set(found) and not set(outside) & set(found), found


def test_technical_amounts_do_not_count_as_active():
    q = groups.qualifies
    assert not q("Lactic Acid", None, 20, 12, 25, "Gentle Cream")
    assert q("Lactic Acid", None, 3, 12, 25, "Gentle Cream")
    assert q("Salicylic Acid", None, 20, 12, 25, "BHA Cream")
    assert q("Salicylic Acid", "Salicylic Acid (2%)", 20, 12, 25, "Cream")
    assert q("Azelaic Acid", None, 20, 12, 25, "Cream")


def add(conn, name, category, ingredients):
    save_product(conn, {"brand": "T", "name": name, "category": category,
                        "source_url": f"https://t.test/{name}",
                        "ingredients": [{"position": i, "display_name": x, "inci_name": x}
                                        for i, x in enumerate(ingredients, 1)]})


def test_trace_acid_is_not_offered_but_reported(conn):
    add(conn, "Plain Cream", "moisturizer",
        ["Aqua", "Glycerin", "Squalane", "Cetyl Alcohol", "Phenoxyethanol", "Lactic Acid"])
    found = search_products(conn, Plan(category="moisturizer", must_have_groups=["acid"]))
    assert found["products"] == [] and found["weak_only"] == 1
    # названный ингредиент — это наличие: показываем, но с пометкой
    named = search_products(conn, Plan(category="moisturizer", must_have=["молочная кислота"]))
    assert "вероятно мало" in named["products"][0]["matched"][0]


def test_all_requirements_unless_any_of(conn):
    both = Plan(category="serum", must_have_groups=["retinoid", "vitamin_c"])
    assert search_products(conn, both)["products"] == []
    either = search_products(conn, both.model_copy(update={"any_of": True}))["products"]
    assert {p["name"] for p in either} == {"Retinol Night Serum", "Vitamin C Day Serum"}


def test_group_exclusion_uses_classification_too(conn):
    add(conn, "Tartaric Toner", "toner", ["Aqua", "Tartaric Acid"])
    names = [p["name"] for p in search_products(
        conn, Plan(category="toner", avoid_groups=["acid"]))["products"]]
    assert names == ["Calm Toner"]


def test_discontinued_and_repeated_products(conn):
    for name in ("Peel Liquid", "Peel liquid (Old Version)", "Peel Liquid (Discontinued)"):
        add(conn, name, "mask", ["Aqua", "Mandelic Acid"])
    found = search_products(conn, Plan(category="mask", must_have_groups=["aha"]))
    assert len(found["products"]) == 1 and "Discontinued" not in found["products"][0]["name"]


@pytest.mark.parametrize("question,expected", [
    ("мне нужен крем с кислотами", {"required": ["acid"], "category": "moisturizer"}),
    ("Тоник с AHA кислотами", {"required": ["aha"], "wanted": []}),
    ("Крем с гиалуроновой кислотой", {"required": ["hyaluronic"], "wanted": []}),
    ("Средство с салициловой кислотой", {"required": [], "wanted": ["салициловая кислота"]}),
    ("Сыворотка с янтарной кислотой", {"required": [], "unknown_wanted": ["янтарной кислотой"]}),
    ("Сыворотка с мягкими кислотами", {"required": ["acid"], "unknown_wanted": []}),
    ("Сыворотка с пептидами и ниацинамидом", {"required": ["peptide"], "wanted": ["ниацинамид"]}),
    ("Крем с кислотами или ретинолом", {"required": ["acid"], "wanted": ["ретинол"], "any_of": True}),
    ("Я пользуюсь ретинолом, посоветуйте крем с церамидами", {"required": ["ceramide"], "wanted": []}),
    ("Крем без кислот", {"required": [], "groups": ["acid"]}),
    ("Крем без гиалуроновой кислоты", {"required": [], "groups": ["hyaluronic"]}),
    ("Сыворотка с витамином С", {"required": ["vitamin_c"]}),
    ("Дайте крем с витаминами", {"required": ["vitamins"]}),
])
def test_what_the_client_requires(conn, question, expected):
    said = guard.parse(conn, question)
    assert {k: getattr(said, k) for k in expected} == expected


def ask(conn, *questions):
    dialog = Talk(conn)
    for question in questions:
        answer = dialog(question)
        assert not answer.errors
    return answer


@pytest.fixture()
def no_model(monkeypatch):
    def fail(*args, **kwargs):
        raise llm.LLMError("модель отключена в тесте")

    monkeypatch.setattr(llm, "complete", fail)


def test_cream_with_acids_offers_nothing_without_acids(conn, no_model):
    answer = ask(conn, "мне нужен крем с кислотами")
    assert not answer.cards and "не нашлись" in answer.text


def test_only_confirmed_products_and_follow_ups_keep_the_requirement(conn, no_model):
    answer = ask(conn, "Тоник с кислотами")
    assert answer.names == ["Glycolic Toner"]
    assert any("Glycolic Acid" in line for line in answer.cards[0]["why"])
    assert not ask(conn, "Тоник с кислотами", "а без спирта?").cards
    assert ask(conn, "Тоник с кислотами", "а сыворотку?").names == ["Azelaic Booster"]


def test_how_to_follow_up_does_not_repeat_the_search(conn, no_model):
    answer = ask(conn, "Тоник с кислотами", "а как им пользоваться?")
    assert not answer.cards and answer.of("list")[0]["title"] == "Как использовать Demo Glycolic Toner"
    assert ask(conn, "Тоник с кислотами", "а как насчёт сывороток?").names == ["Azelaic Booster"]


def test_unknown_requirement_gives_no_cards(conn, no_model):
    answer = ask(conn, "Сыворотка с янтарной кислотой")
    assert not answer.cards and "нет в составах" in answer.text


def test_group_question_and_question_about_shown_products(conn, no_model):
    answer = ask(conn, "Что относится к ретиноидам?")
    assert "Retinol" in answer.text and not answer.cards
    answer = ask(conn, "Тоник с кислотами", "а в этом тонике есть пептиды?")
    assert "Пептиды: в списке ингредиентов не найдено." in answer.text


@pytest.mark.parametrize("reply", ['{"intent": "recommend", "products": [], "substances": [], '
                                   '"reference": "none", "category": "serum"}', "мусор"])
def test_model_cannot_drop_or_reverse_the_requirement(conn, monkeypatch, reply):
    monkeypatch.setenv("ROUTER_MODE", "model")
    monkeypatch.setattr(llm, "complete", lambda *args, **kwargs: reply)
    assert ask(conn, "Тоник с кислотами").names == ["Glycolic Toner"]


def test_check_composition(conn):
    ids = [p["id"] for p in search_products(conn, Plan(category="toner"))["products"]]
    result = Toolbox(conn).run("check_composition", {"ids": ids, "groups": ["acid"]})
    assert sorted(bool(p["found"]["кислоты-эксфолианты"]) for p in result.data["products"]) == [False, True]


@pytest.mark.parametrize("name,category", [
    ("Anthelios Age Correct", "sunscreen"), ("AHA 30% + BHA 2% Peeling Solution", "mask"),
    ("Calm Down 4% PHA + BHA Liquid", "toner"), ("Bio-active Ceramide Eye Cream", "moisturizer"),
    ("Peptide Lip Balm", "moisturizer"), ("Gentle Foaming Face Wash", "cleanser"), ("Rich Cream", "moisturizer"),
])
def test_categories(name, category):
    assert guess_category(name) == category
