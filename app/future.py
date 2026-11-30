"""Skin Future — прогноз и симулятор изменений ухода; Skin Journey — объяснение динамики и контрольные точки.

Прогноз здесь не обещание результата: что может измениться, при каких условиях это изучали, через
сколько оценивать, что изменится в календаре. Сведения о действии — только из справочника
app/data/evidence.json с источниками. Процентов эффективности и гарантированных сроков нет.
"""
import json
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app import analogs, interpret, similar
from app import profile as profiles
from app.care import (PID, DayQuery, _fact_lines, _items, _product, connect, frequency, journey_stats, local_today,
                      simulate, when)

router = APIRouter(prefix="/api")
EVIDENCE = Path(__file__).resolve().parent / "data" / "evidence.json"
UNKNOWN = ("Скорость и выраженность результата у конкретного человека по составу не предсказать: концентрации, "
           "формула, регулярность и сама кожа различаются.",
           "Сроки ниже — длительность исследований, а не гарантия; если становится хуже, ждать срока не нужно.")

@lru_cache(maxsize=1)
def evidence() -> list[dict]:
    return json.loads(EVIDENCE.read_text(encoding="utf-8"))["entries"]

@router.get("/future/evidence")
def reference():
    return {"entries": evidence(), "notes": list(UNKNOWN)}

def matching(product: dict) -> list[dict]:
    """Записи справочника, относящиеся к активам средства (вещество должно работать как актив, не следы)."""
    f = similar.formula(product["name"], product["category"], product["composition"])
    codes = set(f.active_codes) | set(f.care)
    names = " ".join(n.lower() for k, n in f.names.items() if k in f.ingredients and f.ingredients[k] >= 0.3)
    out = []
    for e in evidence():
        if e.get("categories") and product["category"] not in e["categories"]:
            continue
        if product["category"] == "cleanser" and not e.get("rinse_off"):   # данные — о средствах без смывания
            continue
        hit = sorted(set(e.get("codes", [])) & codes) or [n for n in e.get("names", []) if n in names]
        if hit:
            stated = [f"{f.names[k]} {v}" for k, v in f.percent.items()]
            out.append({**e, "matched": hit, "stated": stated})
    return out

def _applicability(entry: dict, prof: profiles.Profile, product: dict) -> list[str]:
    notes = []
    if entry.get("concentration"):
        f = similar.formula(product["name"], product["category"], product["composition"])
        stated = [f"{f.names[k]} {v}" for k, v in f.percent.items() if k in f.actives]
        notes.append(f"В исследовании: {entry['concentration']}. "
                     + (f"На этикетке: {', '.join(stated)}." if stated else
                        "В этом средстве концентрация не указана — сопоставить нельзя."))
    wanted = set(entry.get("concerns", []))
    if prof.concerns:
        notes.append("Совпадает с вашими целями." if wanted & set(prof.concerns)
                     else "Ваши цели в профиле с этим действием не совпадают.")
    if entry.get("skin") and prof.skin_types and not set(entry["skin"]) & set(prof.skin_types):
        notes.append("Исследование касалось другого типа кожи.")
    if "sensitive" in prof.skin_types and set(entry.get("codes", [])) & {"retinoid", "aha", "bha", "bpo"}:
        notes.append("У вас чувствительная кожа: такие активы чаще раздражают, вводите их постепенно.")
    if entry.get("caution"):
        notes.append(entry["caution"])
    return notes

class Change(BaseModel):
    kind: str = Field(pattern="^(add|remove|frequency)$")
    product_id: int | None = None
    item_id: int | None = None
    min_gap_days: int | None = Field(None, ge=1, le=14)
    max_per_week: int | None = Field(None, ge=1, le=7)

class SimulateIn(DayQuery):
    change: Change

@router.post("/future/simulate")
def simulate_change(data: SimulateIn):
    today = local_today(data.today)
    c = data.change
    with connect() as conn:
        prof = profiles.load(conn, data.profile_id)
        with conn.cursor() as cur:
            bag = {r["id"]: r for r in _items(cur, data.profile_id)}
        conn.commit()
        if c.kind == "add":
            if not c.product_id:
                raise HTTPException(422, "Выберите средство.")
            product = _product(conn, c.product_id)
            calendar = simulate(conn, data.profile_id, today, add=[c.product_id])
        else:
            if c.item_id not in bag:
                raise HTTPException(404, "Этого средства нет в косметичке.")
            product = _product(conn, bag[c.item_id]["product_id"])
            if c.kind == "remove":
                calendar = simulate(conn, data.profile_id, today, remove=[c.item_id])
            else:
                if not (c.min_gap_days and c.max_per_week):
                    raise HTTPException(422, "Укажите новую частоту.")
                calendar = simulate(conn, data.profile_id, today,
                                    frequency={c.item_id: (c.min_gap_days, c.max_per_week)})
        conn.commit()
        found = matching(product)
        relevant = [e for e in found if not prof.concerns or set(e.get("concerns", [])) & set(prof.concerns)] or found
        entries = []
        for e in found:
            weeks = e.get("assess_weeks")
            entries.append({"id": e["id"], "title": e["title"], "effect": e["effect"], "conditions": e["conditions"],
                            "level": e["level"], "strength": [e["strength"][m] for m in e["matched"] if m in e.get("strength", {})],
                            "assess_text": e["assess_text"], "assess_weeks": weeks, "sources": e["sources"],
                            "applicability": _applicability(e, prof, product), "relevant": e in relevant})
        checkpoints = []
        if c.kind == "add":
            for e in relevant:
                weeks = e.get("assess_weeks")
                if weeks and weeks[0] <= 26:   # многолетнюю профилактику на контрольную точку не ставим
                    checkpoints.append({"date": (today + timedelta(weeks=weeks[0])).isoformat(),
                                        "title": f"{product['full']}: {e['title'].lower()} — первая оценка",
                                        "evidence_id": e["id"], "weeks": weeks[0]})
            checkpoints = sorted({x["date"] + x["evidence_id"]: x for x in checkpoints}.values(), key=lambda x: x["date"])[:3]
        fit = analogs.personal_fit(product, prof)
        summary = (f"Что известно о действии: {len(found)} {'запись' if len(found) == 1 else 'записи' if len(found) < 5 else 'записей'} справочника."
                   if found else "Для активов этого средства в справочнике нет проверенных данных — прогноз действия не даю.")
        return {"product": {"id": product["id"], "full": product["full"]}, "kind": c.kind, "summary": summary,
                "evidence": entries, "fit": fit, "calendar": calendar, "checkpoints": checkpoints,
                "unknown": list(UNKNOWN),
                "current": {"schedule": when(bag[c.item_id]["slot"], bag[c.item_id]["min_gap_days"],
                                             bag[c.item_id]["max_per_week"])} if c.item_id in bag else None,
                "proposed": frequency(c.min_gap_days, c.max_per_week) if c.kind == "frequency" else None}

class CheckpointIn(DayQuery):
    date: date
    title: str = Field(max_length=200)
    evidence_id: str | None = Field(None, max_length=40)

@router.post("/journey/checkpoints")
def add_checkpoint(data: CheckpointIn):
    today = local_today(data.today)
    if data.date <= today or data.date > today + timedelta(weeks=52):
        raise HTTPException(422, "Контрольная точка — в будущем, не дальше года.")
    if data.evidence_id and data.evidence_id not in {e["id"] for e in evidence()}:
        raise HTTPException(422, "Нет такой записи справочника.")
    with connect() as conn:
        profiles.ensure(conn, data.profile_id)
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO journey_checkpoints (profile_id, local_date, title, evidence_id, started_on)
                           VALUES (%s, %s, %s, %s, %s)""", (data.profile_id, data.date, data.title.strip(),
                                                            data.evidence_id, today))
        conn.commit()
        return checkpoints(data.profile_id, data.today)

@router.get("/journey/checkpoints")
def checkpoints(profile_id: str = Query(pattern=PID), today: str | None = None):
    day = local_today(today)
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""SELECT id, local_date, title, evidence_id, started_on FROM journey_checkpoints
                       WHERE profile_id = %s ORDER BY local_date, id""", (profile_id,))
        rows = cur.fetchall()
    titles = {e["id"]: e for e in evidence()}
    return [{"id": i, "date": d.isoformat(), "title": t, "started_on": s.isoformat(), "due": d <= day,
             "days_left": (d - day).days, "assess_text": titles[e]["assess_text"] if e in titles else None,
             "sources": titles[e]["sources"] if e in titles else []} for i, d, t, e, s in rows]

@router.delete("/journey/checkpoints/{checkpoint_id}")
def delete_checkpoint(checkpoint_id: int, profile_id: str = Query(pattern=PID)):
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM journey_checkpoints WHERE id = %s AND profile_id = %s", (checkpoint_id, profile_id))
            if not cur.rowcount:
                raise HTTPException(404, "Такой контрольной точки нет.")
        conn.commit()
    return {"ok": True}

JOURNEY_PROMPT = """Ты объясняешь клиенту динамику его кожи по дневнику. Пиши по-русски, просто и осторожно.
Используй только посчитанные данные. Не утверждай, что что-то вызвало симптом: по дневнику можно увидеть
только совпадения. Дни без отметки не считай днями без симптомов. Не ставь диагнозов.
summary — 2–3 предложения о том, что видно по данным и насколько их достаточно.
hypotheses — до трёх осторожных гипотез со словами «возможно» или «может», что стоит проверить дальше."""

@router.post("/journey/explain")
def explain_journey(data: DayQuery):
    today = local_today(data.today)
    with connect() as conn:
        stats = journey_stats(conn, data.profile_id, today)
        if not stats["observed"]:
            return {"available": False, "reason": "Отметок пока нет — объяснять нечего."}
        lines = _fact_lines(stats)
        result = stats["result"]
        if result["suspect"]:
            lines.append(f"Совпадение: симптомы не раз были в течение суток после "
                         f"{stats['names'][result['suspect']]['full']}.")
        return interpret.explain(conn, JOURNEY_PROMPT, "\n".join(lines), {"summary": "text", "hypotheses": "list"},
                                 forbid=(interpret.UNKNOWABLE, interpret.CAUSAL), hedged=("hypotheses",))
