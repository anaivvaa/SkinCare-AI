"""15 обязательных сценариев диалога. Модель по умолчанию недоступна: поведение задаёт код."""
import json

import pytest
from helpers import Talk, reset_schema

from app import chat, groups, llm
from app.db import get_connection
from evals.run import seed
from ingest.apply_tags import apply
from ingest.products import save_product

VERSIONS = (["Aqua", "Glycerin", "Panthenol", "Squalane"],
            ["Aqua", "Bambusa Vulgaris Extract", "Panthenol", "Ceramide NP", "Parfum"])


@pytest.fixture(scope="module")
def conn():
    reset_schema()
    c = get_connection()
    seed(c)
    for n, composition in enumerate(VERSIONS):  # один товар с двумя разными составами
        save_product(c, {"brand": "Demo", "name": "Bamboo Panthenol Cream", "category": "moisturizer",
                         "source_url": f"https://t.test/bamboo-{n}",
                         "ingredients": [{"position": i, "display_name": x, "inci_name": x}
                                         for i, x in enumerate(composition, 1)]})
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


def composition(conn, name: str) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("""SELECT i.inci_name FROM product_ingredients pi JOIN ingredients i ON i.id = pi.ingredient_id
                       JOIN products p ON p.id = pi.product_id WHERE p.name = %s ORDER BY pi.position""", (name,))
        found = [r[0] for r in cur.fetchall()]
    conn.commit()
    return found


def groups_of(conn, product_id: int) -> set[str]:
    with conn.cursor() as cur:
        cur.execute("""SELECT i.inci_name FROM product_ingredients pi JOIN ingredients i ON i.id = pi.ingredient_id
                       WHERE pi.product_id = %s""", (product_id,))
        found = {code for (inci,) in cur.fetchall() for code in groups.classify(inci)}
    conn.commit()
    return found


def pid(conn, name: str) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT min(id) FROM products WHERE name = %s", (name,))
        found = cur.fetchone()[0]
    conn.commit()
    return found


# 1
def test_full_composition_of_existing_product(conn, talk):
    answer = talk("Покажи состав Demo Ceramide Barrier Cream")
    block = answer.of("composition")[0]
    assert block["ingredients"] == composition(conn, "Ceramide Barrier Cream") and block["open"]
    assert not answer.cards and talk.state["product_id"] == pid(conn, "Ceramide Barrier Cream")


# 2
def test_composition_by_incomplete_name(conn, talk):
    answer = talk("что в составе barrier cream")
    assert answer.of("composition")[0]["ingredients"] == composition(conn, "Ceramide Barrier Cream")


def test_versions_are_offered_and_the_chosen_one_is_shown(conn, talk):
    first = talk("покажи состав bamboo panthenol")
    assert not first.of("composition") and len(first.of("choices")[0]["options"]) == 2
    assert talk("2").of("composition")[0]["ingredients"] == VERSIONS[1]
    assert len(talk("а с ретинолом можно?").of("verdict")) == 1


def test_question_before_version_is_chosen_asks_for_version_again(talk):
    talk("покажи состав bamboo panthenol")
    assert "Выберите версию" in talk("а какие здесь активы?").text
    talk("2")
    assert talk.state["listed_ids"] == [talk.state["product_id"]]


# 3
def test_analysis_of_previous_product(talk):
    talk("Покажи состав Demo Ceramide Barrier Cream")
    answer = talk("а теперь разбери его состав")
    assert answer.of("title")[0]["text"] == "Demo Ceramide Barrier Cream"
    assert "Разбор формулы" in [b["title"] for b in answer.of("list")]


# 4
def test_previous_product_with_retinol(conn, talk):
    talk("Покажи состав Demo Glycolic Toner")
    answer = talk("Можно ли его сочетать с ретинолом?")
    verdict = answer.of("verdict")[0]
    assert verdict["title"] == "Demo Glycolic Toner + ретинол" and verdict["level"] == "irritation"
    assert not answer.cards and "Как использовать" in [b["title"] for b in answer.of("list")]
    assert talk.state["product_id"] == pid(conn, "Glycolic Toner")


# 5
def test_compatibility_of_two_named_products(talk):
    answer = talk("Можно ли сочетать Demo Retinol Night Serum и Demo Glycolic Toner?")
    verdict = answer.of("verdict")[0]
    assert "Retinol Night Serum" in verdict["title"] and "Glycolic Toner" in verdict["title"]
    assert verdict["level"] == "irritation" and not answer.cards


# 6
def test_compare_first_and_second_recommendation(talk):
    cards = talk("подбери сыворотку без отдушек").cards
    answer = talk("сравни первый и второй вариант")
    columns = " ".join(answer.of("table")[0]["columns"])
    assert cards[0]["name"] in columns and cards[1]["name"] in columns and cards[2]["name"] not in columns
    assert talk.state["compare_ids"] == [cards[0]["id"], cards[1]["id"]]


def test_skin_change_after_comparison_compares_again(talk):
    talk("подбери сыворотку без отдушек")
    first = talk("сравни первый и второй вариант")
    again = talk("а для сухой кожи?")
    assert again.of("table")[0]["columns"] == first.of("table")[0]["columns"]
    assert talk.state["skin_types"] == ["dry"]


def test_reference_to_product_never_discussed_asks_which(talk):
    talk("крем без отдушек")
    answer = talk("эту сыворотку можно с ретинолом?")
    assert not answer.cards and "какой сыворотке" in answer.text
    assert "каком тонике" in talk("а утром можно этот тоник?").text
    assert talk("а ретинол с кислотами сочетается?").of("verdict")  # новый вопрос, а не ответ на уточнение
    talk("а утром можно этот тоник?")
    assert "речь" not in talk("что такое ниацинамид?").text
    talk("Покажи состав Demo Ceramide Barrier Cream")
    other = talk("эту сыворотку можно с ретинолом?")
    assert not other.of("verdict") and "какой сыворотке" in other.text


@pytest.mark.parametrize("question", ["мой уход: утром гель для умывания и вечером ретинол. что поправить?",
                                      "мой уход: гель для умывания утром и ретинол вечером"])
def test_routine_times_are_split(talk, question):
    slots = talk(question).of("routine")[0]["slots"]
    assert [slot["title"] for slot in slots] == ["Утро", "Вечер"]


# 7 и 8
def test_cream_for_oily_skin_without_oils_then_serum(conn, talk):
    creams = talk("Подбери крем для жирной кожи без масел")
    assert creams.cards and all(c["category"] == "moisturizer" for c in creams.cards)
    serums = talk("А сыворотку?")
    assert serums.cards and all(c["category"] == "serum" for c in serums.cards)
    for card in creams.cards + serums.cards:
        assert "oil" not in groups_of(conn, card["id"]), card["name"]
    assert talk.state["skin_types"] == ["oily"] and talk.state["search"]["avoid_groups"] == ["oil"]


# 9
def test_skin_type_change_in_the_middle(talk):
    talk("крем для жирной кожи")
    answer = talk("а для сухой кожи?")
    assert talk.state["skin_types"] == ["dry"] and "сухой" in answer.text and "жирной" not in answer.text
    assert answer.cards and "Lavender Night Cream" not in answer.names  # отдушки сухой коже не предлагаем


# 10
def test_product_not_in_database(talk):
    answer = talk("Покажи состав La Mer Creme de la Mer")
    assert "в базе нет" in answer.text and not answer.of("composition") and not answer.cards


# 11
def test_several_required_ingredients(talk):
    assert talk("сыворотка с ниацинамидом и пантенолом").names == ["Niacinamide Clear Serum"]


# 12
def test_several_exclusions(conn, talk):
    answer = talk("крем без силиконов, отдушек и эфирных масел")
    assert answer.cards
    for card in answer.cards:
        assert not groups_of(conn, card["id"]) & {"silicone", "fragrance", "essential_oil"}, card["name"]


def test_restriction_is_lifted_in_follow_up(talk):
    talk("крем без масел")
    talk("что такое ниацинамид")
    answer = talk("теперь можно с маслами")
    assert "Coconut Rich Cream" in answer.names and talk.state["search"].get("avoid_groups", []) == []


def test_nothing_fits_is_said_honestly(talk):
    answer = talk("крем с ретинолом")
    assert not answer.cards and "не нашлись" in answer.text and "ослабить" in answer.text


# 13: Talk проверяет каждый ответ на служебные сведения
def test_no_technical_messages(talk):
    for question in ("привет", "крем с ретинолом", "Почему появляются прыщи?", "а с ретинолом можно?",
                     "подбери уход для сухой кожи", "что такое ниацинамид", "сравни их", "asdf qwerty",
                     "Расскажи анекдот", "что вы обо мне помните?", "крем без экстракта лунной пыли",
                     "я пользуюсь ретинолом вечером и гликолевым тоником вечером, всё правильно?",
                     "после крема сильная сыпь", "шампунь для волос"):
        answer = talk(question)
        assert answer.blocks and not answer.errors, question


@pytest.mark.parametrize("error,message", [(KeyError("boom"), chat.FAILED),
                                           (chat.DatabaseError("relation x"), chat.DB_ERROR)])
def test_internal_errors_are_not_shown(talk, monkeypatch, error, message):
    def broken(*args):
        raise error

    monkeypatch.setattr(chat.Turn, "run", broken)
    assert talk("крем").errors == [message]


# 14: настоящее обращение по сети к неработающей Ollama
def test_ollama_unavailable(conn, monkeypatch):
    monkeypatch.undo()
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:9")
    talk = Talk(conn)
    free = talk("Расскажи анекдот")
    assert chat.NO_MODEL in free.text and not free.errors
    assert talk("Покажи состав Demo Calm Toner").of("composition")
    assert talk("можно ли его с кислотами?").of("verdict")
    assert talk("подбери сыворотку без отдушек").cards


# 15
def test_new_dialog_starts_without_context(conn):
    old = Talk(conn)
    old("крем для жирной кожи без масел")
    old("Покажи состав Demo Calm Toner")
    new = Talk(conn)
    answer = new("а с ретинолом можно?")
    assert "Calm Toner" not in answer.text and "С чем вы хотите сочетать" in answer.text
    assert not new.state.get("product_id") and not new.state.get("skin_types")
    old("давай начнём заново")
    assert old.state == {}


def test_broken_state_is_ignored(conn):
    talk = Talk(conn)
    talk.state = {"product_id": "x", "skin_types": ["alien"], "pending": 5}
    assert talk("привет").blocks


# ---------- модель: только составляет план и пересказывает проверенные данные
def fake_model(monkeypatch, *replies):
    seen = []

    def complete(system, user, schema=None, max_tokens=0):
        seen.append(schema)
        return replies[min(len(seen), len(replies)) - 1]

    monkeypatch.setattr(llm, "complete", complete)
    return seen


def plan_json(op, **extra):
    return json.dumps({"goal": "", "operations": [{"op": op, "products": [], **extra}]})


def test_model_recognises_unclear_question_about_current_product(talk, monkeypatch):
    talk("Покажи состав Demo Calm Toner")
    seen = fake_model(monkeypatch, plan_json("analyze_composition", products=["P1"]), "")
    answer = talk("а что туда вообще положили, он интересный?")
    assert seen and seen[0]["required"] and answer.of("composition")[0]["name"] == "Demo Calm Toner"


@pytest.mark.parametrize("reply", ["не json", "[]", '{"intent": "drop_database"}',
                                   plan_json("compare_products", products=["Выдуманный крем"])])
def test_bad_model_output_is_retried_or_ignored(talk, monkeypatch, reply):
    talk("Покажи состав Demo Calm Toner")
    fake_model(monkeypatch, reply)
    answer = talk("а что туда вообще положили, он интересный?")
    assert answer.blocks and not answer.errors and "Выдуманный" not in answer.text


def test_model_answer_naming_products_is_rejected(talk, monkeypatch):
    fake_model(monkeypatch, "Купите крем Demo Coconut Rich Cream, он лечит всё на свете.")
    assert talk("Расскажи что-нибудь интересное").text.strip() == chat.UNSURE


def test_model_free_answer_is_shown(talk, monkeypatch):
    fake_model(monkeypatch, "Сон и мягкое очищение обычно помогают коже выглядеть лучше.")
    assert "мягкое очищение" in talk("Влияет ли сон на внешний вид?").text
