"""Повторяемость рекомендаций: пять по умолчанию, «ещё» без повторов, разные бренды, замена шага ухода."""
import pytest
from helpers import Talk, reset_schema

from app import guard, llm
from app.db import get_connection
from app.search import Plan, diversify, search_products
from ingest.apply_tags import apply
from ingest.products import save_product

BRANDS = ("Alpha", "Alpha", "Alpha", "Alpha", "Beta", "Beta", "Beta", "Gamma", "Gamma", "Delta", "Delta", "Omega")
EXTRA = ("Panthenol", "Ceramide NP", "Allantoin", "Betaine", "Sodium Hyaluronate", "Urea")


def add(conn, brand: str, name: str, category: str, ingredients: list[str]) -> None:
    save_product(conn, {"brand": brand, "name": name, "category": category,
                        "source_url": f"https://t.test/{brand}-{name}".replace(" ", "-"),
                        "ingredients": [{"position": i, "display_name": x, "inci_name": x}
                                        for i, x in enumerate(ingredients, 1)]})


@pytest.fixture(scope="module")
def conn():
    reset_schema()
    c = get_connection()
    for n, brand in enumerate(BRANDS):
        add(c, brand, f"Cream {n}", "moisturizer",
            ["Aqua", "Glycerin", "Squalane", EXTRA[n % 6], *(["Parfum"] if n in (3, 8) else [])])
    for n, brand in enumerate(("Alpha", "Beta", "Gamma")):
        add(c, brand, f"Foam {n}", "cleanser", ["Aqua", "Sodium Cocoyl Glycinate", "Glycerin", EXTRA[n]])
        add(c, brand, f"Serum {n}", "serum", ["Aqua", "Niacinamide", "Glycerin", EXTRA[n]])
        add(c, brand, f"Sun {n} SPF 50", "sunscreen",
            ["Aqua", "Ethylhexyl Methoxycinnamate", "Zinc Oxide", "Glycerin", EXTRA[n]])
    apply(c)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.delenv("ROUTER_MODE", raising=False)

    def unavailable(*args, **kwargs):
        raise llm.LLMError("модель отключена в тесте")

    monkeypatch.setattr(llm, "complete", unavailable)


@pytest.fixture()
def talk(conn):
    return Talk(conn)


def ids(answer) -> list[int]:
    return [c["id"] for c in answer.cards]


def sends(answer) -> list[str]:
    return [o["send"] for b in answer.of("choices") for o in b["options"]]


def test_excluded_products_are_removed_before_the_limit(conn):
    first = search_products(conn, Plan(category="moisturizer", limit=3))
    shown = [p["id"] for p in first["products"]]
    second = search_products(conn, Plan(category="moisturizer", limit=3, exclude_ids=shown))
    assert len(second["products"]) == 3 and not set(shown) & {p["id"] for p in second["products"]}
    assert first["matched_total"] == second["matched_total"] == 12 and second["found_total"] == 9


def test_more_pages_never_repeat_until_exhausted(talk):
    first = talk("подбери крем")
    assert len(first.cards) == 5 and "ещё варианты" in sends(first)
    second, third = talk("ещё варианты"), talk("ещё")
    pages = ids(first) + ids(second) + ids(third)
    assert len(second.cards) == 5 and len(third.cards) == 2 and len(set(pages)) == len(pages) == 12
    last = talk("ещё варианты")
    assert not last.cards and "уже показал" in last.text


def test_brands_are_varied_without_randomness(conn, talk):
    first = talk("крем для сухой кожи")
    assert len({c["brand"] for c in first.cards}) >= 4
    assert ids(Talk(conn)("крем для сухой кожи")) == ids(first)


def test_diversity_does_not_lift_weak_products():
    rows = [{"id": 1, "brand": "A", "score": 20}, {"id": 2, "brand": "A", "score": 19},
            {"id": 3, "brand": "B", "score": 18}, {"id": 4, "brand": "C", "score": 5}]
    assert [r["id"] for r in diversify(rows)] == [1, 3, 2, 4]


def test_show_all_lists_every_match(talk):
    talk("подбери крем")
    everything = talk("покажи все подходящие средства")
    assert len(everything.cards) == 12 and len(set(ids(everything))) == 12


def test_rest_shows_only_unseen(talk):
    first = talk("подбери крем")
    rest = talk("покажи остальные")
    assert len(rest.cards) == 7 and not set(ids(first)) & set(ids(rest))


def test_other_brands(talk):
    first = talk("крем для сухой кожи")
    other = talk("другие бренды")
    assert not {c["brand"] for c in first.cards} & {c["brand"] for c in other.cards}


def test_history_is_kept_for_each_set_of_conditions(talk):
    first, second = talk("подбери крем"), talk("ещё варианты")
    talk("подбери сыворотку")
    again = talk("подбери крем")
    assert ids(again) == ids(first)
    third = talk("ещё варианты")
    assert third.cards and not set(ids(third)) & set(ids(first) + ids(second))


def test_restrictions_survive_more(talk):
    seen = talk("крем без отдушек").cards + talk("ещё варианты").cards + talk("ещё варианты").cards
    assert len(seen) == 10 and not {"Cream 3", "Cream 8"} & {c["name"] for c in seen}
    assert not talk("ещё варианты").cards


def test_other_spf_changes_the_category(talk):
    talk("крем для сухой кожи")
    answer = talk("другой SPF")
    assert answer.cards and {c["category"] for c in answer.cards} == {"sunscreen"}


def test_more_after_two_categories_keeps_both(talk):
    first = talk("крем и сыворотку для сухой кожи")
    assert {c["category"] for c in first.cards} == {"moisturizer", "serum"}
    second = talk("ещё варианты")
    assert {c["category"] for c in second.cards} == {"moisturizer"}  # сывороток всего три
    assert not set(ids(first)) & set(ids(second))


def steps(answer) -> dict:
    return {(slot["title"], s["step"]): s["id"] for slot in answer.of("routine")[0]["slots"] for s in slot["steps"]}


def test_replacing_one_step_keeps_the_others(talk):
    before = steps(talk("составь уход для сухой кожи"))
    answer = talk("замени крем вечером")
    after = steps(answer)
    changed = {k for k in before if before[k] != after[k]}
    assert changed == {("Вечер", "Крем")} and after[("Вечер", "Крем")] not in before.values()
    assert after[("Вечер", "Крем")] == answer.cards[0]["id"]


def test_ambiguous_replacement_asks_which(talk):
    before = talk("составь уход для сухой кожи")
    answer = talk("замени крем")
    assert not answer.of("routine") and {"замени крем утром", "замени крем вечером"} <= set(sends(answer))
    assert talk.state["recommended_ids"] == list(dict.fromkeys(i for i in steps(before).values() if i))


def test_replaced_products_do_not_return_and_exhaustion_is_reported(talk):
    first = steps(talk("составь уход для сухой кожи"))
    used = [first[("Утро", "Очищение")]]
    for _ in range(2):
        now = steps(talk("другое очищение"))
        assert now[("Утро", "Очищение")] == now[("Вечер", "Очищение")] not in used
        used.append(now[("Утро", "Очищение")])
    last = talk("другое очищение")
    assert not last.of("routine") and "без изменений" in last.text
    assert used[-1] in talk.state["recommended_ids"]


def test_more_after_routine_asks_for_the_step(talk):
    routine = steps(talk("составь уход для сухой кожи"))
    assert "ещё варианты крема" in sends(talk("ещё варианты"))
    creams = talk("ещё варианты крема")
    assert creams.cards and not set(ids(creams)) & set(routine.values())


def test_ingredient_question_does_not_touch_the_routine(talk):
    talk("составь уход для сухой кожи")
    assert not talk("чем заменить ретинол?").of("routine")


@pytest.mark.parametrize("phrase,expected", [
    ("покажи все подходящие средства", True), ("покажи все", True), ("все кремы", True),
    ("дай мне все варианты", True), ("перепробовала все кремы, посоветуйте сыворотку", False),
    ("покажи все ингредиенты", False), ("кожа всё время сохнет", False),
])
def test_show_all_wording(phrase, expected):
    assert bool(guard.SHOW_ALL.search(phrase)) is expected


def test_changing_the_skin_type_is_not_a_step_replacement(talk):
    talk("составь уход для сухой кожи")
    answer = talk("поменяй тип кожи на жирную")
    assert answer.of("routine") and talk.state["skin_types"] == ["oily"]
