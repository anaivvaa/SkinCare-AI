"""Консультант по типам кожи: отбор по составу, объяснения и понимание вопросов (без модели)."""
import pytest
from helpers import Talk, reset_schema

from app import guard, groups, llm, skin
from app.db import get_connection
from app.search import Plan, search_products
from evals.run import seed


@pytest.fixture(scope="module")
def conn():
    reset_schema()
    c = get_connection()
    seed(c)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def fail(*args, **kwargs):
        raise llm.LLMError("модель отключена в тесте")
    monkeypatch.setattr(llm, "complete", fail)


def talk(conn, *questions, skin_type=None):
    """Разговор; возвращает (ответ на последний вопрос, память диалога)."""
    dialog = Talk(conn, skin_type=skin_type)
    for q in questions:
        answer = dialog(q)
        assert not answer.errors
    return answer, dialog.state


@pytest.mark.parametrize("name", [
    "Salvia Hispanica Seed Oil.", "Pinus Sibirica Seed Oil", "Mineral Oil (Paraffinum Liquidum)",
    "Canola /​ Canola Oil /​ Huile De Colza", "Butyrospermum Parkii (Shea) Butter"])
def test_oils_are_recognised_by_name(name):
    assert "oil" in groups.classify(name)


@pytest.mark.parametrize("name", [
    "PEG-40 Hydrogenated Castor Oil", "Olive Oil PEG-7 Esters", "Castor Oil/IPDI Copolymer",
    "Butyrospermum Parkii (Shea) Butter Extract", "Squalane", "Cetearyl Alcohol", "Melaleuca Alternifolia Leaf Oil"])
def test_look_alikes_are_not_oils(name):
    assert "oil" not in groups.classify(name)


@pytest.mark.parametrize("name,trait", [
    ("Melaleuca Alternifolia (Tea Tree) Leaf Oil", "essential_oil"), ("Ethylhexyl Palmitate", "comedogenic"),
    ("Isopropyl Myristate", "comedogenic"), ("Petrolatum", "occlusive"), ("Alcohol Denat.", "alcohol_denat"),
    ("Parfum/Fragrance", "fragrance"), ("Stearalkonium Bentonite", None), ("Cetyl Alcohol", None)])
def test_traits(name, trait):
    found = skin.traits(name)
    assert trait in found if trait else not found & {"clay", "alcohol_denat", "oil"}


@pytest.mark.parametrize("skin_types,concerns", [
    (["oily"], []), (["dry"], []), (["combination"], []), (["sensitive"], []), (["oily"], ["acne"]),
    ([], ["redness"]), ([], ["pigmentation"])])
def test_nothing_forbidden_is_ever_offered(conn, skin_types, concerns):
    rules = skin.rules(skin_types, concerns)
    for category in (None, "cleanser", "toner", "serum", "moisturizer", "sunscreen", "mask"):
        found = search_products(conn, Plan(category=category, skin_types=skin_types,
                                           concerns=concerns, limit=10))
        for p in found["products"]:
            with conn.cursor() as cur:
                cur.execute("SELECT i.inci_name FROM product_ingredients pi JOIN ingredients i "
                            "ON i.id = pi.ingredient_id WHERE pi.product_id = %s", (p["id"],))
                traits = set().union(*(skin.traits(r[0]) for r in cur.fetchall()))
            assert not traits & rules.avoid.keys(), (p["name"], traits & rules.avoid.keys())


@pytest.mark.parametrize("question,skin_types,concerns", [
    ("крем для жирной кожи", ["oily"], []),
    ("для жирной", ["oily"], []),
    ("у меня жирный блеск и расширенные поры", ["oily"], ["pores"]),
    ("крем с жирными кислотами", [], []),
    ("нежирный крем", [], []),
    ("сухая и чувствительная", ["dry", "sensitive"], []),
    ("что-нибудь от прыщей и постакне", [], ["acne", "pigmentation"]),
    ("крем без комедогенных компонентов", [], []),
    ("отшелушивающий тоник", [], []),
    ("жирная т-зона и сухие щеки", ["combination"], []),
])
def test_skin_words(conn, question, skin_types, concerns):
    said = guard.parse(conn, question)
    assert (said.skin, said.concerns, said.unrecognized) == (skin_types, concerns, [])


def test_non_comedogenic_is_a_strict_requirement(conn):
    assert guard.parse(conn, "крем без комедогенных компонентов").strict == ["comedogenic"]


def test_oily_skin_oils_are_judged_in_the_whole_formula(conn):
    answer, _ = talk(conn, "Посоветуйте крем для жирной кожи")
    # масло само по себе не запрет, но такие средства не идут впереди подходящих
    assert answer.names[0] == "Silky Gel Cream" and "уменьшает жирный блеск" in answer.text
    answer, _ = talk(conn, "крем для жирной кожи без масел")
    assert answer.names and not {"Coconut Rich Cream", "Lavender Night Cream"} & set(answer.names)


def test_skin_is_remembered_in_follow_ups(conn):
    answer, state = talk(conn, "крем для жирной кожи", "а сыворотку?")
    assert {c["category"] for c in answer.cards} == {"serum"} and state["skin_types"] == ["oily"]
    answer, state = talk(conn, "крем для сухой кожи", "а для жирной?")
    assert answer.cards and state["skin_types"] == ["oily"]


def test_form_skin_type_is_enough(conn):
    answer, state = talk(conn, "посоветуйте крем", skin_type="oily")
    assert answer.names and state["skin_types"] == ["oily"] and "жирной" in answer.text


def test_routine_by_steps(conn):
    answer, _ = talk(conn, "Подберите уход для жирной кожи")
    slots = answer.of("routine")[0]["slots"]
    assert [s["title"] for s in slots] == ["Утро", "Вечер"]
    assert [x["step"] for x in slots[0]["steps"]] == ["Очищение", "Сыворотка", "Крем", "SPF"]
    am = " ".join(x["name"] for x in slots[0]["steps"])
    assert "Retinol" not in am and "Glycolic" not in am


def test_routine_asks_for_skin_type_and_continues(conn):
    answer, _ = talk(conn, "Подберите мне уход")
    assert "тип кожи" in answer.text and answer.of("choices") and not answer.of("routine")
    answer, _ = talk(conn, "Подберите мне уход", "жирная кожа")
    assert answer.of("routine")


@pytest.mark.parametrize("question,level", [
    ("Можно ли кокосовое масло при жирной коже?", "irritation"),
    ("Подойдет ли ниацинамид для жирной кожи?", "ok"),
    ("Подходит ли спирт для сухой кожи?", "evidence")])
def test_ingredient_verdicts(conn, question, level):
    answer, _ = talk(conn, question)
    assert [b["level"] for b in answer.of("verdict")] == [level]


def test_advice_lists_what_to_avoid(conn):
    answer, _ = talk(conn, "Какие ингредиенты нужны для жирной кожи?")
    assert {"Что помогает", "Лучше избегать"} <= {b["title"] for b in answer.of("list")}


def test_verdict_about_shown_product(conn):
    answer, state = talk(conn, "крем для сухой кожи", "а первый подойдет для чувствительной кожи?")
    assert answer.of("verdict") and not answer.cards and state["skin_types"] == ["dry", "sensitive"]


def test_explicitly_requested_oil_is_offered(conn):
    answer, _ = talk(conn, "крем с кокосовым маслом для жирной кожи")
    assert answer.names == ["Coconut Rich Cream"]


def test_pregnancy_excludes_retinoids(conn):
    answer, state = talk(conn, "я беременна, сыворотку для жирной кожи")
    assert state["pregnant"] and answer.names and "Retinol Night Serum" not in answer.names
    answer, _ = talk(conn, "я беременна, сыворотку для жирной кожи", "сыворотку с ретинолом")
    assert not answer.cards


@pytest.mark.parametrize("turns", [
    ("у меня жирная кожа", "а масла можно?"),
    ("жирная кожа", "масла можно?"),
    ("а масла можно при жирной коже?",),
])
def test_can_i_questions_get_a_verdict(conn, turns):
    answer, _ = talk(conn, *turns)
    assert [b["level"] for b in answer.of("verdict")] == ["irritation"] and not answer.cards


def test_follow_ups_change_only_what_is_named(conn):
    answer, state = talk(conn, "крем для жирной кожи", "для сухой кожи")
    assert state["skin_types"] == ["dry"] and state["search"]["category"] == "moisturizer"
    answer, state = talk(conn, "крем для жирной кожи", "а можно с ретинолом?")
    assert answer.of("verdict") and not answer.cards  # это вопрос о сочетании, а не новый подбор


@pytest.mark.parametrize("name,rejected", [("Day Lotion SPF 15", True), ("Sun Fluid SPF50+", False)])
def test_weak_sunscreen_is_not_offered(name, rejected):
    fit = skin.assess(skin.rules(["oily"]), "sunscreen", name, [(1, "Niacinamide", None)])
    assert ("low_spf" in fit.rejected) is rejected
