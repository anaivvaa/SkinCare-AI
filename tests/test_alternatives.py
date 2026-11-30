"""Поиск аналогов: отдельное намерение, взвешенное сходство, исключение оригинала и его дубликатов."""
import pytest
from helpers import Talk, reset_schema

from app import llm, similar
from app.db import get_connection
from ingest.apply_tags import apply
from ingest.products import save_product

BASE = ["Butylene Glycol", "1,2-Hexanediol", "Carbomer", "Phenoxyethanol", "Disodium EDTA"]
ORIGINAL = ["Aqua", "Glycerin", "Avena Sativa Kernel Extract", "Beta-Glucan", "Panthenol", "Squalane",
            "Dipotassium Glycyrrhizate", *BASE]
PRODUCTS = (
    ("Oatly", "Oat Calm Gel Cream", "moisturizer", ORIGINAL),
    ("Oatly", "Oat Calm Gel Cream Twin Pack", "moisturizer", ORIGINAL),                    # та же формула
    ("Oatly", "Oat Calm Gel Cream (Old Version)", "moisturizer", ["Aqua", "Panthenol", "Squalane"]),
    ("Near", "Calm Oat Cream", "moisturizer",
     ["Aqua", "Glycerin", "Beta-Glucan", "Panthenol", "Squalane", "Dipotassium Glycyrrhizate", "Carbomer"]),
    ("Scented", "Soothing Cream", "moisturizer", ["Aqua", "Glycerin", "Panthenol", "Squalane", "Beta-Glucan",
                                                 "Parfum"]),
    ("Plain", "Panthenol Cream", "moisturizer", ["Aqua", "Glycerin", "Panthenol", "Cetearyl Alcohol"]),
    ("Extra", "Squalane Cream", "moisturizer", ["Aqua", "Squalane", "Glycerin", "Cetearyl Alcohol"]),
    ("Base", "Retinol Night Cream", "moisturizer", ["Aqua", "Retinol", *BASE]),             # общая только основа
    ("Near", "Calm Oat Foam", "cleanser", ORIGINAL),                                       # другой тип
)
EXTRA = tuple((f"Brand{n}", f"Comfort Cream {n}", "moisturizer", ["Aqua", "Glycerin", "Panthenol", f"Extract {n}"])
              for n in range(5))


@pytest.fixture(scope="module")
def conn():
    reset_schema()
    c = get_connection()
    for brand, name, category, ingredients in (*PRODUCTS, *EXTRA):
        save_product(c, {"brand": brand, "name": name, "category": category,
                         "source_url": f"https://t.test/{brand}-{name}".replace(" ", "-"),
                         "ingredients": [{"position": i, "display_name": x, "inci_name": x}
                                         for i, x in enumerate(ingredients, 1)]})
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


def find(talk, wishes: str = ""):
    """У оригинала две версии состава: бот спрашивает, какая нужна."""
    answer = talk(f"Найди аналог Oatly Oat Calm Gel Cream{wishes}")
    assert not answer.cards and "версий" in answer.text
    return talk("1")


def formula(ingredients, category="moisturizer"):
    return similar.formula("x", category, [(i, n, n) for i, n in enumerate(ingredients, 1)])


def test_functional_ingredients_outweigh_the_base():
    original = formula(ORIGINAL)
    actives = similar.compare(original, formula(["Aqua", "Beta-Glucan", "Panthenol", "Squalane",
                                                 "Dipotassium Glycyrrhizate"]))
    base = similar.compare(original, formula(["Aqua", "Retinol", *BASE]))
    assert actives["score"] > 2 * base["score"] and not similar.close_enough(base)


def test_cleansers_are_compared_by_surfactants():
    source = formula(["Aqua", "Sodium Cocoyl Glycinate", "Glycerin"], "cleanser")
    same = similar.compare(source, formula(["Aqua", "Sodium Cocoyl Glycinate", "Citric Acid"], "cleanser"))
    other = similar.compare(source, formula(["Aqua", "Sodium Laureth Sulfate", "Glycerin"], "cleanser"))
    assert same["score"] > other["score"]


def test_alternative_excludes_the_original_and_its_duplicates(talk):
    answer = find(talk)
    assert talk.state["last_intent"] == "find_alternatives"
    assert answer.names[0] == "Calm Oat Cream"
    assert not any(n.startswith("Oat Calm Gel Cream") for n in answer.names)
    assert not {"Retinol Night Cream", "Calm Oat Foam"} & set(answer.names)


def test_similarities_and_differences_are_explained(talk):
    answer = find(talk)
    card = answer.cards[0]
    assert card["why"][0].startswith("Сходство состава") and any("Panthenol" in w for w in card["why"])
    assert any("Avena Sativa" in w for w in card["consider"])
    assert "не означает такой же эффект или текстуру" in answer.text


def test_wishes_are_applied_and_kept(talk):
    find(talk, " без отдушек")
    seen = [talk("покажи все подходящие средства")]
    assert "Soothing Cream" not in seen[0].names and seen[0].cards
    talk.state = None
    first = find(talk)
    assert "Soothing Cream" in first.names + talk("ещё варианты").names
    again = talk("а без отдушек?")
    assert again.cards and "Soothing Cream" not in again.names
    assert "Soothing Cream" not in talk("ещё варианты").names


def test_more_alternatives_do_not_repeat(talk):
    first = find(talk)
    second = talk("ещё варианты")
    # слабые совпадения (общие глицерин и пантенол) больше не считаются аналогами по составу
    assert 1 <= len(first.cards) <= 5 and not any(n.startswith("Comfort Cream") for n in first.names)
    assert not set(first.names) & set(second.names)
    last = second if not second.cards else talk("ещё")
    assert not last.cards and "Больше аналогов" in last.text


def test_source_comes_from_the_dialog(talk):
    talk("покажи состав Near Calm Oat Cream")
    answer = talk("а есть что-то похожее на него?")
    assert answer.cards and "Calm Oat Cream" not in answer.names


def test_asks_for_the_product_and_then_finds(talk):
    assert not talk("найди аналог").cards
    assert talk("Near Calm Oat Cream").cards and talk.state["analog"]


def test_unknown_product_is_not_replaced_by_a_guess(talk):
    answer = talk("найди аналог La Mer Moisturizing Cream")
    assert not answer.cards and "в базе нет" in answer.text
