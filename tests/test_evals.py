"""Проверочный набор без модели: поиск и инструменты дают ожидаемые результаты."""
import pytest
from helpers import reset_schema

from app.db import get_connection
from app import llm
from app.tools import Toolbox
from evals import run as evals

CASES = evals.load_cases()


def test_case_file_is_well_formed():
    tools = set(Toolbox(None)._handlers)
    assert 30 <= len(CASES) <= 50 and len({c["id"] for c in CASES}) == len(CASES)
    known = {"tools", "forbidden_tools", "include", "exclude", "exact", "last", "first_search_empty",
             "result_has", "profile_after", "answer_any", "answer_none"}
    for c in CASES:
        assert c["question"] and set(c["expect"]) <= known, c["id"]
        used = {r["tool"] for r in c["reference"]}
        used |= set(c["expect"].get("tools", [])) | set(c["expect"].get("forbidden_tools", []))
        assert used <= tools, c["id"]


@pytest.fixture(scope="module")
def conn():
    reset_schema()
    c = get_connection()
    evals.seed(c)
    yield c
    c.close()


@pytest.mark.parametrize("case", [c for c in CASES if c["reference"]], ids=lambda c: c["id"])
def test_reference_calls(conn, case):
    problems, _ = evals.run_case(conn, case, live=False)
    assert not problems


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_whole_chat_without_model(conn, monkeypatch, case):
    def unavailable(*args, **kwargs):
        raise llm.LLMError("модель отключена в тесте")

    monkeypatch.setenv("ROUTER_MODE", "rules")
    monkeypatch.setattr(llm, "complete", unavailable)
    problems, _ = evals.run_case(conn, case, live=True)
    assert not problems
