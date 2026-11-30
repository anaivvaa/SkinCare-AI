"""Разбор вопроса планом модели. Вместо модели — сценарий: проверяется всё, что делает код вокруг неё.

Качество разбора настоящей моделью проверяет py -m evals.run --semantic на тех же диалогах.
"""
import json

import pytest
from helpers import Talk, reset_schema

from app import answer, chat, llm, planner
from app.catalog import Catalog
from app.db import get_connection
from app.dialog import State
from evals import run
from ingest.products import save_product

DIALOGS = run.load_dialogs()


@pytest.fixture(scope="module")
def conn():
    reset_schema()
    c = get_connection()
    run.seed(c)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def default_mode(monkeypatch):
    monkeypatch.delenv("ROUTER_MODE", raising=False)
    monkeypatch.delenv("MODEL_ANSWERS", raising=False)


class Model:
    """Сценарий вместо Ollama: планы и тексты ответов по очереди."""

    def __init__(self, monkeypatch):
        self.plans: list = []
        self.answers: list[str] = []
        self.asked: list[str] = []    # что получал разбор
        self.answered: list[str] = []  # что получал ответ словами
        monkeypatch.setattr(llm, "complete", self.complete)

    def complete(self, system, user, schema=None, max_tokens=0):
        if schema is None:
            self.answered.append(user)
            return self.answers.pop(0) if self.answers else ""
        self.asked.append(user)
        reply = self.plans.pop(0) if len(self.plans) > 1 else self.plans[0]
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)

    @property
    def calls(self) -> int:
        return len(self.asked) + len(self.answered)


@pytest.fixture()
def model(monkeypatch):
    return Model(monkeypatch)


@pytest.fixture()
def talk(conn):
    return Talk(conn)


def plan(*operations, **extra) -> dict:
    return {"goal": "проверка", "operations": [{"products": [], **o} for o in operations], **extra}


def op(kind: str, *products: str, **extra) -> dict:
    return {"op": kind, "products": list(products), **extra}


def product_name(conn, product_id) -> str | None:
    item = Catalog.load(conn).items.get(product_id)
    return item.name if item else None


# ---------------------------------------------------------------- диалоги с новыми формулировками
@pytest.mark.parametrize("dialog", DIALOGS, ids=[d["id"] for d in DIALOGS])
def test_dialog(conn, talk, model, dialog):
    for turn in dialog["turns"]:
        model.plans = [turn.get("plan", "разбор здесь не нужен")]
        before_state, asked, calls = dict(talk.state or {}), len(model.asked), model.calls
        events = talk(turn["q"]).events
        expect = dict(turn["expect"])
        if "plan" not in turn:
            expect.pop("ops", None)
        ops = [o["op"] for o in turn.get("plan", {}).get("operations", [])]
        problems = run.check_turn(conn, expect, events, talk.state, before_state, ops)
        assert not problems, f"{turn['q']}: {problems}"
        assert len(model.asked) - asked == ("plan" in turn), turn["q"]  # разбор — не чаще раза за вопрос
        if "calls" in expect:
            assert model.calls - calls == expect["calls"], turn["q"]


# ---------------------------------------------------------------- что получает модель
def test_context_names_products_and_never_sends_compositions(talk, model):
    talk("покажи состав Demo Calm Toner")
    model.plans = [plan(op("check_suitability", "P1"), skin=["dry"])]
    talk("а моей пустыне на лице он зайдёт?")
    sent = model.asked[-1]
    assert "P1 = Demo Calm Toner (тоник): №1 в последнем списке, сейчас обсуждаем" in sent
    assert "Прежние вопросы клиента: «покажи состав Demo Calm Toner»" in sent
    assert "Centella" not in sent and "Aqua" not in sent


def test_button_commands_and_greetings_skip_the_model(talk, model):
    for question in ("привет", "покажи состав Demo Calm Toner", "разбери состав", "подойдёт ли он мне?",
                     "спасибо"):
        talk(question)
    assert model.calls == 0


# ---------------------------------------------------------------- защита от выдумок
def test_invented_product_is_not_shown(talk, model):
    model.plans = [plan(op("analyze_composition", "Demo Coconut Rich Cream", sections=["actives"]))]
    reply = talk("есть что-нибудь успокаивающее после солнца?")
    assert "Coconut" not in reply.text and not reply.cards and "О составе какого средства" in reply.text
    assert not talk.state.get("product_id")


def test_unknown_reference_asks_instead_of_guessing(talk, model):
    model.plans = [plan(op("search_products", category="serum"))]
    talk("накидай сывороток")
    model.plans = [plan(op("analyze_composition", "P9", sections=["actives"]))]
    reply = talk("а вот та, что с краю, чем сильна?")
    assert "о каком средстве" in reply.text.lower() and talk.state["pending"]["kind"] == "choice"
    model.plans = ["не должен понадобиться"]
    asked = len(model.asked)
    reply = talk("1")
    assert reply.of("title") and len(model.asked) == asked and "pending" not in talk.state


@pytest.mark.parametrize("written", ["P1", "Р1", "P1 = Demo Calm Toner", "Demo Calm Toner", "этот тоник", "он"])
def test_reference_written_in_any_way_points_to_the_discussed_product(conn, talk, model, written):
    talk("покажи состав Demo Calm Toner")
    model.plans = [plan(op("analyze_composition", written, sections=["soothing"]))]
    assert "Allantoin" in talk("а чем там гасится краснота?").text
    assert product_name(conn, talk.state["product_id"]) == "Calm Toner"


def test_model_cannot_use_internal_ids(talk, model):
    model.plans = [plan(op("analyze_composition", "#1", sections=["actives"]))]
    assert "О составе какого средства" in talk("раскрой секреты начинки").text


def test_invented_conditions_are_ignored(talk, model):
    model.plans = [plan(op("search_products", category="toner"), require=["пептиды"], max_price=1)]
    assert set(talk("нужна водичка после умывания").names) == {"Calm Toner", "Glycolic Toner"}


@pytest.mark.parametrize("mode", ["hybrid", "model"])
def test_model_cannot_drop_or_reverse_the_requirement(talk, model, monkeypatch, mode):
    monkeypatch.setenv("ROUTER_MODE", mode)
    model.plans = [plan(op("search_products", category="toner"), avoid=["acid"])]
    assert talk("Тоник с кислотами").names == ["Glycolic Toner"]


def test_skin_type_said_by_client_wins(talk, model):
    model.plans = [plan(op("search_products", category="moisturizer"), skin=["dry"])]
    talk("крем бы, у меня жирная кожа, и чтоб не липло")
    assert talk.state["skin_types"] == ["oily"]


def test_exclusion_said_by_client_survives_a_plan_without_it(talk, model):
    model.plans = [plan(op("search_products", category="serum"))]
    names = talk("мне бы сыворотку без отдушек, а то чихаю").names
    assert names and "Perfumed Glow Serum" not in names


def test_unclear_question_is_clarified_without_invented_names(talk, model):
    model.plans = [plan(clarify="Вы про Demo Magic Cream?")]
    reply = talk("ну так что?")
    assert reply.text.strip() == planner.UNCLEAR_QUESTION and not reply.cards
    assert talk.state["pending"]["intent"] == "clarify"


# ---------------------------------------------------------------- плохие и слишком большие планы
@pytest.mark.parametrize("bad", [
    "не json", "[]", '{"goal": "x"}', plan(op("drop_database")), plan(op("search_products"), sql="DELETE"),
    plan(op("search_products", category="car")), plan(op("search_products"), skin=["oily", "alien"]),
    plan(op("search_products"), max_price="дёшево"),
])
def test_invalid_plan_is_retried_once_then_rules_answer(talk, model, bad):
    model.plans = [bad]
    reply = talk("Тоник с кислотами, пожалуйста, подбери")
    assert reply.names == ["Glycolic Toner"] and len(model.asked) == 2
    assert "Прошлый ответ не принят" in model.asked[1]


def test_second_attempt_is_used(talk, model):
    model.plans = ["мусор", plan(op("search_products", category="mask"))]
    assert talk("чем бы намазаться раз в неделю для чистоты").names == ["Clay Mask"]


def test_long_plan_is_cut(talk, model):
    many = [op("explain_ingredient", ingredients=["ниацинамид"])] * 9
    model.plans = [plan(*many)]
    assert len(talk("девять раз про ниацинамид").of("title")) == planner.MAX_OPERATIONS


def test_tool_calls_are_limited(talk, model, monkeypatch):
    monkeypatch.setattr(chat, "MAX_TOOL_CALLS", 1)
    model.plans = [plan(op("search_products", category="toner"), op("search_products", category="mask"))]
    reply = talk("тоники, а следом маски")
    assert "Clay Mask" not in reply.names and "слишком большой" in reply.text


def test_failed_operation_does_not_lose_the_others(talk, model, monkeypatch):
    def broken(self, request):
        raise ValueError("сломано")

    monkeypatch.setattr(chat.Turn, "do_compare", broken)
    model.plans = [plan(op("compare_products", "Demo Calm Toner", "Demo Glycolic Toner"),
                        op("search_products", category="mask"))]
    reply = talk("рассуди Demo Calm Toner с Demo Glycolic Toner и докинь маску")
    assert chat.PARTLY_FAILED in reply.text and reply.names == ["Clay Mask"] and not reply.errors


def test_model_down_means_one_attempt_and_rules(talk, monkeypatch):
    seen = []

    def down(*args, **kwargs):
        seen.append(1)
        raise llm.LLMError("нет связи")

    monkeypatch.setattr(llm, "complete", down)
    assert talk("Расскажи что-нибудь интересное").text.strip() == chat.NO_MODEL and len(seen) == 1


def test_rules_mode_never_calls_the_model(talk, model, monkeypatch):
    monkeypatch.setenv("ROUTER_MODE", "rules")
    assert talk("Тоник с кислотами").names == ["Glycolic Toner"] and model.calls == 0


# ---------------------------------------------------------------- продолжение после уточнения
def test_remaining_operations_run_after_the_answer(conn, talk, model):
    model.plans = [plan(op("check_suitability", "Demo Silky Gel Cream"),
                        op("explain_ingredient", ingredients=["ниацинамид"]))]
    first = talk("годен ли мне Demo Silky Gel Cream и что там за ниацинамид")
    assert "тип кожи" in first.text and not first.of("verdict") and talk.state["pending"]["plan"]
    asked = len(model.asked)
    second = talk("комбинированная")
    assert second.of("verdict") and any("Ниацинамид" in b["text"] for b in second.of("title"))
    assert len(model.asked) == asked and product_name(conn, talk.state["product_id"]) == "Silky Gel Cream"


def test_new_question_instead_of_answer_drops_the_old_plan(talk, model):
    model.plans = [plan(op("check_suitability", "Demo Silky Gel Cream"))]
    talk("годен ли мне Demo Silky Gel Cream")
    model.plans = [plan(op("search_products", category="mask"))]
    assert talk("а вообще маски какие у вас водятся?").names == ["Clay Mask"] and "pending" not in talk.state


def test_choice_between_similar_names_resumes_the_plan(conn, talk, model):
    model.plans = [plan(op("analyze_composition", "Demo Toner", sections=["actives"]))]
    first = talk("чем силён Demo Toner?")
    assert talk.state["pending"]["kind"] == "choice" and not first.of("list")
    asked = len(model.asked)
    talk("2")
    assert len(model.asked) == asked and product_name(conn, talk.state["product_id"]).endswith("Toner")


def test_tampered_pending_plan_is_ignored(talk, model):
    talk.state = {"pending": {"kind": "need", "question": "x", "intent": "suitability",
                              "plan": {"plan": {"operations": [{"op": "drop_database"}]}, "start": 0}}}
    model.plans = [plan(op("search_products", category="mask"))]
    assert talk("маску бы").names == ["Clay Mask"]


def test_change_routine_without_routine(talk, model):
    model.plans = [plan(op("change_routine", category="moisturizer"))]
    assert "Менять пока нечего" in talk("перетасуй мой вечерний крем").text


# ---------------------------------------------------------------- ответ словами
def test_checked_answer_goes_first(talk, model):
    model.plans = [plan(op("analyze_composition", "Demo Perfumed Glow Serum", sections=["irritants"]))]
    model.answers = ["Раздражать могут отдушки: Parfum и Linalool."]
    reply = talk("чего опасаться в Demo Perfumed Glow Serum?")
    assert reply.blocks[0]["kind"] == "text" and reply.blocks[0]["text"] == "Раздражать могут отдушки: Parfum и Linalool."
    assert "Parfum" in model.answered[0] and "чего опасаться" in model.answered[0]


@pytest.mark.parametrize("text", [
    "Берите Demo Coconut Rich Cream, он мягче.",                 # другое средство
    "Там много ретинола, поэтому будет щипать.",                 # выдуманный ингредиент
    "Отдушки составляют 5% формулы.",                            # выдуманное число
    "Раздражителей нет, пользуйтесь спокойно.",                  # против найденного
    "Parfum это Dimethiconol, он безвреден.",                    # новое название
    "Это средство гарантированно вылечит кожу.",                 # обещания
    "Use it every day, it is fine.",                             # не по-русски
    'Вот ответ: {"id": 3}',                                      # служебное
])
def test_unsupported_answer_is_dropped(talk, model, text):
    model.plans = [plan(op("analyze_composition", "Demo Perfumed Glow Serum", sections=["irritants"]))]
    model.answers = [text]
    reply = talk("чего опасаться в Demo Perfumed Glow Serum?")
    assert text not in reply.text and reply.of("list")


def test_answer_cannot_contradict_the_verdict(talk, model):
    model.plans = [plan(op("check_suitability", "Demo Perfumed Glow Serum"), skin=["sensitive"])]
    model.answers = ["Да, вам это средство отлично подойдёт."]
    reply = talk("Demo Perfumed Glow Serum для капризной кожи годится?")
    assert "отлично подойдёт" not in reply.text and reply.of("verdict")


def test_claims_about_presence_are_checked(conn):
    catalog = Catalog.load(conn)
    claims = answer.Claims(absent=[answer.intent.substance_by_key("retinol")])
    data = "Ретинол: в списке ингредиентов не найдено."
    assert answer.verify("Ретинола в составе нет.", "есть ретинол?", data, catalog, [], claims)[0]
    assert not answer.verify("Да, ретинол там есть.", "есть ретинол?", data, catalog, [], claims)[0]


def test_answers_can_be_switched_off(talk, model, monkeypatch):
    monkeypatch.setenv("MODEL_ANSWERS", "0")
    model.plans = [plan(op("analyze_composition", "Demo Calm Toner", sections=["soothing"]))]
    reply = talk("что в Demo Calm Toner гасит красноту?")
    assert "Centella Asiatica Extract" in reply.text and model.calls == 1


def test_full_list_needs_one_call(talk, model):
    model.plans = [plan(op("analyze_composition", "Demo Calm Toner", sections=["full_list"]))]
    assert talk("вывали всё, из чего слеплен Demo Calm Toner").of("composition") and model.calls == 1


def test_unknown_ingredient_is_not_declared_absent(talk, model):
    model.plans = [plan(op("analyze_composition", "Demo Calm Toner", ingredients=["флурбонат"]))]
    assert "самого вещества не узнаю" in talk("а флурбонат в Demo Calm Toner водится?").text


# ---------------------------------------------------------------- состояние
def test_state_stays_small_and_loadable(talk, model):
    model.plans = [plan(op("search_products", category="serum"))]
    for n in range(5):
        talk(f"сыворотки, заход номер {n} " + "очень " * 80)
    state = State.model_validate(talk.state)
    assert len(state.recent) == 3 and all(len(q) <= 200 for q in state.recent)


def test_product_added_later_is_resolved_by_name(conn, talk, model):
    save_product(conn, {"brand": "Demo", "name": "Aloe Cloud Essence", "category": "serum",
                        "source_url": "https://t.test/aloe",
                        "ingredients": [{"position": 1, "display_name": "Aqua", "inci_name": "Aqua"},
                                        {"position": 2, "display_name": "Allantoin", "inci_name": "Allantoin"}]})
    model.plans = [plan(op("analyze_composition", "Demo Aloe Cloud Essence", sections=["soothing"]))]
    assert "Allantoin" in talk("чем утешает Demo Aloe Cloud Essence?").text
    assert product_name(conn, talk.state["product_id"]) == "Aloe Cloud Essence"
