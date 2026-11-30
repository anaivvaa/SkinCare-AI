"""Разделы Подбор, Состав, Косметичка, Дневник, Прогресс через API на тестовом каталоге."""
import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from helpers import reset_schema

from app import llm
from app.api import app
from app.db import get_connection
from evals.run import seed

TODAY = date.today()
T, T1 = TODAY.isoformat(), (TODAY + timedelta(days=1)).isoformat()
client = TestClient(app)


@pytest.fixture(scope="module", autouse=True)
def catalog():
    reset_schema()
    conn = get_connection()
    seed(conn)
    conn.close()


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def unavailable(*args, **kwargs):
        raise llm.LLMError("модель отключена в тесте")
    monkeypatch.setattr(llm, "complete", unavailable)


counter = iter(range(10_000))


@pytest.fixture()
def pid():
    return f"care-test-profile-{next(counter):05d}"


def ok(response):
    assert response.status_code < 300, response.text
    return response.json()


def product(name: str) -> int:
    return ok(client.get("/api/products/search", params={"q": name}))[0]["id"]


def add(pid, *names, today=T):
    return ok(client.post("/api/bag", json={"profile_id": pid, "product_ids": [product(n) for n in names], "today": today}))


def diary(pid, today=T, week=None):
    query = {"profile_id": pid, "today": today, **({"week": week} if week else {})}
    return ok(client.get("/api/diary", params=query))


def day(view, when):
    return next(d for d in view["days"] if d["date"] == when)


def jars(d, slot=None):
    return [j for s in (["am", "pm"] if slot is None else [slot]) for j in d["slots"][s]["jars"]]


def test_onboarding_profile(pid):
    assert ok(client.get(f"/api/profile/{pid}"))["onboarded"] is False
    saved = ok(client.put(f"/api/profile/{pid}", json={"skin_type": "oily", "sensitivity": 2, "concerns": ["acne"],
                                                       "avoid_groups": ["fragrance"], "avoid_ingredients": [" ", "ментол"]}))
    assert saved["summary"] == "жирная кожа, чувствительность средняя" and saved["avoid_ingredients"] == ["ментол"]
    assert ok(client.get(f"/profile/{pid}"))["skin_types"] == ["oily", "sensitive"]   # подбор в чате учитывает
    assert client.put(f"/api/profile/{pid}", json={"skin_type": "alien"}).status_code == 422
    client.post("/chat", json={"question": "запомни: без силиконов", "profile_id": pid})   # чат меняет только своё
    after = ok(client.get(f"/api/profile/{pid}"))
    assert after["onboarded"] and after["concerns"] == ["acne"] and after["sensitivity"] == 2


def test_bag_defaults_by_strongest_active(pid):
    result = add(pid, "Salicylic Gel Cleanser", "Retinol Night Serum", "Glycolic Toner", "Clay Mask", "Mineral Shield SPF 50")
    items = {i["name"]: i for i in result["items"]}
    assert items["Retinol Night Serum"]["group"] == "retinoid" and items["Retinol Night Serum"]["slot"] == "pm"
    assert items["Retinol Night Serum"]["schedule"] == "вечер · 2 раза в неделю"
    assert items["Salicylic Gel Cleanser"]["daily"] and items["Mineral Shield SPF 50"]["slot"] == "am"
    assert items["Clay Mask"]["short"] == "Маска" and "Demo Glycolic Toner" in items["Clay Mask"]["apart_from"]
    assert any("кислоты" in w for w in result["warnings"])
    assert add(pid, "Retinol Night Serum")["added"] == []          # повтор не добавляется


def test_diary_plan_marks_and_limits(pid):
    add(pid, "Salicylic Gel Cleanser", "Retinol Night Serum", "Glycolic Toner", "Silky Gel Cream")
    view = diary(pid)
    today = day(view, T)
    assert [j["short"] for j in jars(today, "am")] == ["Умывание", "Крем"]
    actives = [j["short"] for d in view["days"] for j in jars(d) if j["short"] in ("Ретинол", "AHA")]
    assert actives and all(not ({"Ретинол", "AHA"} <= {j["short"] for j in jars(d)}) for d in view["days"])
    step = jars(today, "am")[0]
    marked = ok(client.post(f"/api/diary/steps/{step['id']}/mark", json={"profile_id": pid, "done": True, "today": T}))
    assert day(marked, T)["slots"]["am"]["done"] == 1 and jars(day(marked, T), "am")[0]["state"] == "done"
    future = next(j for d in diary(pid, week=T1)["days"] if d["relation"] == "future" for j in jars(d) if j["id"])
    assert client.post(f"/api/diary/steps/{future['id']}/mark",
                       json={"profile_id": pid, "done": True, "today": T}).status_code == 409
    assert client.post(f"/api/diary/steps/{step['id']}/mark",
                       json={"profile_id": "someone-else-000001", "done": True, "today": T}).status_code == 404


def test_missed_active_is_proposed_then_applied_or_dismissed(pid):
    add(pid, "Retinol Night Serum", "Silky Gel Cream")
    assert any(j["short"] == "Ретинол" for j in jars(day(diary(pid), T)))
    tomorrow = diary(pid, today=T1, week=(TODAY + timedelta(days=1)).isoformat())
    assert tomorrow["proposal"] and "пропущен" in tomorrow["proposal"]["moves"][0]["text"]
    missed = next(j for j in jars(day(diary(pid, today=T1, week=T), T)) if j["short"] == "Ретинол")
    assert missed["state"] == "missed" and missed["can_mark"]
    signature = tomorrow["proposal"]["signature"]
    ok(client.post("/api/diary/rebuild/dismiss", json={"profile_id": pid, "today": T1, "signature": signature}))
    assert diary(pid, today=T1)["proposal"] is None
    applied = ok(client.post("/api/diary/rebuild/apply", json={"profile_id": pid, "today": T1}))
    assert any(j["short"] == "Ретинол" for j in jars(day(applied, T1))) and applied["proposal"] is None
    preview = ok(client.post("/api/diary/rebuild/preview", json={"profile_id": pid, "today": T1}))
    assert preview["moves"] == [] and "актуален" in preview["summary"]


def test_manual_move_checks_rules(pid):
    add(pid, "Retinol Night Serum", "Glycolic Toner")
    view = diary(pid)
    days_ = [d for d in view["days"] if d["relation"] != "past"]
    upcoming = [d for d in diary(pid, week=(TODAY + timedelta(days=7)).isoformat())["days"]]
    every = {d["date"]: d for d in [*days_, *upcoming]}
    acid = next((d, j) for d in every.values() for j in jars(d) if j["short"] == "AHA" and j["can_move"])
    retinol_day = next(d for d in every.values() if any(j["short"] == "Ретинол" for j in jars(d)) and d["date"] >= T)
    refused = client.post(f"/api/diary/steps/{acid[1]['id']}/move", json={"profile_id": pid, "to": retinol_day["date"], "today": T})
    assert refused.status_code == 409 and "разные дни" in refused.json()["detail"]
    free = next(d for d in sorted(every) if d >= T and d != acid[0]["date"] and not jars(every[d]))
    moved = ok(client.post(f"/api/diary/steps/{acid[1]['id']}/move", json={"profile_id": pid, "to": free, "today": T}))
    target = next(j for j in jars(day(moved, free)) if j["short"] == "AHA")
    assert "вручную" in day(moved, free)["hint"] and target["can_move"]


def test_bag_changes_reach_the_diary(pid):
    added = add(pid, "Silky Gel Cream")
    item = added["items"][0]
    ok(client.patch(f"/api/bag/{item['id']}", json={"profile_id": pid, "today": T, "slot": "pm", "note": "на ночь",
                                                    "opened_at": (TODAY - timedelta(days=170)).isoformat(), "pao_months": 6,
                                                    "remaining_pct": 10, "color": "mint"}))
    bag = ok(client.get("/api/bag", params={"profile_id": pid, "today": T}))["items"][0]
    assert bag["note"] == "на ночь" and bag["color"] == "mint"
    assert {b["text"] for b in bag["badges"]} == {"скоро срок", "мало"}
    assert not jars(day(diary(pid), T), "am") and jars(day(diary(pid), T), "pm")
    ok(client.patch(f"/api/bag/{item['id']}", json={"profile_id": pid, "today": T, "paused_until": T1}))
    assert jars(day(diary(pid), T), "pm")[0]["state"] == "paused"
    ok(client.delete(f"/api/bag/{item['id']}", params={"profile_id": pid, "today": T}))
    assert diary(pid)["bag_count"] == 0 and not jars(day(diary(pid, week=T1), T1))


def test_reaction_suspect_and_alternatives(pid):
    ok(client.put(f"/api/profile/{pid}", json={"skin_type": "normal"}))
    t0 = (TODAY - timedelta(days=1)).isoformat()
    add(pid, "Retinol Night Serum", "Ceramide Barrier Cream", today=t0)
    retinol = next(j for j in jars(day(diary(pid, today=t0), t0)) if j["short"] == "Ретинол")
    ok(client.post(f"/api/diary/steps/{retinol['id']}/mark", json={"profile_id": pid, "done": True, "today": t0}))
    assert ok(client.get("/api/progress", params={"profile_id": pid, "today": t0}))["banner"]["status"] == "empty"
    view = ok(client.put(f"/api/diary/days/{t0}/skin", json={"profile_id": pid, "today": t0, "states": ["redness", "burning"],
                                                             "severity": 3}))
    assert day(view, t0)["alarm"]
    assert "без активов" in day(diary(pid, today=t0, week=T), T)["hint"]
    single = ok(client.get("/api/progress", params={"profile_id": pid, "today": t0}))
    # одно совпадение — реакция есть, но средство не названо причиной
    assert single["banner"]["status"] == "reaction" and "Retinol" not in single["banner"]["text"]
    assert {a["kind"] for a in single["alternatives"]} == {"pause"}
    view = ok(client.put(f"/api/diary/days/{T}/skin", json={"profile_id": pid, "today": T, "states": ["redness"],
                                                            "severity": 2}))
    assert not any(j["short"] == "Ретинол" for j in jars(day(diary(pid, week=T1), T1)))
    progress = ok(client.get("/api/progress", params={"profile_id": pid, "today": T}))
    assert progress["banner"]["status"] == "reaction" and "Retinol" in progress["banner"]["text"] and progress["doctor"]
    kinds = {a["kind"]: a for a in progress["alternatives"]}
    assert set(kinds) == {"pause", "reduce", "replace"}
    assert all("Retinol" not in p["name"] for p in kinds["replace"]["products"])
    ok(client.post("/api/progress/apply", json={"profile_id": pid, "today": T, "kind": "reduce"}))
    bag = {i["short"]: i for i in ok(client.get("/api/bag", params={"profile_id": pid, "today": T}))["items"]}
    assert bag["Ретинол"]["max_per_week"] == 1
    ok(client.post("/api/progress/apply", json={"profile_id": pid, "today": T, "kind": "pause"}))
    assert ok(client.get("/api/bag", params={"profile_id": pid, "today": T}))["items"][0]["paused_until"]
    if kinds["replace"]["products"]:
        new = kinds["replace"]["products"][0]["id"]
        assert client.post("/api/progress/apply", json={"profile_id": pid, "today": T, "kind": "replace",
                                                        "product_id": 999999}).status_code == 409
        ok(client.post("/api/progress/apply", json={"profile_id": pid, "today": T, "kind": "replace", "product_id": new}))
        names = [i["product_id"] for i in ok(client.get("/api/bag", params={"profile_id": pid, "today": T}))["items"]]
        assert new in names and product("Retinol Night Serum") not in names
    assert client.put(f"/api/diary/days/{T1}/skin", json={"profile_id": pid, "today": T, "states": ["dry"]}).status_code == 409


def test_pick_steps_use_profile(pid):
    ok(client.put(f"/api/profile/{pid}", json={"skin_type": "dry", "avoid_groups": ["fragrance"]}))
    five = ok(client.post("/api/pick", json={"profile_id": pid, "concerns": ["dehydration"], "steps": 5}))
    assert [s["category"] for s in five["steps"]] == ["cleanser", "toner", "serum", "moisturizer", "sunscreen"]
    names = [o["name"] for s in five["steps"] for o in s["options"]]
    assert all(len(s["options"]) <= 3 for s in five["steps"]) and "Perfumed Glow Serum" not in names
    assert five["profile"].startswith("сухая кожа")
    three = ok(client.post("/api/pick", json={"concerns": [], "shine": True, "steps": 3}))
    assert [s["category"] for s in three["steps"]] == ["cleanser", "moisturizer", "sunscreen"] and three["skin"] == ["oily"]
    assert "Coconut Rich Cream" not in [o["name"] for s in three["steps"] for o in s["options"]]


def test_programs(pid):
    programs = {p["id"]: p for p in ok(client.get("/api/programs", params={"profile_id": pid, "today": T}))}
    assert programs["retinol_intro"]["state"] == "needs"
    refused = client.post("/api/programs/retinol_intro/start", json={"profile_id": pid, "today": T})
    assert refused.status_code == 409 and "ретиноид" in refused.json()["detail"]
    add(pid, "Retinol Night Serum")
    started = {p["id"]: p for p in ok(client.post("/api/programs/retinol_intro/start", json={"profile_id": pid, "today": T}))}
    assert started["retinol_intro"]["state"] == "active" and "неделя 1 из 8" in started["retinol_intro"]["status"]
    assert "по программе" in day(diary(pid), T)["hint"]
    assert ok(client.get("/api/bag", params={"profile_id": pid, "today": T}))["items"][0]["program"] == "Введение ретинола"
    ok(client.post("/api/programs/stop", json={"profile_id": pid, "today": T}))
    assert all(p["state"] != "active" for p in ok(client.get("/api/programs", params={"profile_id": pid, "today": T})))


def test_analysis_of_pasted_inci_and_product(pid):
    ok(client.put(f"/api/profile/{pid}", json={"skin_type": "oily"}))
    add(pid, "Retinol Night Serum", "Niacinamide Clear Serum")
    pasted = ok(client.post("/api/analysis", json={"profile_id": pid, "inci": "Ingredients: Aqua, Betaine Salicylate, "
                                                   "Niacinamide, 1,2-Hexanediol, Panthenol, Parfum"}))
    tiles = {t["key"]: t for t in pasted["map"]}
    names = sorted((c["position"], c["name"]) for t in pasted["map"] for c in t["components"])
    assert [n for _, n in names] == ["Aqua", "Betaine Salicylate", "Niacinamide", "1,2-Hexanediol", "Panthenol", "Parfum"]
    assert [c["name"] for c in tiles["irritants"]["components"]] == ["Parfum"]
    assert "Niacinamide" in [c["name"] for c in tiles["actives"]["components"]]
    assert "Aqua" in [c["name"] for c in tiles["base"]["components"]]
    assert all(c["role"] for t in pasted["map"] for c in t["components"])
    assert pasted["verdict"]["level"] == "caution"
    assert {f["label"]: f["value"] for f in pasted["facts"]}["Отдушки и эфирные масла"] == "Parfum"
    assert any("Retinol" in n["text"] for n in pasted["bag"]) and any("Ниацинамид" in n["text"] for n in pasted["bag"])
    assert pasted["product"] is None and pasted["analogs"]["need_category"]
    known = ok(client.post("/api/analysis", json={"profile_id": pid, "product_id": product("Coconut Rich Cream")}))
    assert known["verdict"]["level"] == "conflict" and known["product"]["name"] == "Coconut Rich Cream" and not known["in_bag"]
    assert not any("низкая" in f["value"] or "подходит" in f["value"] for f in known["facts"])
    assert ok(client.post("/api/analysis", json={"product_id": product("Calm Toner")}))["verdict"]["level"] == "unknown"
    assert client.post("/api/analysis", json={"inci": "просто текст"}).status_code == 422


def test_chat_answers_what_to_apply_today_from_the_diary(pid):
    empty = client.post("/chat", json={"question": "Что нанести сегодня?", "profile_id": pid, "today": T}).text
    assert "косметичка пока пуста" in empty
    add(pid, "Salicylic Gel Cleanser", "Mineral Shield SPF 50")
    events = [json.loads(line) for line in client.post("/chat", json={"question": "что мне нанести сегодня",
                                                                     "profile_id": pid, "today": T}).text.splitlines()]
    routine = next(e["block"] for e in events if e["type"] == "block" and e["block"]["kind"] == "routine")
    assert routine["slots"][0]["title"] == "Утро" and "SPF" in routine["slots"][0]["steps"][-1]["step"]
    assert events[-1] == {"type": "done"}


def test_today_status_and_delete_everything(pid):
    add(pid, "Salicylic Gel Cleanser")
    status = ok(client.get("/api/today", params={"profile_id": pid, "today": T}))
    assert status["bag_count"] == 1 and status["slots"]["am"] == {"done": 0, "total": 1}
    ok(client.delete(f"/api/profile/{pid}"))
    assert ok(client.get("/api/bag", params={"profile_id": pid}))["items"] == []
    assert ok(client.get(f"/api/profile/{pid}"))["onboarded"] is False


def test_dates_far_from_server_are_ignored(pid):
    add(pid, "Salicylic Gel Cleanser", today="2001-01-01")
    assert diary(pid, today="2001-01-01")["today"] == T
    assert client.get("/api/diary", params={"profile_id": "short", "today": T}).status_code == 422


@pytest.mark.parametrize("sunday", [date(2026, 11, 29), date(2023, 12, 31)])
def test_diary_week_boundary(pid, monkeypatch, sunday):
    """Переход на новую неделю, в том числе через месяц и год."""
    from app import care

    class FrozenDate(date):
        @classmethod
        def today(cls):
            return sunday

    monkeypatch.setattr(care, "date", FrozenDate)
    before = sunday.isoformat()
    after = (sunday + timedelta(days=1)).isoformat()
    add(pid, "Silky Gel Cream", today=before)
    old = diary(pid, today=before, week=before)
    new = diary(pid, today=before, week=after)
    assert len(old["days"]) == len(new["days"]) == 7
    assert old["days"][-1]["date"] == before
    assert new["week_start"] == new["days"][0]["date"] == after
    assert day(old, before)["relation"] == "today"
    assert day(new, after)["relation"] == "future"
    step = jars(day(new, after))[0]
    assert step["id"] is not None
    assert client.post(f"/api/diary/steps/{step['id']}/mark",
                       json={"profile_id": pid, "done": True, "today": before}).status_code == 409
    previous = diary(pid, today=after, week=before)
    assert day(previous, before)["relation"] == "past"
    current = diary(pid, today=after, week=after)
    assert day(current, after)["relation"] == "today"
    marked = ok(client.post(f"/api/diary/steps/{step['id']}/mark",
                            json={"profile_id": pid, "done": True, "today": after}))
    assert any(j["id"] == step["id"] and j["state"] == "done" for j in jars(day(marked, after)))
