"""Skin Ritual, Skin Journey и Skin Future на снимке реальной базы: дубли этапов, средства с несколькими
активами, предварительный просмотр изменений, неполный дневник, справочник и проверка объяснений модели."""
import json
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from helpers import reset_schema, seed_real

from app import future, llm, routine
from app.api import app
from app.db import get_connection

client = TestClient(app)
TODAY = date.today()
T = TODAY.isoformat()
counter = iter(range(10_000))


@pytest.fixture(scope="module", autouse=True)
def ids():
    reset_schema()
    conn = get_connection()
    found = seed_real(conn)
    conn.close()
    return found


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    def unavailable(*args, **kwargs):
        raise llm.LLMError("модель отключена в тесте")
    monkeypatch.setattr(llm, "complete", unavailable)


@pytest.fixture()
def pid():
    return f"journey-real-profile-{next(counter):04d}"


def ok(response):
    assert response.status_code < 300, response.text
    return response.json()


def add(pid, ids, *refs):
    return ok(client.post("/api/bag", json={"profile_id": pid, "product_ids": [ids[r] for r in refs], "today": T}))


def days(pid, weeks=2):
    out = []
    for n in range(weeks):
        week = (TODAY - timedelta(days=TODAY.weekday()) + timedelta(weeks=n)).isoformat()
        out += ok(client.get("/api/diary", params={"profile_id": pid, "today": T, "week": week}))["days"]
    return [d for d in out if d["date"] >= T]


def jars(day, slot):
    return day["slots"][slot]["jars"]


def skin(pid, day: date, states, severity=1):
    ok(client.put(f"/api/diary/days/{day.isoformat()}/skin",
                  json={"profile_id": pid, "today": T, "states": states, "severity": severity}))


def progress(pid):
    return ok(client.get("/api/progress", params={"profile_id": pid, "today": T}))


# ---------------------------------------------------------------- Skin Ritual
def test_two_sunscreens_preview_then_only_one_per_morning(pid, ids):
    preview = ok(client.post("/api/bag/preview", json={"profile_id": pid, "product_ids": [ids[137], ids[140]], "today": T}))
    kinds = [c["kind"] for c in preview["changes"]]
    assert kinds == ["added", "duplicate"] and "второй в тот же слот не ставлю" in preview["changes"][1]["text"]
    assert not ok(client.get("/api/bag", params={"profile_id": pid, "today": T}))["items"]   # просмотр ничего не пишет
    added = add(pid, ids, 137, 140)
    assert any("солнцезащитное" in w for w in added["warnings"])
    for d in days(pid):
        assert sum(1 for j in jars(d, "am") if j["short"] == "SPF") == 1, d["date"]


def test_two_cleansers_are_not_both_scheduled(pid, ids):
    add(pid, ids, 55, 56)
    for d in days(pid, 1):
        for slot in ("am", "pm"):
            assert sum(1 for j in jars(d, slot) if j["short"] == "Умывание") <= 1


def test_product_with_several_actives_keeps_all_groups(pid, ids):
    bag = add(pid, ids, 9, 161)
    both = next(i for i in bag["items"] if i["product_id"] == ids[9])
    assert set(both["groups"]) == {"retinoid", "vit_c"} and "+" in both["group_label"]
    acid = next(i for i in bag["items"] if i["product_id"] == ids[161])
    assert acid["frequency_note"] and "инструкцией производителя" in acid["frequency_note"]
    for d in days(pid):
        names = {j["item"] for slot in ("am", "pm") for j in jars(d, slot)}
        assert not {both["id"], acid["id"]} <= names, d["date"]


def test_extra_group_is_checked_by_rules():
    rules = [routine.Rule("acid", "retinoid", "day", "block", "кислоты и ретиноид — в разные дни")]
    vit_c_with_acid = routine.Item(1, "serum", "C + AHA", "vit_c", "pm", 1, 7, 2, None, ("acid",))
    retinoid = routine.Item(2, "serum", "Retinol", "retinoid", "pm", 1, 7, 3)
    steps, _ = routine.build([vit_c_with_acid, retinoid], rules, TODAY, TODAY + timedelta(days=13))
    by_day = {}
    for s in steps:
        by_day.setdefault(s.day, set()).add(s.item)
    assert by_day and all(len(items) == 1 for items in by_day.values())


def test_replace_previews_and_archives_the_old_item(pid, ids):
    bag = add(pid, ids, 11)
    old = bag["items"][0]["id"]
    preview = ok(client.post("/api/bag/preview", json={"profile_id": pid, "product_ids": [ids[194]],
                                                      "replace_item_id": old, "today": T}))
    assert {"removed", "added"} <= {c["kind"] for c in preview["changes"]}
    after = ok(client.post("/api/bag", json={"profile_id": pid, "product_ids": [ids[194]], "replace_item_id": old, "today": T}))
    assert [i["product_id"] for i in after["items"]] == [ids[194]]


def test_manual_move_checks_interval_after_a_done_step(pid, ids):
    item = add(pid, ids, 11)["items"][0]
    planned = [j for d in days(pid) for j in jars(d, "pm") if j["item"] == item["id"]]
    assert len(planned) >= 2 and planned[0]["can_mark"]
    ok(client.post(f"/api/diary/steps/{planned[0]['id']}/mark", json={"profile_id": pid, "done": True, "today": T}))
    later = next(j for d in days(pid) for j in jars(d, "pm") if j["item"] == item["id"] and j["state"] != "done")
    tomorrow = (TODAY + timedelta(days=1)).isoformat()
    moved = client.post(f"/api/diary/steps/{later['id']}/move", json={"profile_id": pid, "to": tomorrow, "today": T})
    assert moved.status_code == 409 and "Слишком близко" in moved.json()["detail"]


def test_routine_review_finds_duplicates_and_repeated_actives(pid, ids):
    add(pid, ids, 137, 140, 9, 81)
    review = ok(client.get("/api/lab/routine", params={"profile_id": pid}))
    kinds = {f["kind"] for f in review["findings"]}
    assert {"duplicate", "same_active", "frequency", "missing"} <= kinds
    assert any("витамин" in f["text"].lower() for f in review["findings"] if f["kind"] == "same_active")


def test_frequency_source_is_saved(pid, ids):
    item = add(pid, ids, 11)["items"][0]
    patched = ok(client.patch(f"/api/bag/{item['id']}", json={"profile_id": pid, "today": T, "frequency_source": "manufacturer"}))
    assert patched["items"][0]["frequency_note"] == "Частота по инструкции производителя."
    changed = ok(client.patch(f"/api/bag/{item['id']}", json={"profile_id": pid, "today": T, "max_per_week": 1, "min_gap_days": 7}))
    assert changed["items"][0]["frequency_note"] == "Частота задана вами."


# ---------------------------------------------------------------- Skin Journey
def test_too_few_entries_give_no_conclusions(pid, ids):
    add(pid, ids, 11, 184)
    for n in (1, 3, 5):
        skin(pid, TODAY - timedelta(days=n), ["normal"])
    p = progress(pid)
    assert p["banner"]["status"] == "empty" and "не считаю спокойными" in p["banner"]["text"]
    assert not p["comparable"] and p["coverage"]["observed"] == 3
    assert p["coverage"]["missing"] == p["coverage"]["elapsed"] - 3


def test_missing_days_are_not_treated_as_calm(pid, ids):
    add(pid, ids, 184)
    skin(pid, TODAY - timedelta(days=6), ["redness"], 1)
    p = progress(pid)
    assert p["banner"]["status"] != "normal"
    assert any("не считаются днями без симптомов" in x for x in p["insights"])
    missing = [d for w in p["weeks"] for d in w["days"] if d["missing"]]
    assert missing and all(not d["states"] for d in missing)


def test_periods_are_compared_by_rate_not_by_count(pid, ids):
    add(pid, ids, 184)
    start = TODAY - timedelta(days=TODAY.weekday()) - timedelta(weeks=3)
    second = start + timedelta(days=14)
    for n, states in enumerate((["breakout"], ["normal"], ["breakout"], ["normal"])):
        skin(pid, start + timedelta(days=n * 2), states)
    for n, states in enumerate((["breakout"], ["breakout"], ["normal"], ["breakout"], ["normal"])):
        skin(pid, second + timedelta(days=n), states)
    p = progress(pid)
    breakout = next(t for t in p["trends"] if t["state"] == "breakout")
    assert breakout["first"]["days"] == 2 and breakout["second"]["days"] == 3   # абсолютно — больше
    assert p["comparable"] and breakout["trend"] == "без заметной разницы"      # по доле — 50% против 60%


def test_single_coincidence_does_not_name_a_product(pid, ids):
    add(pid, ids, 184)
    skin(pid, TODAY, ["redness", "burning"], 3)
    p = progress(pid)
    assert p["banner"]["status"] == "reaction" and not p["suspect"]
    assert {a["kind"] for a in p["alternatives"]} == {"pause"}


def test_care_changes_are_listed_as_events(pid, ids):
    add(pid, ids, 184)
    p = progress(pid)
    assert any("добавлено" in e["text"] for e in p["events"]) or p["events"] == []
    assert not any(x.startswith("Изменения ухода") for x in p["insights"])


def test_journey_explanation_drops_causal_and_unhedged_claims(pid, ids, monkeypatch):
    add(pid, ids, 11)
    skin(pid, TODAY - timedelta(days=1), ["redness"], 2)
    skin(pid, TODAY, ["redness"], 2)
    reply = {"summary": "Покраснение вызвал ретинал, это доказано.",
             "hypotheses": ["Возможно, покраснение повторяется в дни нанесения сыворотки — стоит отмечать кожу каждый день.",
                            "Ретинал привёл к покраснению.", "Кожа станет лучше через неделю."]}
    monkeypatch.setattr(llm, "complete", lambda *a, **k: json.dumps(reply, ensure_ascii=False))
    out = ok(client.post("/api/journey/explain", json={"profile_id": pid, "today": T}))
    assert out["available"] and out["summary"] is None
    assert out["hypotheses"] == [reply["hypotheses"][0]]


def test_journey_explanation_without_model(pid, ids):
    add(pid, ids, 184)
    skin(pid, TODAY, ["normal"])
    out = ok(client.post("/api/journey/explain", json={"profile_id": pid, "today": T}))
    assert not out["available"] and "проверенные факты" in out["reason"]


# ---------------------------------------------------------------- Skin Future
def test_evidence_reference_has_sources_and_no_efficacy_numbers():
    entries = ok(client.get("/api/future/evidence"))["entries"]
    assert len(entries) >= 10
    for e in entries:
        assert e["sources"] and all(s["url"].startswith("https://") and s["title"] for s in e["sources"])
        assert e["conditions"] and e["assess_text"] and e["level"]
        for text in (e["effect"], e["assess_text"]):
            # проценты допустимы только как концентрация вещества, не как «эффективность»
            assert not re.search(r"на \d+[,.]?\d* ?%|\d+ ?% (?:участник|пациент|людей|случа)|гарант|у всех", text), e["id"]
        weeks = e["assess_weeks"]
        assert weeks is None or (len(weeks) == 2 and 0 < weeks[0] <= weeks[1])


def test_future_add_matches_evidence_and_plans_checkpoints(pid, ids):
    ok(client.put(f"/api/profile/{pid}", json={"skin_type": "oily", "concerns": ["acne"]}))
    r = ok(client.post("/api/future/simulate", json={"profile_id": pid, "today": T,
                                                     "change": {"kind": "add", "product_id": ids[11]}}))
    found = {e["id"]: e for e in r["evidence"]}
    assert {"retinol_aging", "acne_topicals"} <= set(found)
    assert any("концентрация не указана" in x for x in found["retinol_aging"]["applicability"])
    assert found["acne_topicals"]["relevant"] and found["acne_topicals"]["strength"] == ["сильная рекомендация"]
    assert r["checkpoints"] and r["checkpoints"][0]["date"] == (TODAY + timedelta(weeks=6)).isoformat()
    assert r["calendar"]["changes"][0]["kind"] == "added" and len(r["unknown"]) == 2
    assert not ok(client.get("/api/bag", params={"profile_id": pid, "today": T}))["items"]
    point = r["checkpoints"][0]
    saved = ok(client.post("/api/journey/checkpoints", json={"profile_id": pid, "today": T, "date": point["date"],
                                                             "title": point["title"], "evidence_id": point["evidence_id"]}))
    assert saved[0]["days_left"] == 42 and saved[0]["sources"]
    assert client.post("/api/journey/checkpoints", json={"profile_id": pid, "today": T, "date": T,
                                                         "title": "сегодня"}).status_code == 422
    ok(client.delete(f"/api/journey/checkpoints/{saved[0]['id']}", params={"profile_id": pid}))
    assert ok(client.get("/api/journey/checkpoints", params={"profile_id": pid, "today": T})) == []


def test_future_without_evidence_does_not_predict(pid, ids):
    r = ok(client.post("/api/future/simulate", json={"profile_id": pid, "today": T,
                                                     "change": {"kind": "add", "product_id": ids[55]}}))
    assert not r["evidence"] and "прогноз действия не даю" in r["summary"] and not r["checkpoints"]


def test_future_frequency_and_remove(pid, ids):
    item = add(pid, ids, 11, 184)["items"]
    retinal = next(i for i in item if i["product_id"] == ids[11])
    r = ok(client.post("/api/future/simulate", json={"profile_id": pid, "today": T, "change": {
        "kind": "frequency", "item_id": retinal["id"], "min_gap_days": 7, "max_per_week": 1}}))
    assert r["proposed"] == "1 раз в неделю" and r["current"]["schedule"]
    removed = ok(client.post("/api/future/simulate", json={"profile_id": pid, "today": T,
                                                           "change": {"kind": "remove", "item_id": retinal["id"]}}))
    assert [c["kind"] for c in removed["calendar"]["changes"]] == ["removed"]
    assert client.post("/api/future/simulate", json={"profile_id": pid, "today": T,
                                                     "change": {"kind": "remove", "item_id": 999999}}).status_code == 404


def test_evidence_matching_ignores_traces(ids):
    conn = get_connection()
    from app.catalog import details
    sunscreen = details(conn, ids[137])
    conn.close()
    assert {e["id"] for e in future.matching(sunscreen)} >= {"sunscreen"}
    assert "moisturizer" not in {e["id"] for e in future.matching(sunscreen)}
