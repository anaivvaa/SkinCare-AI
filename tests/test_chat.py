"""Профиль, безопасность, разбор формулировок и HTTP API. Модель отключена."""
import json

import pytest
from fastapi.testclient import TestClient
from helpers import Talk, reset_schema

from app import guard, llm, profile as profiles
from app.db import get_connection
from app.effects import functions_ru
from evals.run import seed

PID = "chat-profile-0000001"


@pytest.fixture()
def conn():
    reset_schema()
    c = get_connection()
    seed(c)
    yield c
    c.close()


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def unavailable(*args, **kwargs):
        raise llm.LLMError("модель отключена в тесте")

    monkeypatch.setattr(llm, "complete", unavailable)


def saved(conn, **values):
    with conn:
        profiles.save(conn, PID, profiles.Profile(**values))


def test_profile_is_saved_with_event(conn):
    answer = Talk(conn, profile_id=PID)("У меня сухая кожа, запомните это")
    assert [e["profile"]["skin_types"] for e in answer.events if e["type"] == "profile"] == [["dry"]]
    assert profiles.load(conn, PID).skin_types == ["dry"]


def test_allergy_is_saved_and_applied(conn):
    talk = Talk(conn, profile_id=PID)
    talk("У меня аллергия на ниацинамид, учитывайте это всегда")
    assert profiles.load(conn, PID).avoid_ingredients == ["ниацинамид"]
    names = talk("подбери сыворотку").names
    assert names and "Niacinamide Clear Serum" not in names and "Perfumed Glow Serum" not in names


def test_restriction_is_removed_when_client_asks(conn):
    saved(conn, avoid_groups=["fragrance"])
    Talk(conn, profile_id=PID)("Можно снова предлагать средства с отдушками, уберите это ограничение")
    assert profiles.load(conn, PID).avoid_groups == []


@pytest.mark.parametrize("question", ["Подбери крем без силиконов", "Что мне подойдёт?"])
def test_profile_is_not_changed_unasked(conn, question):
    saved(conn, avoid_groups=["fragrance"])
    answer = Talk(conn, profile_id=PID)(question)
    assert profiles.load(conn, PID).avoid_groups == ["fragrance"]
    assert not [e for e in answer.events if e["type"] == "profile"]
    assert "Lavender Night Cream" not in answer.names


def test_symptoms_get_a_warning_instead_of_products(conn):
    answer = Talk(conn)("После крема отекло лицо и сыпь, подберите другой крем")
    assert "112" in answer.text and not answer.cards


@pytest.mark.parametrize("question,expected", [
    ("Крем без эфирных масел и отдушек", {"groups": ["essential_oil", "fragrance"]}),
    ("Тоник без спирта для чувствительной кожи",
     {"groups": ["alcohol_denat"], "skin": ["sensitive"], "category": "toner"}),
    ("Сыворотка, только без пантенола", {"avoid": ["пантенол"], "wanted": []}),
    ("Крем без отдушек, пантенол обязательно", {"groups": ["fragrance"], "avoid": [], "wanted": ["пантенол"]}),
    ("Сыворотка с ниацинамидом без отдушек и силиконов",
     {"groups": ["fragrance", "silicone"], "wanted": ["ниацинамид"]}),
    ("Сыворотка без пантенола и с ниацинамидом", {"avoid": ["пантенол"], "wanted": ["ниацинамид"]}),
    ("Крем без спирта, отдушек и сульфатов", {"groups": ["alcohol_denat", "fragrance", "sulfate"]}),
    ("У меня нет аллергии на ниацинамид", {"avoid": []}),
    ("Сыворотка не дороже 1 500", {"price": 1500.0, "unrecognized": []}),
    ("Крем без SPF", {"category": "moisturizer"}),
    ("Крем без фталатов и сульфатов", {"groups": ["sulfate"], "unrecognized": ["фталатов"]}),
    ("Без отдушек, красителей и спирта", {"groups": ["fragrance", "alcohol_denat"],
                                          "unrecognized": ["красителей"]}),
    ("Крем без спирта и без отдушек", {"groups": ["alcohol_denat", "fragrance"], "unrecognized": []}),
    ("Не хочу крем с отдушками", {"groups": ["fragrance"], "unknown_wanted": []}),
    ("Крем без отдушек, пантенола и ниацинамида", {"avoid": ["пантенол", "ниацинамид"], "wanted": []}),
    ("Без разницы, какой крем", {"unrecognized": []}),
    ("Крем, чтобы не было спирта", {"groups": ["alcohol_denat"]}),
    ("Какую сыворотку нанести после умывания", {"category": "serum"}),
    ("Сыворотка с экстрактом лунной пыли", {"unknown_wanted": ["экстрактом лунной пыли"]}),
])
def test_what_the_client_said(conn, question, expected):
    said = guard.parse(conn, question)
    assert {k: getattr(said, k) for k in expected} == expected


def test_functions_ru_handles_unknown_and_compound():
    assert functions_ru(["SURFACTANT - CLEANSING", "NOT A FUNCTION"]) == ["очищающее поверхностно-активное вещество"]
    assert functions_ru(None) == []


# ---------- HTTP API
def test_api_streams_ndjson_keeps_state_and_manages_profile(conn):
    from app.api import app
    client = TestClient(app)
    assert client.get("/health").json() == {"ok": True}

    def ask(question, state=None):
        res = client.post("/chat", json={"question": question, "profile_id": PID, "state": state})
        assert res.status_code == 200
        return [json.loads(line) for line in res.text.splitlines()]

    events = ask("У меня жирная кожа, запомни это")
    assert [e["type"] for e in events][0] == "profile" and events[-1]["type"] == "done"
    state = ask("покажи состав Demo Calm Toner")[-2]["state"]
    blocks = [e["block"]["kind"] for e in ask("а с ретинолом можно?", state) if e["type"] == "block"]
    assert "verdict" in blocks
    assert client.get(f"/profile/{PID}").json()["skin_types"] == ["oily"]
    assert client.delete(f"/profile/{PID}").json() == {"ok": True}
    assert client.get(f"/profile/{PID}").json()["skin_types"] == []
    assert client.get("/profile/short").status_code == 422
    assert client.post("/chat", json={"question": ""}).status_code == 422
    assert client.post("/chat", json={"question": "x", "skin_type": "weird"}).status_code == 422
    assert client.post("/chat", json={"question": "x", "profile_id": "../etc"}).status_code == 422
    assert "<html" in client.get("/").text
    assert "function route" in client.get("/app.js").text   # интерфейс разделов вместо старых концептов
