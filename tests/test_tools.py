"""Инструменты агента на проверочном каталоге."""
import pytest
from helpers import reset_schema

from app import compatibility, profile as profiles
from app.db import get_connection
from app.tools import Toolbox
from evals.run import seed

PID = "test-profile-0000001"


@pytest.fixture(scope="module")
def conn():
    reset_schema()
    c = get_connection()
    seed(c)
    yield c
    c.close()


@pytest.fixture()
def box(conn):
    with conn:
        profiles.delete(conn, PID)
    return Toolbox(conn, PID)


def names(result):
    return [p["name"] for p in result.products]


def pid(conn, name):
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM products WHERE name = %s", (name,))
        return cur.fetchone()[0]


def test_russian_task_words_find_ingredients(box):
    found = box.run("search_knowledge", {"text": "чем увлажнить кожу"}).data["results"]
    assert "Glycerin" in [r["inci"] for r in found]


def test_every_tool_has_handler_and_strict_schema(box):
    for schema, handler in box._handlers.values():
        assert callable(handler) and schema.model_config["extra"] == "forbid" or schema.__name__ == "Plan"


def test_profile_restrictions_cannot_be_dropped_by_the_model(box):
    box.run("update_user_profile", {"add_avoid_groups": ["fragrance"]})
    r = box.run("search_products", {"category": "serum", "avoid_groups": [], "limit": 10})
    assert "Perfumed Glow Serum" not in names(r)
    assert r.data["profile"]["avoid_groups"] == ["fragrance"]


def test_relaxation_never_loosens_the_profile(box):
    box.run("update_user_profile", {"add_avoid_groups": ["retinoid"]})
    r = box.run("search_products", {"category": "serum", "must_have": ["ретинол"]})
    assert r.products == [] and r.data["conflicts"] and r.data["if_relaxed"] == []
    # убрать цену можно предложить, а ретиноид из профиля всё равно не появится
    r = box.run("search_products", {"category": "serum", "max_price": 1})
    offered = [e["name"] for item in r.data["if_relaxed"] for e in item["examples"]]
    assert offered and not any("Retinol" in n for n in offered)


def test_relaxation_keeps_what_the_client_requires(box):
    r = box.run("search_products", {"category": "moisturizer", "must_have_groups": ["retinoid"]})
    assert r.products == []
    assert [i["drop"] for i in r.data["if_relaxed"]] == ["тип средства"]
    assert [e["name"] for e in r.data["if_relaxed"][0]["examples"]] == ["Demo Retinol Night Serum"]


def test_request_values_override_profile_budget_and_skin(box):
    box.run("update_user_profile", {"max_price": 650, "skin_types": ["dry"]})
    assert box.run("search_products", {"category": "serum"}).data["applied_filters"]["max_price"] == 650
    r = box.run("search_products", {"category": "serum", "max_price": 2000, "skin_types": ["oily"]})
    assert r.data["applied_filters"]["max_price"] == 2000
    assert r.data["applied_filters"]["skin_types"] == ["oily"]


def test_form_skin_type_applies_when_model_gives_none(conn):
    r = Toolbox(conn, None, "sensitive").run("search_products", {"category": "toner"})
    assert r.data["applied_filters"]["skin_types"] == ["sensitive"]


def test_profile_update_merge_and_remove_by_synonym(box, conn):
    first = box.run("update_user_profile", {"add_avoid_ingredients": ["Niacinamide", "лунная пыль"],
                                            "skin_types": ["oily"], "max_price": 900})
    assert first.data["not_in_database"] == ["лунная пыль"]
    second = box.run("update_user_profile", {"remove_avoid_ingredients": ["ниацинамид"],
                                             "clear_max_price": True})
    assert second.profile == {"skin_types": ["oily"], "avoid_ingredients": ["лунная пыль"],
                              "avoid_groups": [], "max_price": None}
    assert profiles.load(conn, PID).avoid_ingredients == ["лунная пыль"]
    # неизвестное исключение из профиля честно возвращается при каждом поиске
    assert box.run("search_products", {}).data["not_excluded"] == ["лунная пыль"]


def test_without_profile_id_nothing_is_saved(conn):
    r = Toolbox(conn).run("update_user_profile", {"skin_types": ["dry"]})
    assert r.is_error


@pytest.mark.parametrize("name,args", [
    ("search_products", {"category": "krem"}),
    ("search_products", {"max_price": -1}),
    ("search_products", {"exclude": ["parfum"]}),
    ("compare_products", {"ids": [1]}),
    ("update_user_profile", {"add_avoid_groups": ["gluten"]}),
    ("get_ingredient_info", {}),
    ("drop_database", {}),
])
def test_bad_arguments_are_returned_to_the_model(box, name, args):
    assert box.run(name, args).is_error


def test_database_error_is_contained(box, monkeypatch):
    def broken(_):
        with box.conn.cursor() as cur:
            cur.execute("SELECT * FROM no_such_table")
    schema, _ = box._handlers["get_user_profile"]
    box._handlers["get_user_profile"] = (schema, broken)
    assert box.run("get_user_profile", {}).is_error
    assert not box.run("search_products", {}).is_error  # соединение снова рабочее


def test_compare_reports_unknown_ids(box, conn):
    a, b = pid(conn, "Niacinamide Clear Serum"), pid(conn, "Hyaluron Drops")
    r = box.run("compare_products", {"ids": [a, b, 99999]})
    assert r.data["unknown_ids"] == [99999] and len(r.products) == 2
    assert set(r.data["common_actives"]) == {"Panthenol"}


def test_compatibility_is_symmetric_and_silent_when_unknown(box):
    one = box.run("check_compatibility", {"ingredient_a": "гликолевая кислота", "ingredient_b": "ретинол"})
    two = box.run("check_compatibility", {"ingredient_a": "ретинол", "ingredient_b": "гликолевая кислота"})
    assert one.data["status"] == two.data["status"] == "caution"
    assert one.data["level"] == "irritation"  # риск раздражения, а не запрет
    none = box.run("check_compatibility", {"ingredient_a": "ретинол", "ingredient_b": "лунная пыль"})
    assert none.data["status"] == "unknown_ingredient"
    empty = compatibility.from_ingredient("x", [])
    assert compatibility.check(empty, empty)["level"] == "none"


def test_knowledge_search_by_russian_function_and_name(box):
    found = [r["inci"] for r in box.run("search_knowledge", {"text": "антиоксиданты для кожи"}).data["results"]]
    assert {"Tocopherol", "Ferulic Acid"} <= set(found) and "Glycerin" not in found
    assert box.run("search_knowledge", {"text": "пантенолом"}).data["results"][0]["inci"] == "Panthenol"
    assert box.run("search_knowledge", {"text": "кожа для"}).data["results"] == []
    assert box.run("search_knowledge", {"text": "'; drop table products; --"}).is_error is False
