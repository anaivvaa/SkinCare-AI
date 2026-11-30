"""Личный уход: профиль кожи, косметичка, дневник, прогресс, подбор по шагам, анализ состава, программы.

Подбор, составы и совместимость берутся из существующего движка (app/tools.py, app/analysis.py,
app/compatibility.py, app/similar.py): здесь он только вызывается. Расписание строит app/routine.py
по правилам из базы. Языковая модель в этих разделах не участвует: все тексты собираются из данных.
"""
import hashlib
import json
import logging
import re
from collections import Counter
from contextlib import contextmanager
from datetime import date, timedelta

import psycopg2
from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app import analysis, reply, routine, similar
from app import profile as profiles
from app.catalog import details, full_name
from app.db import get_connection
from app.routine import ALARM, Item, Rule, Step
from app.search import Concern, Group, Plan, norm
from app.text import canon
from app.tools import Toolbox

PID = r"^[A-Za-z0-9_-]{16,64}$"
HORIZON = 27          # на сколько дней вперёд хранится план
REFRESH = 13          # если план кончается раньше, он продлевается
# пороги «нормы» и «реакции»: согласовать со специалистом
REACTION = {"window": 7, "consecutive": 2, "severe": 3, "doctor_days": 4, "pause_days": 5}

COLORS = ("blue", "lilac", "peach", "mint", "lemon", "pink", "aqua")
SHAPES = {"cleanser": "tube", "toner": "bottle", "serum": "dropper", "moisturizer": "jar", "mask": "wide",
          "sunscreen": "pump"}
SHORT = {"cleanser": "Умывание", "toner": "Тоник", "serum": "Сыворотка", "moisturizer": "Крем", "sunscreen": "SPF",
         "mask": "Маска", "other": "Средство"}
ACTIVE_SHORT = {"niacinamide": "Ниацинамид", "azelaic": "Азелаин", "peptide": "Пептиды", "zinc": "Цинк",
                "brightening": "Осветляющая", "antioxidant": "Антиоксид."}
SLOT_TEXT = {"am": "утро", "pm": "вечер", "both": "утро и вечер"}
STATES = {"normal": "Норма", "oily": "Блеск", "breakout": "Высыпание", "dry": "Сухость", "redness": "Покраснение",
          "burning": "Жжение", "peeling": "Шелушение"}
STATE_ORDER = ("redness", "burning", "peeling", "breakout", "dry", "oily", "normal")
EXFOLIANT = re.compile(r"scrub|enzyme|exfoliat|peeling|скраб|энзим|пилинг")
SKIN_RU = {"oily": "жирная", "dry": "сухая", "combination": "комбинированная", "normal": "нормальная"}
SENSITIVITY_RU = {1: "низкая", 2: "средняя", 3: "высокая"}
PICK_STEPS = {3: (("cleanser", "Очищение"), ("moisturizer", "Крем"), ("sunscreen", "SPF")),
              5: (("cleanser", "Очищение"), ("toner", "Тонер"), ("serum", "Сыворотка"), ("moisturizer", "Крем"),
                  ("sunscreen", "SPF"))}
REPLACE_AVOID = {"retinoid": {"avoid_groups": ["retinoid"]}, "acid": {"avoid_groups": ["acid"]},
                 "exfoliant": {"avoid_groups": ["acid"]}, "vit_c": {"avoid_ingredients": ["ascorbic acid"]}}
# что показываем вместо «кожа в норме», если день не отмечен

router = APIRouter(prefix="/api")
log = logging.getLogger("skincare")


@contextmanager
def connect():
    conn = get_connection()
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------- общее
def _rows(cur, sql: str, params=None) -> list[dict]:
    cur.execute(sql, params)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def local_today(value: str | None) -> date:
    """«Сегодня» клиента: его дата важнее даты сервера, но не дальше суток от неё."""
    server = date.today()
    try:
        day = date.fromisoformat(value) if value else server
    except ValueError:
        raise HTTPException(422, "Неверная дата")
    return day if abs((day - server).days) <= 1 else server


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def frequency(gap: int, per_week: int) -> str:
    if per_week >= 7 and gap <= 1:
        return "каждый день"
    if gap == 2 and per_week >= 4:
        return "через день"
    if per_week == 1:
        return "1 раз в неделю"
    return f"{per_week} раза в неделю" if per_week < 5 else f"{per_week} раз в неделю"


def when(slot: str, gap: int, per_week: int) -> str:
    daily = per_week >= 7 and gap <= 1
    return SLOT_TEXT[slot] if daily else f"{SLOT_TEXT[slot]} · {frequency(gap, per_week)}"


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " и " + names[-1]


def group_rules(cur) -> dict[str, dict]:
    return {r["active_group"]: r for r in _rows(cur, "SELECT * FROM active_group_rules")}


def compat_rules(cur) -> list[Rule]:
    cur.execute("SELECT group_a, group_b, scope, severity, message FROM compat_rules ORDER BY group_a, group_b")
    return [Rule(*r) for r in cur.fetchall()]


# ---------------------------------------------------------------- средство: группа, подпись, форма
def describe(product: dict) -> dict:
    """Группы активов (все значимые, первая — самая сильная), короткая подпись баночки и форма.
    Активы в смываемом очищении и в SPF на частоту не влияют: такие средства — каждый день."""
    category = product["category"] or "other"
    formula = similar.formula(product["name"], category, product["composition"])
    codes = set(formula.active_codes)
    found = []
    if category not in ("cleanser", "sunscreen"):
        if "retinoid" in codes:
            found.append("retinoid")
        if codes & {"aha", "bha", "pha"}:
            found.append("acid")
        if EXFOLIANT.search(product["name"].lower()):
            found.append("exfoliant")
        if "vitamin_c" in codes:
            found.append("vit_c")
        if category == "mask":
            found.append("mask")
    group = found[0] if found else "base"
    if category == "mask":
        short = "Маска"
    elif group == "retinoid":
        short = "Ретинол" if any("retinol" == canon(i) for _, i, _ in product["composition"]) else "Ретиноид"
    elif group == "acid":
        short = next((x.upper() for x in ("bha", "aha", "pha") if x in codes), "Кислота")
    elif group == "vit_c":
        short = "Вит. C"
    elif category in ("serum", "toner") and product["composition"]:
        found_actives = analysis.actives(analysis.sections(product))
        short = next((ACTIVE_SHORT[c.code] for c in found_actives if c.code in ACTIVE_SHORT), SHORT[category])
    else:
        short = SHORT.get(category, "Средство")
    percents = {formula.names[k]: v for k, v in formula.percent.items() if k in formula.actives}
    return {"group": group, "groups": found or ["base"], "short": short, "shape": SHAPES.get(category, "bottle"),
            "percents": percents}


def _product(cur_conn, product_id: int) -> dict:
    product = details(cur_conn, product_id)
    if product is None:
        raise HTTPException(404, "Такого средства нет в базе")
    return product


# ---------------------------------------------------------------- профиль
class ProfileIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skin_type: str | None = Field(None, pattern="^(oily|dry|combination|normal)$")
    sensitivity: int | None = Field(None, ge=1, le=3)
    concerns: list[Concern] = Field(default_factory=list, max_length=7)
    avoid_groups: list[Group] = Field(default_factory=list, max_length=8)
    avoid_ingredients: list[str] = Field(default_factory=list, max_length=20)
    onboarded: bool = True


def profile_out(prof: profiles.Profile) -> dict:
    base = next((s for s in prof.skin_types if s in SKIN_RU), None)
    sensitivity = prof.sensitivity or (2 if "sensitive" in prof.skin_types else None)
    parts = [f"{SKIN_RU[base]} кожа" if base else "тип кожи не указан"]
    if sensitivity:
        parts.append(f"чувствительность {SENSITIVITY_RU[sensitivity]}")
    return {"skin_type": base, "sensitivity": sensitivity, "concerns": prof.concerns,
            "avoid_groups": prof.avoid_groups, "avoid_ingredients": prof.avoid_ingredients,
            "onboarded": prof.onboarded, "summary": ", ".join(parts)}


@router.get("/profile/{profile_id}")
def get_profile(profile_id: str = Path(pattern=PID)):
    with connect() as conn:
        return profile_out(profiles.load(conn, profile_id))


@router.put("/profile/{profile_id}")
def put_profile(data: ProfileIn, profile_id: str = Path(pattern=PID)):
    with connect() as conn:
        prof = profiles.load(conn, profile_id)
        skin_types = [data.skin_type] if data.skin_type else []
        if data.sensitivity and data.sensitivity >= 2:   # средняя и высокая: правила чувствительной кожи
            skin_types.append("sensitive")
        prof = prof.model_copy(update={
            "skin_types": skin_types, "sensitivity": data.sensitivity, "concerns": data.concerns,
            "avoid_groups": data.avoid_groups, "onboarded": data.onboarded,
            "avoid_ingredients": [x.strip()[:80] for x in data.avoid_ingredients if x.strip()]})
        profiles.save(conn, profile_id, prof)
        conn.commit()
        return profile_out(prof)


# ---------------------------------------------------------------- косметичка
BAG_SQL = """SELECT bi.*, p.name, p.category, COALESCE(b.name, '') AS brand
             FROM bag_items bi JOIN products p ON p.id = bi.product_id LEFT JOIN brands b ON b.id = p.brand_id
             WHERE bi.profile_id = %s AND bi.status = 'active' ORDER BY bi.created_at, bi.id"""


def _items(cur, profile_id: str, archived: bool = False) -> list[dict]:
    sql = BAG_SQL if not archived else BAG_SQL.replace("AND bi.status = 'active' ", "")
    rows = _rows(cur, sql, (profile_id,))
    for row in rows:
        row["full"] = full_name(row["brand"], row["name"])
    return rows


def _labels(conn, rows: list[dict]) -> dict[int, dict]:
    return {r["id"]: describe(_product(conn, r["product_id"])) for r in rows}


def bag_view(conn, profile_id: str, today: date) -> dict:
    with conn.cursor() as cur:
        rows = _items(cur, profile_id)
        rules, labels = compat_rules(cur), group_rules(cur)
        program = _program_row(cur, profile_id)
    conn.commit()
    looks = _labels(conn, rows)
    out = []
    for row in rows:
        badges = []
        expires = None
        if row["opened_at"] and row["pao_months"]:
            expiry = _add_months(row["opened_at"], row["pao_months"])
            expires = (expiry - today).days
            if expires < 0:
                badges.append({"text": "срок вышел", "level": "alert"})
            elif expires <= 30:
                badges.append({"text": "скоро срок", "level": "warn"})
        if row["remaining_pct"] <= 20:
            badges.append({"text": "мало", "level": "warn"})
        if row["paused_until"] and row["paused_until"] >= today:
            badges.append({"text": "пауза", "level": "info"})
        mine = _as_item(row, {})
        apart = [o["full"] for o in rows if o["id"] != row["id"] and mine.active
                 and any(r.severity == "block" and r.hits(mine, _as_item(o, {})) for r in rules)]
        rhythm = when(row["slot"], row["min_gap_days"], row["max_per_week"])
        look = looks[row["id"]]
        out.append({
            "id": row["id"], "product_id": row["product_id"], "brand": row["brand"], "name": row["name"],
            "full": row["full"], "category": row["category"], "kind": reply.CATEGORY.get(row["category"], "средство"),
            "short": looks[row["id"]]["short"], "shape": row["shape"], "color": row["color"],
            "group": row["active_group"],
            "group_label": " + ".join(labels[g]["label"] for g in mine.groups),
            "groups": list(mine.groups), "frequency_source": row["frequency_source"],
            "frequency_note": frequency_note(row, look),
            "slot": row["slot"], "min_gap_days": row["min_gap_days"], "max_per_week": row["max_per_week"],
            "daily": row["max_per_week"] >= 7 and row["min_gap_days"] <= 1, "schedule": rhythm,
            "opened_at": row["opened_at"], "pao_months": row["pao_months"], "expires_in_days": expires,
            "remaining_pct": row["remaining_pct"], "note": row["note"], "paused_until": row["paused_until"],
            "badges": badges, "apart_from": apart,
            "program": program["name"] if program and program["active_group"] == row["active_group"] else None})
    return {"items": out, "program": program and program["name"]}


def frequency_note(row: dict, look: dict) -> str | None:
    """Частоту активов нельзя вывести только из наличия вещества: говорим, откуда она взялась."""
    if row["active_group"] == "base":
        return None
    if row["frequency_source"] == "manufacturer":
        return "Частота по инструкции производителя."
    if row["frequency_source"] == "user":
        return "Частота задана вами."
    stated = ", ".join(k if v in k else f"{k} {v}" for k, v in look.get("percents", {}).items())
    return ("Стартовая частота по умолчанию для этой группы активов. Сверьте её с инструкцией производителя и "
            "переносимостью кожи: " + (f"на этикетке указано: {stated}." if stated else
                                         "концентрация в составе не указана, поэтому силу средства по списку не оценить."))


def _as_item(row: dict, strength: dict) -> Item:
    return Item(row["id"], row["category"], row["name"], row["active_group"], row["slot"], row["min_gap_days"],
                row["max_per_week"], strength.get(row["active_group"], 0), row["paused_until"],
                tuple(row.get("extra_groups") or ()))


def _add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year, month = day.year + month // 12, month % 12 + 1
    for last in (31, 30, 29, 28):
        try:
            return date(year, month, min(day.day, last))
        except ValueError:
            continue
    return day


def add_products(conn, profile_id: str, product_ids: list[int], today: date) -> dict:
    """Добавляет средства с частотой и временем по группе актива. Возвращает предупреждения."""
    profiles.ensure(conn, profile_id)
    warnings: list[str] = []
    added: list[int] = []
    with conn.cursor() as cur:
        present = _items(cur, profile_id)
        defaults = group_rules(cur)
    for product_id in dict.fromkeys(product_ids):
        if any(r["product_id"] == product_id for r in present):
            continue
        product = _product(conn, product_id)
        look = describe(product)
        rule = defaults[look["group"]]
        slot = "am" if product["category"] == "sunscreen" else rule["slot"]
        used = {r["color"] for r in present}
        prefer = ("lilac", "pink", "aqua") if look["group"] != "base" else ("blue", "peach", "mint", "lemon", "aqua")
        color = next((c for c in (*prefer, *COLORS) if c not in used), prefer[0])
        same = [r for r in present if look["group"] != "base" and r["active_group"] == look["group"]]
        if same:
            warnings.append(f"{product['full']}: это ещё одно средство группы «{rule['label']}», как "
                            f"{same[0]['full']}. В один день они не встанут.")
        twin = [r for r in present if r["category"] == product["category"] and look["group"] == "base"
                and r["active_group"] == "base" and product["category"] in routine.STAGES]
        if twin:
            warnings.append(f"{product['full']}: в косметичке уже есть {reply.CATEGORY[product['category']]} — "
                            f"{twin[0]['full']}. Второй такой же этап в один слот не ставлю: в календаре будет "
                            "первое, второе можно поставить на другое время в его настройках.")
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO bag_items (profile_id, product_id, color, shape, active_group, extra_groups,
                                                  slot, min_gap_days, max_per_week)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, created_at""",
                        (profile_id, product_id, color, look["shape"], look["group"], look["groups"][1:], slot,
                         rule["min_gap_days"], rule["max_per_week"]))
            new_id, created = cur.fetchone()
        added.append(new_id)
        present.append({"id": new_id, "product_id": product_id, "color": color, "active_group": look["group"],
                        "extra_groups": look["groups"][1:],
                        "category": product["category"], "full": product["full"], "created_at": created})
    if added:
        rebuild(conn, profile_id, today)
    return {"added": added, "warnings": warnings}


class BagAdd(BaseModel):
    profile_id: str = Field(pattern=PID)
    product_ids: list[int] = Field(min_length=1, max_length=12)
    replace_item_id: int | None = None   # заменить это средство косметички
    today: str | None = None


class BagPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(pattern=PID)
    today: str | None = None
    color: str | None = Field(None, pattern="^(blue|lilac|peach|mint|lemon|pink|aqua)$")
    slot: str | None = Field(None, pattern="^(am|pm|both)$")
    min_gap_days: int | None = Field(None, ge=1, le=14)
    max_per_week: int | None = Field(None, ge=1, le=7)
    opened_at: date | None = None
    clear_opened: bool = False
    pao_months: int | None = Field(None, ge=1, le=60)
    remaining_pct: int | None = Field(None, ge=0, le=100)
    note: str | None = Field(None, max_length=500)
    paused_until: date | None = None
    resume: bool = False
    frequency_source: str | None = Field(None, pattern="^(default|manufacturer|user)$")


@router.get("/bag")
def get_bag(profile_id: str = Query(pattern=PID), today: str | None = None):
    with connect() as conn:
        return bag_view(conn, profile_id, local_today(today))


@router.post("/bag")
def post_bag(data: BagAdd):
    with connect() as conn:
        if data.replace_item_id:
            with conn.cursor() as cur:
                _own_item(cur, data.profile_id, data.replace_item_id)
                cur.execute("UPDATE bag_items SET status = 'archived', archived_at = now() WHERE id = %s",
                            (data.replace_item_id,))
        result = add_products(conn, data.profile_id, data.product_ids, local_today(data.today))
        if data.replace_item_id and not result["added"]:
            rebuild(conn, data.profile_id, local_today(data.today))
        conn.commit()
        return {**result, **bag_view(conn, data.profile_id, local_today(data.today))}


def _own_item(cur, profile_id: str, item_id: int) -> dict:
    found = _rows(cur, "SELECT * FROM bag_items WHERE id = %s AND profile_id = %s AND status = 'active'",
                  (item_id, profile_id))
    if not found:
        raise HTTPException(404, "Этого средства нет в косметичке")
    return found[0]


@router.patch("/bag/{item_id}")
def patch_bag(item_id: int, data: BagPatch):
    today = local_today(data.today)
    changes = data.model_dump(exclude_unset=True, exclude={"profile_id", "today", "clear_opened", "resume"})
    if data.clear_opened:
        changes["opened_at"] = None
    if data.resume:
        changes["paused_until"] = None
    if ("min_gap_days" in changes or "max_per_week" in changes) and "frequency_source" not in changes:
        changes["frequency_source"] = "user"
    with connect() as conn:
        with conn.cursor() as cur:
            item = _own_item(cur, data.profile_id, item_id)
            if changes:
                cur.execute("UPDATE bag_items SET " + ", ".join(f"{k} = %({k})s" for k in changes)
                            + " WHERE id = %(id)s", {**changes, "id": item_id})
        if {"slot", "min_gap_days", "max_per_week", "paused_until"} & changes.keys() and \
                any(changes[k] != item[k] for k in changes if k in item):
            rebuild(conn, data.profile_id, today)
        conn.commit()
        return bag_view(conn, data.profile_id, today)


@router.delete("/bag/{item_id}")
def delete_bag(item_id: int, profile_id: str = Query(pattern=PID), today: str | None = None):
    """Средство уходит из косметички; прошлые отметки в дневнике остаются."""
    day = local_today(today)
    with connect() as conn:
        with conn.cursor() as cur:
            _own_item(cur, profile_id, item_id)
            cur.execute("UPDATE bag_items SET status = 'archived', archived_at = now() WHERE id = %s", (item_id,))
        rebuild(conn, profile_id, day)
        conn.commit()
        return bag_view(conn, profile_id, day)


# ---------------------------------------------------------------- расписание
def _program_row(cur, profile_id: str) -> dict | None:
    found = _rows(cur, """SELECT up.id, up.started_on, p.id AS program_id, p.name, p.active_group, p.phases, p.summary
                          FROM user_programs up JOIN programs p ON p.id = up.program_id
                          WHERE up.profile_id = %s AND up.status = 'active'""", (profile_id,))
    return found[0] if found else None


def _program(cur, profile_id: str, today: date) -> routine.Program | None:
    row = _program_row(cur, profile_id)
    if row is None:
        return None
    program = routine.Program(row["name"], row["active_group"], tuple(row["phases"]), row["started_on"])
    if today > program.end:   # программа завершена: достигнутая частота остаётся у средства
        last = program.phases[-1]
        if program.group and "max_per_week" in last:
            cur.execute("UPDATE bag_items SET min_gap_days = %s, max_per_week = %s WHERE profile_id = %s "
                        "AND status = 'active' AND active_group = %s",
                        (last["min_gap_days"], last["max_per_week"], profile_id, program.group))
        cur.execute("UPDATE user_programs SET status = 'done' WHERE id = %s", (row["id"],))
        return None
    return program


def _plan_items(cur, profile_id: str, archived: bool = False) -> dict[int, Item]:
    strength = {g: r["strength"] for g, r in group_rules(cur).items()}
    rows = _items(cur, profile_id, archived)
    for r in rows:
        if r["extra_groups"] is None:   # средства, добавленные до миграции 009
            groups = describe(details(cur.connection, r["product_id"]))["groups"]
            r["extra_groups"] = [g for g in groups if g != r["active_group"] and g != "base"]
            cur.execute("UPDATE bag_items SET extra_groups = %s WHERE id = %s", (r["extra_groups"], r["id"]))
    return {r["id"]: _as_item(r, strength) for r in rows}


def _rest_days(cur, profile_id: str) -> set[date]:
    cur.execute("SELECT local_date FROM skin_logs WHERE profile_id = %s AND states && %s",
                (profile_id, list(ALARM)))
    return {d + timedelta(days=k) for (d,) in cur.fetchall() for k in (0, 1)}


def _stored(cur, profile_id: str, start: date, end: date) -> list[dict]:
    return _rows(cur, """SELECT * FROM schedule_steps WHERE profile_id = %s AND local_date BETWEEN %s AND %s
                         ORDER BY local_date, slot, position""", (profile_id, start, end))


def _inputs(cur, profile_id: str, today: date) -> dict:
    """Всё, кроме средств и истории, от чего зависит план."""
    prof = _rows(cur, "SELECT concerns FROM user_profiles WHERE profile_id = %s", (profile_id,))
    return {"rules": compat_rules(cur), "rest": _rest_days(cur, profile_id),
            "program": _program(cur, profile_id, today), "concerns": prof[0]["concerns"] if prof else ()}


def _fresh(cur, profile_id: str, today: date, end: date):
    """План с today до end по текущим данным. Отмеченное и перенесённое вручную не двигается."""
    items = _plan_items(cur, profile_id)
    cur.execute("SELECT bag_item_id, local_date FROM schedule_steps WHERE profile_id = %s AND done_at IS NOT NULL",
                (profile_id,))
    history: dict[int, list[date]] = {}
    for item_id, day in cur.fetchall():
        history.setdefault(item_id, []).append(day)
    pins = [Step(r["local_date"], r["slot"], r["bag_item_id"], r["position"], r["reason_code"], r["reason_params"],
                 r["source"]) for r in _stored(cur, profile_id, today, end)
            if r["bag_item_id"] in items and (r["source"] == "manual" or r["done_at"] is not None)]
    given = _inputs(cur, profile_id, today)
    steps, notes = routine.build(list(items.values()), given["rules"], today, end, history, given["rest"],
                                 given["program"], pins, given["concerns"])
    return steps, notes, items


NEW = 10 ** 9   # условные id ещё не добавленных средств в симуляции


def simulate(conn, profile_id: str, today: date, add: list[int] = (), remove: list[int] = (),
             frequency: dict[int, tuple[int, int]] | None = None, days: int = 14) -> dict:
    """Что станет с календарём, если добавить, убрать или изменить средства. Ничего не записывает:
    обе версии плана строятся по одним и тем же правилам и отметкам, разница — только от изменения."""
    end = today + timedelta(days=days - 1)
    with conn.cursor() as cur:
        items = _plan_items(cur, profile_id)
        given = _inputs(cur, profile_id, today)
        defaults = group_rules(cur)
        history: dict[int, list[date]] = {}
        for r in _rows(cur, "SELECT bag_item_id, local_date FROM schedule_steps WHERE profile_id = %s "
                            "AND done_at IS NOT NULL", (profile_id,)):
            history.setdefault(r["bag_item_id"], []).append(r["local_date"])
        pins = [Step(r["local_date"], r["slot"], r["bag_item_id"], r["position"], r["reason_code"], r["reason_params"],
                     r["source"]) for r in _stored(cur, profile_id, today, end)
                if r["bag_item_id"] in items and (r["source"] == "manual" or r["done_at"] is not None)]
        names = {i: {"short": v["short"], "full": v["full"]} for i, v in _with_short(conn, _names(cur, profile_id)).items()}
        owned = {r["product_id"]: r["id"] for r in _items(cur, profile_id)}
    after_items = {k: v for k, v in items.items() if k not in set(remove)}
    for item_id, (gap, per) in (frequency or {}).items():
        if item_id in after_items:
            old = after_items[item_id]
            after_items[item_id] = Item(old.id, old.category, old.name, old.group, old.slot, gap, per, old.strength,
                                        old.paused_until, old.extra)
    warnings = []
    for n, product_id in enumerate(dict.fromkeys(add)):
        if product_id in owned:
            warnings.append(f"{names[owned[product_id]]['full']} уже в косметичке.")
            continue
        product = _product(conn, product_id)
        look = describe(product)
        rule = defaults[look["group"]]
        fake = NEW + n   # после существующих и в порядке добавления — как получат id настоящие записи
        after_items[fake] = Item(fake, product["category"], product["name"], look["group"],
                                 "am" if product["category"] == "sunscreen" else rule["slot"], rule["min_gap_days"],
                                 rule["max_per_week"], rule["strength"], None, tuple(look["groups"][1:]))
        names[fake] = {"short": look["short"], "full": product["full"]}
    args = dict(history=history, rest=given["rest"], program=given["program"], concerns=given["concerns"])
    before, _ = routine.build(list(items.values()), given["rules"], today, end,
                              pins=[p for p in pins if p.item in items], **args)
    after, notes = routine.build(list(after_items.values()), given["rules"], today, end,
                                 pins=[p for p in pins if p.item in after_items], **args)
    conn.commit()

    def dates(steps, item_id):
        return sorted({s.day for s in steps if s.item == item_id and not s.paused})

    changes = []
    for item_id in sorted({*items, *after_items}):
        old, new = dates(before, item_id), dates(after, item_id)
        name = names[item_id]["short"]
        show = ", ".join(routine.short_date(d) for d in new[:4])
        if item_id not in items:
            item = after_items[item_id]
            duplicate = any(n["code"] == "duplicate" and n["item"] == item_id for d in notes.values() for n in d)
            if duplicate and not new:
                changes.append({"item": item_id, "name": name, "kind": "duplicate",
                                "text": f"{name}: такой этап уже есть — второй в тот же слот не ставлю."})
            elif not new:
                why = next((n for d in notes.values() for n in d if n.get("item") == item_id), None)
                changes.append({"item": item_id, "name": name, "kind": "blocked",
                                "text": f"{name}: в ближайшие {days} дней места нет"
                                        + (f" — {why['message']}." if why and why.get("message") else ".")})
            else:
                changes.append({"item": item_id, "name": name, "kind": "added",
                                "text": f"{name}: {when(item.slot, item.min_gap, item.max_per_week)}"
                                        + ("" if item.daily else f"; ближайшие дни: {show}") + "."})
                if duplicate:
                    changes.append({"item": item_id, "name": name, "kind": "duplicate",
                                    "text": f"{name}: такой этап уже есть в части слотов — туда второй не ставлю."})
        elif item_id not in after_items:
            changes.append({"item": item_id, "name": name, "kind": "removed", "text": f"{name}: уйдёт из календаря."})
        elif old != new and not items[item_id].daily:
            reason = next((n["message"] for d in notes.values() for n in d
                           if n.get("item") == item_id and n["code"] == "shifted"), None)
            changes.append({"item": item_id, "name": name, "kind": "moved",
                            "text": f"{name}: было {', '.join(routine.short_date(d) for d in old[:4]) or '—'}, "
                                    f"станет {show or '—'}" + (f" ({reason})" if reason else "") + "."})
    return {"changes": changes, "warnings": warnings, "days": days,
            "unchanged": not changes}


class Preview(BaseModel):
    profile_id: str = Field(pattern=PID)
    product_ids: list[int] = Field(default_factory=list, max_length=12)
    replace_item_id: int | None = None
    today: str | None = None


@router.post("/bag/preview")
def bag_preview(data: Preview):
    """Предварительный вариант календаря перед добавлением или заменой: клиент подтверждает изменения."""
    today = local_today(data.today)
    with connect() as conn:
        profiles.ensure(conn, data.profile_id)
        conn.commit()
        if data.replace_item_id:
            with conn.cursor() as cur:
                _own_item(cur, data.profile_id, data.replace_item_id)
        result = simulate(conn, data.profile_id, today, data.product_ids,
                          [data.replace_item_id] if data.replace_item_id else [])
        conn.commit()
        return result


def rebuild(conn, profile_id: str, today: date) -> None:
    """Перестраивает план с сегодняшнего дня. Прошлое не трогает, отметки сегодняшнего дня сохраняет."""
    end = today + timedelta(days=HORIZON)
    with conn.cursor() as cur:
        steps, notes, _ = _fresh(cur, profile_id, today, end)
        cur.execute("""DELETE FROM schedule_steps s USING bag_items b
                       WHERE s.profile_id = %s AND s.local_date >= %s AND s.done_at IS NULL AND b.id = s.bag_item_id
                         AND (s.source <> 'manual' OR b.status <> 'active')""", (profile_id, today))
        _insert(cur, profile_id, steps)
        _save_notes(cur, profile_id, today, notes, end, reset=True)


def _insert(cur, profile_id: str, steps: list[Step]) -> None:
    for s in steps:
        cur.execute("""INSERT INTO schedule_steps (profile_id, bag_item_id, local_date, slot, position, source,
                                                   reason_code, reason_params)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (profile_id, local_date, slot, bag_item_id) DO UPDATE SET position = EXCLUDED.position""",
                    (profile_id, s.item, s.day, s.slot, s.position, s.source, s.reason, json.dumps(s.params)))


def _save_notes(cur, profile_id: str, start: date, notes: dict, end: date, reset: bool = False) -> None:
    cur.execute("SELECT notes FROM care_plans WHERE profile_id = %s", (profile_id,))
    row = cur.fetchone()
    kept = {k: v for k, v in (row[0] if row else {}).items() if k < start.isoformat()}
    kept.update({d.isoformat(): v for d, v in notes.items()})
    kept = {k: v for k, v in kept.items() if k >= (start - timedelta(days=60)).isoformat()}
    cur.execute("""INSERT INTO care_plans (profile_id, built_until, notes) VALUES (%s, %s, %s)
                   ON CONFLICT (profile_id) DO UPDATE SET built_until = EXCLUDED.built_until, notes = EXCLUDED.notes"""
                + (", dismissed = NULL" if reset else ""), (profile_id, end, json.dumps(kept)))


def ensure_plan(conn, profile_id: str, today: date) -> date | None:
    """План есть и тянется хотя бы на две недели вперёд. Возвращает последний день плана."""
    with conn.cursor() as cur:
        cur.execute("SELECT built_until FROM care_plans WHERE profile_id = %s", (profile_id,))
        row = cur.fetchone()
        built = row[0] if row else None
        cur.execute("SELECT count(*) FROM bag_items WHERE profile_id = %s AND status = 'active'", (profile_id,))
        has_items = cur.fetchone()[0] > 0
    if not has_items:
        return built
    if built is None or built < today:
        rebuild(conn, profile_id, today)
        return today + timedelta(days=HORIZON)
    if built < today + timedelta(days=REFRESH):    # продление: прошлые решения не меняются
        end = today + timedelta(days=HORIZON)
        with conn.cursor() as cur:
            items = _plan_items(cur, profile_id)
            history: dict[int, list[date]] = {}
            for r in _stored(cur, profile_id, today - timedelta(days=30), built):
                if r["done_at"] is not None or r["local_date"] >= today:
                    history.setdefault(r["bag_item_id"], []).append(r["local_date"])
            given = _inputs(cur, profile_id, today)
            steps, notes = routine.build(list(items.values()), given["rules"], built + timedelta(days=1), end,
                                         history, given["rest"], given["program"], concerns=given["concerns"])
            _insert(cur, profile_id, steps)
            _save_notes(cur, profile_id, built + timedelta(days=1), notes, end)
        return end
    return built


def _proposal(conn, profile_id: str, today: date, built: date | None) -> dict | None:
    """Чем свежий план отличается от сохранённого (обычно после пропущенного актива)."""
    if built is None or built < today:
        return None
    with conn.cursor() as cur:
        steps, _, items = _fresh(cur, profile_id, today, built)
        old = [Step(r["local_date"], r["slot"], r["bag_item_id"]) for r in _stored(cur, profile_id, today, built)
               if r["bag_item_id"] in items and r["reason_code"] != "paused"]
        names = _with_short(conn, _names(cur, profile_id))
        missed = {r["bag_item_id"]: r["local_date"] for r in _stored(cur, profile_id, today - timedelta(days=7),
                                                                      today - timedelta(days=1))
                  if r["done_at"] is None and r["reason_code"] != "paused"}
        cur.execute("SELECT dismissed FROM care_plans WHERE profile_id = %s", (profile_id,))
        dismissed = (cur.fetchone() or [None])[0]
    found = routine.moves(old, [s for s in steps if not s.paused], items)
    if not found:
        return {"moves": [], "signature": None, "summary": "План актуален: менять нечего."}
    lines = []
    for m in found[:6]:
        name = names[m["item"]]["short"]
        gone = [d for d in m["before"] if d not in m["after"]][:2]
        new = [d for d in m["after"] if d not in m["before"]][:2]
        why = f" — пропущен {routine.short_date(missed[m['item']])}" if m["item"] in missed else ""
        change = (f"было {', '.join(map(routine.short_date, gone))}" if gone else "") + \
                 ("; " if gone and new else "") + (f"станет {', '.join(map(routine.short_date, new))}" if new else "")
        lines.append({"item": m["item"], "name": name, "color": names[m["item"]]["color"],
                      "shape": names[m["item"]]["shape"], "from": [d.isoformat() for d in gone],
                      "to": [d.isoformat() for d in new], "text": f"{name}: {change}{why}."})
    signature = hashlib.sha1(json.dumps([[m["item"], [d.isoformat() for d in m["after"]]] for m in found])
                             .encode()).hexdigest()[:16]
    summary = ("Пропущен актив — интервалы съехали. Предлагаю сдвинуть:" if any(m["item"] in missed for m in found)
               else "По текущим отметкам и косметичке план выглядит так:")
    return {"moves": lines, "signature": signature, "summary": summary, "dismissed": signature == dismissed}


def _names(cur, profile_id: str) -> dict[int, dict]:
    rows = _items(cur, profile_id, archived=True)
    out = {}
    for r in rows:
        out[r["id"]] = {"full": r["full"], "color": r["color"], "shape": r["shape"], "group": r["active_group"],
                        "category": r["category"], "product_id": r["product_id"], "short": None}
    return out


def _with_short(conn, names: dict[int, dict]) -> dict[int, dict]:
    for item in names.values():
        if item["short"] is None:
            item["short"] = describe(_product(conn, item["product_id"]))["short"]
    return names


# ---------------------------------------------------------------- дневник
def _hint(day: date, today: date, entries: list[dict], notes: list[dict], names: dict, upcoming: dict | None,
          empty_bag: bool) -> str:
    if empty_bag and not entries:
        return "Косметичка пуста — подберите уход, и я расставлю средства по дням."
    if not entries:
        return "Плана на этот день не было." if day < today else "На этот день плана пока нет."
    lines = []
    if any(n["code"] == "rest" for n in notes):
        lines.append("После реакции кожи — день без активов: только барьерный уход.")
    later = []
    for note in notes:
        if note["code"] == "shifted" and note["item"] in names:
            later.append(f"{names[note['item']]['short']} — в другой день: {note['message']}.")
    paused = sorted({names[e["item"]]["short"] for e in entries if e["reason"] == "paused"})
    if paused:
        later.insert(0, f"На паузе: {', '.join(paused)}.")
    program_pause = sorted({names[n["item"]]["short"] for n in notes if n["code"] == "program_pause" and n["item"] in names})
    if program_pause:
        program = next(n["program"] for n in notes if n["code"] == "program_pause")
        later.insert(0, f"Программа «{program}»: {', '.join(program_pause)} пока не используем.")
    resting = any(n["code"] == "rest" for n in notes)
    actives = [e for e in entries if e["reason"] in (("manual",) if resting else ("active", "program", "manual"))
               and names[e["item"]]["group"] != "base"]
    seen = set()
    for e in actives:
        if e["item"] in seen:
            continue
        seen.add(e["item"])
        name = names[e["item"]]["short"]
        part = {"am": "утром", "pm": "вечером"}[e["slot"]]
        params = e["params"] or {}
        if e["reason"] == "program":
            lines.append(f"{part.capitalize()} {name} по программе «{params['program']}», неделя {params['week']}: "
                         f"{frequency(1, params['per_week'])}.")
        elif e["reason"] == "manual":
            lines.append(f"{name} {part} — вы перенесли сюда вручную.")
        elif params.get("after"):
            after = date.fromisoformat(params["after"])
            lines.append(f"{part.capitalize()} {name}: прошлый раз — {routine.short_date(after)}, "
                         f"интервал {params['gap']} дн. соблюдён.")
        else:
            lines.append(f"{part.capitalize()} {name} — первый раз: начните с небольшого количества.")
    lines += later
    if not actives and not lines:
        if upcoming:
            lines.append(f"День без активов: только база. Следующий — {upcoming['name']} {upcoming['when']}.")
        else:
            lines.append("Только базовый уход: активов в косметичке нет.")
    return " ".join(lines[:2])


def week_view(conn, profile_id: str, start: date, today: date) -> dict:
    built = ensure_plan(conn, profile_id, today)
    end = start + timedelta(days=6)
    with conn.cursor() as cur:
        stored = _stored(cur, profile_id, start - timedelta(days=14), end + timedelta(days=14))
        items = _plan_items(cur, profile_id, archived=True)
        rules = compat_rules(cur)
        names = _with_short(conn, _names(cur, profile_id)) if items else {}
        logs = {r["local_date"]: r for r in _rows(
            cur, "SELECT * FROM skin_logs WHERE profile_id = %s AND local_date BETWEEN %s AND %s",
            (profile_id, start, end))}
        cur.execute("SELECT notes FROM care_plans WHERE profile_id = %s", (profile_id,))
        row = cur.fetchone()
        notes = row[0] if row else {}
        cur.execute("SELECT count(*) FROM bag_items WHERE profile_id = %s AND status = 'active'", (profile_id,))
        bag_count = cur.fetchone()[0]
        program = _program_row(cur, profile_id)
    conn.commit()
    steps = [{"id": r["id"], "day": r["local_date"], "slot": r["slot"], "item": r["bag_item_id"],
              "position": r["position"], "reason": r["reason_code"], "params": r["reason_params"],
              "done": r["done_at"] is not None, "source": r["source"]} for r in stored]
    if built and end > built and bag_count:   # дальше сохранённого плана — предварительный вид
        with conn.cursor() as cur:
            history: dict[int, list[date]] = {}
            for s in steps:
                if s["done"] or s["day"] >= today:
                    history.setdefault(s["item"], []).append(s["day"])
            active = {k: v for k, v in items.items() if k in _plan_items(cur, profile_id)}
            given = _inputs(cur, profile_id, today)
            extra, extra_notes = routine.build(list(active.values()), rules, built + timedelta(days=1), end, history,
                                               given["rest"], given["program"], concerns=given["concerns"])
        conn.commit()
        steps += [{"id": None, "day": s.day, "slot": s.slot, "item": s.item, "position": s.position,
                   "reason": s.reason, "params": s.params, "done": False, "source": s.source} for s in extra]
        notes = {**notes, **{d.isoformat(): v for d, v in extra_notes.items()}}
    uses: dict[int, list[date]] = {}
    for s in steps:
        if s["done"] or s["day"] >= today:
            uses.setdefault(s["item"], []).append(s["day"])
    for v in uses.values():
        v.sort()
    upcoming_by_day = {}
    future_actives = sorted((s for s in steps if s["day"] >= start and s["reason"] in ("active", "program", "manual")
                             and names.get(s["item"], {}).get("group", "base") != "base"), key=lambda s: s["day"])
    days = []
    for n in range(7):
        day = start + timedelta(days=n)
        entries = [s for s in steps if s["day"] == day]
        trouble = routine.problems(day, [(items[e["item"]], e["slot"]) for e in entries if e["reason"] != "paused"],
                                   rules, uses) if day >= today else {}
        nxt = next((s for s in future_actives if s["day"] > day), None)
        upcoming_by_day[day] = nxt and {"name": names[nxt["item"]]["short"], "when": routine.short_date(nxt["day"])}
        slots = {}
        for slot in ("am", "pm"):
            jars = []
            for e in sorted((e for e in entries if e["slot"] == slot), key=lambda e: e["position"]):
                look = names[e["item"]]
                if e["reason"] == "paused":
                    state = "paused"
                elif e["done"]:
                    state = "done"
                elif e["item"] in trouble:
                    state = "conflict"
                elif day < today:
                    state = "missed"
                elif day > today:
                    state = "future"
                else:
                    state = "planned"
                jars.append({"id": e["id"], "item": e["item"], "name": look["full"], "short": look["short"],
                             "color": look["color"], "shape": look["shape"], "state": state,
                             "message": trouble.get(e["item"]) or (f"На паузе до {e['params'].get('until', '')}"
                                                                    if state == "paused" else None),
                             "can_mark": e["id"] is not None and day <= today and state != "paused",
                             "can_move": e["id"] is not None and day >= today and not e["done"]
                                         and state != "paused" and look["group"] != "base"})
            counted = [j for j in jars if j["state"] != "paused"]
            slots[slot] = {"jars": jars, "done": sum(j["state"] == "done" for j in counted), "total": len(counted)}
        log = logs.get(day)
        skin_states = log["states"] if log else []
        days.append({
            "date": day.isoformat(), "weekday": routine.WEEKDAYS[n], "number": day.day,
            "relation": "past" if day < today else "today" if day == today else "future",
            "slots": slots, "skin": {"states": skin_states, "severity": log["severity"] if log else None,
                                     "note": log["note"] if log else ""},
            "skin_label": STATES[min(skin_states, key=STATE_ORDER.index)] if skin_states else None,
            "alarm": bool(set(skin_states) & set(ALARM)),
            "hint": _hint(day, today, entries, notes.get(day.isoformat(), []), names, upcoming_by_day[day],
                          bag_count == 0)})
    proposal = _proposal(conn, profile_id, today, built) if bag_count else None
    conn.commit()
    return {"today": today.isoformat(), "week_start": start.isoformat(), "days": days, "bag_count": bag_count,
            "plan_until": built.isoformat() if built else None, "program": program and program["name"],
            "proposal": proposal if proposal and proposal["moves"] and not proposal["dismissed"] else None}


class DayQuery(BaseModel):
    profile_id: str = Field(pattern=PID)
    today: str | None = None


class Mark(DayQuery):
    done: bool


class Move(DayQuery):
    to: date


class SkinLog(DayQuery):
    states: list[str] = Field(default_factory=list, max_length=7)
    severity: int | None = Field(None, ge=1, le=3)
    note: str = Field("", max_length=500)


@router.get("/diary")
def get_diary(profile_id: str = Query(pattern=PID), week: date | None = None, today: str | None = None):
    day = local_today(today)
    with connect() as conn:
        return week_view(conn, profile_id, monday(week or day), day)


def _own_step(cur, profile_id: str, step_id: int) -> dict:
    found = _rows(cur, "SELECT * FROM schedule_steps WHERE id = %s AND profile_id = %s", (step_id, profile_id))
    if not found:
        raise HTTPException(404, "Такого шага в дневнике нет")
    return found[0]


@router.post("/diary/steps/{step_id}/mark")
def mark_step(step_id: int, data: Mark):
    today = local_today(data.today)
    with connect() as conn:
        with conn.cursor() as cur:
            step = _own_step(cur, data.profile_id, step_id)
            if step["local_date"] > today:
                raise HTTPException(409, "Будущий шаг отметить нельзя: его можно только перенести.")
            if step["reason_code"] == "paused":
                raise HTTPException(409, "Средство на паузе: сначала снимите паузу в косметичке.")
            cur.execute("UPDATE schedule_steps SET done_at = CASE WHEN %s THEN now() END WHERE id = %s",
                        (data.done, step_id))
        conn.commit()
        return week_view(conn, data.profile_id, monday(step["local_date"]), today)


@router.post("/diary/steps/{step_id}/move")
def move_step(step_id: int, data: Move):
    """Ручной перенос актива на другой день: запрещённые сочетания не пропускаем, остальное — с предупреждением."""
    today = local_today(data.today)
    with connect() as conn:
        with conn.cursor() as cur:
            step = _own_step(cur, data.profile_id, step_id)
            items = _plan_items(cur, data.profile_id)
            item = items.get(step["bag_item_id"])
            cur.execute("SELECT built_until FROM care_plans WHERE profile_id = %s", (data.profile_id,))
            built = (cur.fetchone() or [None])[0]
            if item is None or step["done_at"] is not None or step["local_date"] < today:
                raise HTTPException(409, "Этот шаг уже не перенести.")
            if data.to < today or built is None or data.to > built:
                raise HTTPException(409, "Перенести можно на сегодня или на день в пределах плана.")
            if data.to == step["local_date"]:
                return week_view(conn, data.profile_id, monday(data.to), today)
            target = [r for r in _stored(cur, data.profile_id, data.to, data.to)]
            if any(r["bag_item_id"] == item.id and r["slot"] == step["slot"] for r in target):
                raise HTTPException(409, "В этот день средство уже стоит.")
            others = [(items[r["bag_item_id"]], r["slot"]) for r in target
                      if r["bag_item_id"] in items and r["reason_code"] != "paused"]
            hit = routine.blocking(compat_rules(cur), item, (step["slot"],), [(i, (s,)) for i, s in others])
            if hit:
                raise HTTPException(409, f"Не получится: {hit[1].message} ({_names(cur, data.profile_id)[hit[0].id]['full']}).")
            if item.paused(data.to):
                raise HTTPException(409, "Средство в этот день на паузе.")
            if item.stage and any(items[i].stage == item.stage and s == step["slot"] for i, s in
                                  ((i.id, s) for i, s in others)):
                raise HTTPException(409, "В этом слоте уже стоит такой же этап ухода.")
            # интервал и лимит в неделю — относительно отмеченных и закреплённых вручную применений
            fixed = sorted(r["local_date"] for r in _rows(
                cur, """SELECT local_date FROM schedule_steps WHERE profile_id = %s AND bag_item_id = %s AND id <> %s
                        AND (done_at IS NOT NULL OR source = 'manual')""", (data.profile_id, item.id, step_id)))
            close = [d for d in fixed if abs((d - data.to).days) < item.min_gap]
            if close:
                raise HTTPException(409, f"Слишком близко к применению {routine.short_date(close[0])}: "
                                         f"между применениями нужно не меньше {item.min_gap} дн.")
            for start in (data.to - timedelta(days=k) for k in range(7)):
                if sum(start <= d < start + timedelta(days=7) for d in [*fixed, data.to]) > item.max_per_week:
                    raise HTTPException(409, f"Так получится больше {item.max_per_week} применений за неделю.")
            cur.execute("""UPDATE schedule_steps SET local_date = %s, source = 'manual', reason_code = 'manual',
                                  reason_params = '{}', position = 99 WHERE id = %s""", (data.to, step_id))
            for (day,) in ((step["local_date"],), (data.to,)):   # порядок нанесения в обоих днях
                same = sorted(_stored(cur, data.profile_id, day, day), key=lambda r: (
                    r["slot"], routine.ORDER.get(items[r["bag_item_id"]].category or "other", 5) if r["bag_item_id"] in items else 9,
                    routine.texture(items[r["bag_item_id"]].name) if r["bag_item_id"] in items else 9))
                for slot in ("am", "pm"):
                    for n, r in enumerate((r for r in same if r["slot"] == slot), 1):
                        cur.execute("UPDATE schedule_steps SET position = %s WHERE id = %s", (n, r["id"]))
        rebuild(conn, data.profile_id, today)   # следующие применения подстраиваются под перенос
        conn.commit()
        return week_view(conn, data.profile_id, monday(data.to), today)


@router.put("/diary/days/{day}/skin")
def put_skin(day: date, data: SkinLog):
    today = local_today(data.today)
    if day > today:
        raise HTTPException(409, "Состояние кожи отмечают за сегодня или прошлые дни.")
    states = [s for s in dict.fromkeys(data.states) if s in STATES]
    if len(states) > 1:
        states = [s for s in states if s != "normal"]
    with connect() as conn:
        profiles.ensure(conn, data.profile_id)
        with conn.cursor() as cur:
            cur.execute("SELECT states FROM skin_logs WHERE profile_id = %s AND local_date = %s", (data.profile_id, day))
            before = (cur.fetchone() or [[]])[0]
            if states:
                cur.execute("""INSERT INTO skin_logs (profile_id, local_date, states, severity, note)
                               VALUES (%s, %s, %s, %s, %s) ON CONFLICT (profile_id, local_date) DO UPDATE
                               SET states = EXCLUDED.states, severity = EXCLUDED.severity, note = EXCLUDED.note""",
                            (data.profile_id, day, states, None if states == ["normal"] else data.severity or 1,
                             data.note.strip()))
            else:
                cur.execute("DELETE FROM skin_logs WHERE profile_id = %s AND local_date = %s", (data.profile_id, day))
        if bool(set(before) & set(ALARM)) != bool(set(states) & set(ALARM)) and day >= today - timedelta(days=1):
            rebuild(conn, data.profile_id, today)   # день реакции и следующий — без активов
        conn.commit()
        return week_view(conn, data.profile_id, monday(day), today)


@router.post("/diary/rebuild/preview")
def rebuild_preview(data: DayQuery):
    today = local_today(data.today)
    with connect() as conn:
        built = ensure_plan(conn, data.profile_id, today)
        proposal = _proposal(conn, data.profile_id, today, built)
        conn.commit()
        return proposal or {"moves": [], "summary": "Косметичка пуста — перестраивать нечего."}


@router.post("/diary/rebuild/apply")
def rebuild_apply(data: DayQuery):
    today = local_today(data.today)
    with connect() as conn:
        rebuild(conn, data.profile_id, today)
        conn.commit()
        return week_view(conn, data.profile_id, monday(today), today)


class Dismiss(DayQuery):
    signature: str = Field(max_length=32)


@router.post("/diary/rebuild/dismiss")
def rebuild_dismiss(data: Dismiss):
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE care_plans SET dismissed = %s WHERE profile_id = %s", (data.signature, data.profile_id))
        conn.commit()
        return {"ok": True}


# ---------------------------------------------------------------- сегодня: шапка консультанта и вопрос в чате
def today_summary(conn, profile_id: str, today: date) -> dict:
    view = week_view(conn, profile_id, monday(today), today)
    day = next(d for d in view["days"] if d["date"] == today.isoformat())
    return {"bag_count": view["bag_count"], "slots": {k: {"done": v["done"], "total": v["total"]}
                                                    for k, v in day["slots"].items()},
            "skin": day["skin_label"], "alarm": day["alarm"], "hint": day["hint"]}


@router.get("/today")
def get_today(profile_id: str = Query(pattern=PID), today: str | None = None):
    with connect() as conn:
        return today_summary(conn, profile_id, local_today(today))


TODAY_QUESTION = re.compile(r"что (?:мне )?(?:нанести|наносить|делать|использовать)(?: мне)? сегодня"
                            r"|(?:мой )?план (?:ухода )?на сегодня|что сегодня (?:нанести|наносить|по плану)")


def today_events(conn, profile_id: str, today: date) -> list[dict]:
    """Ответ консультанта на «что нанести сегодня»: из дневника, а не из догадок модели."""
    view = week_view(conn, profile_id, monday(today), today)
    day = next(d for d in view["days"] if d["date"] == today.isoformat())
    if not view["bag_count"]:
        return [reply.text("Ваша косметичка пока пуста, поэтому плана на сегодня нет. Подберите уход — "
                           "я расставлю средства по дням."), reply.choices("", [("Составить уход", "составь уход")])]
    slots = [{"title": title, "steps": [{"step": f"{n}. {j['short']}" + (" ✓" if j["state"] == "done" else ""),
                                         "name": j["name"] + (" (на паузе)" if j["state"] == "paused" else "")}
                                        for n, j in enumerate(day["slots"][key]["jars"], 1)]}
             for key, title in (("am", "Утро"), ("pm", "Вечер")) if day["slots"][key]["jars"]]
    out = [reply.text(day["hint"])]
    if slots:
        out.append(reply.block("routine", slots=slots))
    out.append(reply.note("Отмечайте нанесённое в разделе «Дневник»."))
    return out


# ---------------------------------------------------------------- прогресс и реакции
MIN_OBSERVED = 4      # меньше отметок за период — сравнивать периоды нельзя
NOTICEABLE = 0.25     # разница долей дней с симптомом, которую называем заметной


def _assess(cur, profile_id: str, today: date) -> dict:
    """Реакция за последние дни. Связь со средством — только «возможная» и только при повторении:
    симптом после применения хотя бы дважды и не реже, чем без него."""
    window = today - timedelta(days=REACTION["window"] - 1)
    logs = {r["local_date"]: r for r in _rows(
        cur, "SELECT * FROM skin_logs WHERE profile_id = %s AND local_date BETWEEN %s AND %s",
        (profile_id, window, today))}
    alarm = sorted(d for d, r in logs.items() if set(r["states"]) & set(ALARM))
    consecutive = any((alarm[n + 1] - alarm[n]).days == 1 for n in range(len(alarm) - 1))
    severe = any((logs[d]["severity"] or 1) >= REACTION["severe"] for d in alarm)
    reaction = bool(alarm) and (consecutive or severe)
    done = _rows(cur, """SELECT s.bag_item_id, s.local_date FROM schedule_steps s JOIN bag_items b ON b.id = s.bag_item_id
                         WHERE s.profile_id = %s AND s.done_at IS NOT NULL AND b.active_group <> 'base'
                           AND s.local_date BETWEEN %s AND %s""", (profile_id, window - timedelta(days=1), today))
    active_ids = {r["id"] for r in _items(cur, profile_id)}
    links = []
    for item_id in sorted({r["bag_item_id"] for r in done} & active_ids):
        used = {r["local_date"] for r in done if r["bag_item_id"] == item_id}
        after = [d for d in logs if any(0 <= (d - u).days <= 1 for u in used)]   # наблюдения после применения
        other = [d for d in logs if d not in after]
        hit = [d for d in after if d in alarm]
        rate_after = len(hit) / len(after) if after else 0
        rate_other = len([d for d in other if d in alarm]) / len(other) if other else 0
        if len(hit) >= 2 and rate_after > rate_other:
            links.append((len(hit), rate_after - rate_other, item_id))
        elif hit:
            links.append((0, 0, item_id))   # совпадение было, но одного раза мало
    links.sort(key=lambda x: (-x[0], -x[1], x[2]))
    suspect = links[0][2] if links and links[0][0] else None
    coincided = [i for _, _, i in links]
    symptoms = Counter(s for d in alarm for s in logs[d]["states"] if s in ALARM)
    return {"reaction": reaction, "alarm_days": alarm, "severe": severe, "suspect": suspect, "coincided": coincided,
            "symptoms": symptoms, "logged": len(logs), "doctor": severe or len(alarm) >= REACTION["doctor_days"]}


def _period(logs: dict, start: date, end: date, today: date) -> dict:
    days = [start + timedelta(days=n) for n in range((min(end, today) - start).days + 1)]
    seen = [d for d in days if d in logs]
    rates = {}
    for state in STATES:
        hit = [d for d in seen if state in logs[d]["states"]]
        rates[state] = {"days": len(hit), "rate": len(hit) / len(seen) if seen else None,
                        "severity": round(sum(logs[d]["severity"] or 1 for d in hit) / len(hit), 1) if hit else None}
    return {"start": start, "end": end, "elapsed": len(days), "observed": len(seen), "rates": rates}


def journey_stats(conn, profile_id: str, today: date) -> dict:
    """Рассчитанная динамика за 4 недели: только то, что следует из отметок."""
    start = monday(today) - timedelta(weeks=3)
    with conn.cursor() as cur:
        logs = {r["local_date"]: r for r in _rows(
            cur, "SELECT * FROM skin_logs WHERE profile_id = %s AND local_date BETWEEN %s AND %s",
            (profile_id, start, today))}
        steps = _stored(cur, profile_id, start, today)
        names = _names(cur, profile_id)
        changes = _rows(cur, """SELECT bi.id, bi.created_at::date AS added, bi.archived_at::date AS removed
                                FROM bag_items bi WHERE bi.profile_id = %s
                                  AND (bi.created_at::date > %s OR bi.archived_at::date >= %s)""",
                        (profile_id, start, start))
        programs = _rows(cur, """SELECT p.name, up.started_on FROM user_programs up JOIN programs p ON p.id = up.program_id
                                 WHERE up.profile_id = %s AND up.started_on BETWEEN %s AND %s""", (profile_id, start, today))
        result = _assess(cur, profile_id, today)
        cur.execute("""SELECT LEAST((SELECT MIN(created_at)::date FROM bag_items WHERE profile_id = %s),
                                    (SELECT MIN(local_date) FROM skin_logs WHERE profile_id = %s))""", (profile_id, profile_id))
        began = cur.fetchone()[0]
    conn.commit()
    names = _with_short(conn, names)
    first = _period(logs, start, start + timedelta(days=13), today)
    second = _period(logs, start + timedelta(days=14), start + timedelta(days=27), today)
    trends = []
    comparable = first["observed"] >= MIN_OBSERVED and second["observed"] >= MIN_OBSERVED
    for state in ("oily", "breakout", "dry", "redness", "burning", "peeling"):
        a, b = first["rates"][state], second["rates"][state]
        if not (a["days"] or b["days"]):
            continue
        if not comparable:
            trend = "мало данных"
        elif b["rate"] - a["rate"] >= NOTICEABLE:
            trend = "чаще"
        elif a["rate"] - b["rate"] >= NOTICEABLE:
            trend = "реже"
        else:
            trend = "без заметной разницы"
        trends.append({"state": state, "label": STATES[state], "trend": trend,
                       "first": {"days": a["days"], "observed": first["observed"], "severity": a["severity"]},
                       "second": {"days": b["days"], "observed": second["observed"], "severity": b["severity"]}})
    past = [s for s in steps if s["local_date"] < today and s["reason_code"] != "paused"]
    adherence = {}
    for slot in ("am", "pm"):
        planned = {s["local_date"] for s in past if s["slot"] == slot}
        full = {d for d in planned if all(s["done_at"] for s in past if s["local_date"] == d and s["slot"] == slot)}
        adherence[slot] = {"planned": len(planned), "full": len(full)}
    per_product = []
    for item_id in sorted({s["bag_item_id"] for s in past}):
        if names[item_id]["group"] == "base":
            continue
        planned = [s for s in past if s["bag_item_id"] == item_id]
        per_product.append({"name": names[item_id]["short"], "planned": len(planned),
                            "done": sum(1 for s in planned if s["done_at"])})
    events = []
    for c in changes:
        if c["added"] and c["added"] > start:
            events.append({"date": c["added"].isoformat(), "text": f"добавлено: {names[c['id']]['full']}"})
        if c["removed"]:
            events.append({"date": c["removed"].isoformat(), "text": f"убрано: {names[c['id']]['full']}"})
    events += [{"date": p["started_on"].isoformat(), "text": f"начата программа «{p['name']}»"} for p in programs]
    events.sort(key=lambda e: e["date"])
    # пропусками считаются только дни с начала ведения дневника, а не до него
    elapsed = (today - max(start, began or today)).days + 1
    return {"start": start, "logs": logs, "first": first, "second": second, "comparable": comparable,
            "trends": trends, "adherence": adherence, "per_product": per_product, "events": events,
            "observed": len(logs), "elapsed": elapsed, "missing": elapsed - len(logs), "result": result,
            "names": names}


def _fact_lines(stats: dict, with_events: bool = True) -> list[str]:
    """Посчитанное — простыми фразами; это и вывод на экран, и данные для объяснения моделью."""
    lines = [f"Отмечено дней: {stats['observed']} из {stats['elapsed']}; без отметки: {stats['missing']} "
             "(дни без отметки не считаются днями без симптомов)."]
    first, second = stats["first"], stats["second"]
    if not stats["comparable"]:
        lines.append(f"Для сравнения двух периодов нужно хотя бы {MIN_OBSERVED} отметки в каждом: сейчас "
                     f"{first['observed']} и {second['observed']}.")
    for t in stats["trends"]:
        a, b = t["first"], t["second"]
        part = (f"{t['label']}: {a['days']} из {a['observed']} отмеченных дней в первые две недели, "
                f"{b['days']} из {b['observed']} — в последние")
        if t["trend"] in ("чаще", "реже"):
            part += f" ({t['trend']})"
        elif t["trend"] == "без заметной разницы":
            part += " (без заметной разницы)"
        lines.append(part + ".")
    for slot, title in (("am", "Утренний"), ("pm", "Вечерний")):
        a = stats["adherence"][slot]
        if a["planned"] >= 3:
            lines.append(f"{title} уход выполнен полностью в {a['full']} из {a['planned']} дней.")
    for p in stats["per_product"]:
        if p["planned"]:
            lines.append(f"{p['name']}: нанесено {p['done']} из {p['planned']} запланированных раз.")
    if stats["events"] and with_events:
        lines.append("Изменения ухода за период: " + "; ".join(f"{e['date']} — {e['text']}" for e in stats["events"][:5])
                     + ". Эффект изменений, сделанных одновременно, по отметкам не разделить.")
    return lines


def progress_view(conn, profile_id: str, today: date) -> dict:
    stats = journey_stats(conn, profile_id, today)
    logs, names, result, start = stats["logs"], stats["names"], stats["result"], stats["start"]
    with conn.cursor() as cur:
        items = {r["id"]: r for r in _items(cur, profile_id)}
    conn.commit()
    tracked = today - timedelta(days=stats["elapsed"] - 1)
    weeks = []
    for w in range(4):
        row = []
        for n in range(7):
            day = start + timedelta(days=7 * w + n)
            states = logs[day]["states"] if day in logs else []
            row.append({"date": day.isoformat(), "future": day > today, "states": states,
                        "missing": tracked <= day <= today and day not in logs,
                        "state": min(states, key=STATE_ORDER.index) if states else None,
                        "severity": logs[day]["severity"] if day in logs else None,
                        "label": ", ".join(STATES[s].lower() for s in states)})
        weeks.append({"label": f"Неделя {w + 1}", "days": row})
    insights = _fact_lines(stats, with_events=False)   # изменения ухода показаны отдельным списком
    suspect = result["suspect"]
    symptoms = ", ".join(STATES[s].lower() for s in result["symptoms"])
    if result["reaction"]:
        if suspect:
            text = (f"Симптомы не раз появлялись в течение суток после {names[suspect]['full']}. Это совпадение по "
                    "отметкам, а не доказанная причина.")
        elif result["coincided"]:
            text = ("Симптом был после применения актива, но один раз — этого мало, чтобы связать его со средством. "
                    "Отмечайте кожу ещё несколько дней.")
        else:
            text = "По отметкам связи с активами не видно: возможно, причина вне ухода."
        banner = {"status": "reaction", "title": f"Есть реакция: {symptoms}", "text": text}
    elif result["alarm_days"]:
        banner = {"status": "watch", "title": "Были единичные симптомы — наблюдаем",
                  "text": f"За неделю: {symptoms} — {len(result['alarm_days'])} дн., не подряд и не сильно. "
                          "Уход оставляем, отмечайте кожу ещё несколько дней."}
    elif result["logged"] >= MIN_OBSERVED:
        banner = {"status": "normal", "title": "Тревожных симптомов за неделю не отмечено",
                  "text": f"Отмечено {result['logged']} из {REACTION['window']} дней. Текущий уход остаётся."}
    elif result["logged"]:
        banner = {"status": "empty", "title": "Пока мало отметок",
                  "text": f"За неделю отмечено {result['logged']} дн. Для оценки нужно хотя бы {MIN_OBSERVED}: "
                          "дни без отметки я не считаю спокойными."}
    else:
        banner = {"status": "empty", "title": "Пока мало данных",
                  "text": "Отмечайте, как ведёт себя кожа: здесь появится оценка и выводы."}
    alternatives = []
    if result["reaction"]:
        until = today + timedelta(days=REACTION["pause_days"] - 1)
        alternatives.append({"kind": "pause", "title": f"Пауза {REACTION['pause_days']} дней",
                             "text": f"Все активы на паузе до {routine.short_date(until)}: в календаре только "
                                     "очищение, крем и SPF."})
        if suspect:
            item = items[suspect]
            gap, per = min(14, item["min_gap_days"] + 1), max(1, item["max_per_week"] - 1)
            if item["max_per_week"] > 1:
                alternatives.append({"kind": "reduce", "title": "Реже",
                                     "text": f"{names[suspect]['short']}: {frequency(item['min_gap_days'], item['max_per_week'])}"
                                             f" → {frequency(gap, per)}."})
            products = _replacements(conn, profile_id, item)
            alternatives.append({"kind": "replace", "title": "Заменить",
                                 "text": f"Похожие средства без группы «{_group_label(conn, item['active_group'])}»."
                                 if products else "Подходящей замены в базе не нашлось.",
                                 "products": products})
    return {"banner": banner, "weeks": weeks, "insights": insights[:8], "alternatives": alternatives,
            "doctor": result["doctor"] and result["reaction"], "suspect": suspect,
            "coverage": {"observed": stats["observed"], "elapsed": stats["elapsed"], "missing": stats["missing"]},
            "trends": stats["trends"], "events": stats["events"], "comparable": stats["comparable"]}


def _group_label(conn, group: str) -> str:
    with conn.cursor() as cur:
        label = group_rules(cur)[group]["label"]
    conn.commit()
    return label


def _replacements(conn, profile_id: str, item: dict) -> list[dict]:
    with conn.cursor() as cur:
        owned = [r["product_id"] for r in _items(cur, profile_id)]
    conn.commit()
    plan = Plan(category=item["category"], limit=3, exclude_ids=owned, **REPLACE_AVOID.get(item["active_group"], {}))
    found = Toolbox(conn, profile_id).search_products(plan).products
    return [{"id": p["id"], "brand": p["brand"], "name": p["name"]} for p in found[:3]]


@router.get("/progress")
def get_progress(profile_id: str = Query(pattern=PID), today: str | None = None):
    with connect() as conn:
        return progress_view(conn, profile_id, local_today(today))


class Apply(DayQuery):
    kind: str = Field(pattern="^(pause|reduce|replace)$")
    product_id: int | None = None


@router.post("/progress/apply")
def apply_alternative(data: Apply):
    today = local_today(data.today)
    with connect() as conn:
        with conn.cursor() as cur:
            result = _assess(cur, data.profile_id, today)
            suspect = result["suspect"]
            if not result["reaction"]:
                raise HTTPException(409, "Реакции сейчас нет: менять уход не нужно.")
            if data.kind == "pause":
                cur.execute("UPDATE bag_items SET paused_until = %s WHERE profile_id = %s AND status = 'active' "
                            "AND active_group <> 'base'",
                            (today + timedelta(days=REACTION["pause_days"] - 1), data.profile_id))
            elif suspect is None:
                raise HTTPException(409, "По отметкам нельзя связать реакцию с конкретным средством: "
                                         "остаётся пауза активов.")
            elif data.kind == "reduce":
                if _items(cur, data.profile_id) and next(i for i in _items(cur, data.profile_id)
                                                         if i["id"] == suspect)["max_per_week"] <= 1:
                    raise HTTPException(409, "Реже уже некуда: остаются пауза или замена.")
                cur.execute("UPDATE bag_items SET min_gap_days = LEAST(14, min_gap_days + 1), "
                            "max_per_week = GREATEST(1, max_per_week - 1) WHERE id = %s", (suspect,))
        if data.kind == "replace" and suspect is not None:
            with conn.cursor() as cur:
                item = _items(cur, data.profile_id)
            allowed = [p["id"] for p in _replacements(conn, data.profile_id, next(i for i in item if i["id"] == suspect))]
            if data.product_id not in allowed:
                raise HTTPException(409, "Выберите одну из предложенных замен.")
            add_products(conn, data.profile_id, [data.product_id], today)
            with conn.cursor() as cur:
                cur.execute("UPDATE bag_items SET status = 'archived', archived_at = now() WHERE id = %s", (suspect,))
        rebuild(conn, data.profile_id, today)
        conn.commit()
        return progress_view(conn, data.profile_id, today)


# ---------------------------------------------------------------- подбор по шагам и программы
class PickIn(BaseModel):
    profile_id: str | None = Field(None, pattern=PID)
    concerns: list[Concern] = Field(default_factory=list, max_length=7)
    shine: bool = False
    steps: int = Field(5, ge=3, le=5)


@router.post("/pick")
def pick(data: PickIn):
    with connect() as conn:
        prof = profiles.load(conn, data.profile_id) if data.profile_id else profiles.Profile()
        skin_types = list(prof.skin_types)
        if data.shine:
            skin_types = ["oily", *(s for s in skin_types if s == "sensitive")]
        concerns = list(dict.fromkeys([*data.concerns]))
        with conn.cursor() as cur:
            owned = {r["product_id"] for r in _items(cur, data.profile_id)} if data.profile_id else set()
            defaults = group_rules(cur)
        conn.commit()
        tools = Toolbox(conn, data.profile_id)
        out = []
        for category, title in PICK_STEPS[5 if data.steps >= 5 else 3]:
            plan = Plan(category=category, skin_types=skin_types, concerns=concerns, limit=3)
            options = []
            for card in tools.search_products(plan, routine=True).products[:3]:
                product = _product(conn, card["id"])
                look = describe(product)
                rule = defaults[look["group"]]
                slot = "am" if category == "sunscreen" else rule["slot"]
                plus = (card.get("fit") or {}).get("plus") or []
                why = plus[0].split(": ", 1)[-1] if plus else (
                    "Ключевое: " + ", ".join(card["actives"][:3]) if card["actives"] else "Базовый уход без лишнего")
                options.append({"id": card["id"], "brand": card["brand"], "name": card["name"],
                                "why": why[:1].upper() + why[1:], "schedule": when(slot, rule["min_gap_days"],
                                                                                    rule["max_per_week"]),
                                "in_bag": card["id"] in owned})
            out.append({"category": category, "title": title, "options": options})
        return {"steps": out, "profile": profile_out(prof)["summary"] if prof.skin_types else None,
                "skin": [s for s in skin_types]}


@router.get("/programs")
def get_programs(profile_id: str | None = Query(None, pattern=PID), today: str | None = None):
    day = local_today(today)
    with connect() as conn, conn.cursor() as cur:
        programs = _rows(cur, "SELECT p.*, r.label FROM programs p LEFT JOIN active_group_rules r "
                              "ON r.active_group = p.active_group ORDER BY p.id DESC")
        current = _program(cur, profile_id, day) if profile_id else None
        groups_owned = {r["active_group"] for r in _items(cur, profile_id)} if profile_id else set()
        conn.commit()
        out = []
        for p in programs:
            item = {"id": p["id"], "name": p["name"], "summary": p["summary"], "state": "available", "status": None}
            if current and current.name == p["name"]:
                week = (day - current.started).days // 7 + 1
                total = sum(x["weeks"] for x in current.phases)
                item.update(state="active", status=f"идёт неделя {week} из {total}")
            elif p["active_group"] and p["active_group"] not in groups_owned:
                item.update(state="needs", status=f"нужен {p['label']} в косметичке")
            out.append(item)
        return out


class ProgramStart(DayQuery):
    pass


@router.post("/programs/{program_id}/start")
def start_program(program_id: str, data: ProgramStart):
    today = local_today(data.today)
    with connect() as conn:
        profiles.ensure(conn, data.profile_id)
        with conn.cursor() as cur:
            found = _rows(cur, "SELECT p.*, r.label FROM programs p LEFT JOIN active_group_rules r "
                               "ON r.active_group = p.active_group WHERE p.id = %s", (program_id,))
            if not found:
                raise HTTPException(404, "Такой программы нет")
            program = found[0]
            if program["active_group"] and program["active_group"] not in {r["active_group"] for r in _items(cur, data.profile_id)}:
                raise HTTPException(409, f"Для программы нужен {program['label']} в косметичке.")
            cur.execute("UPDATE user_programs SET status = 'stopped' WHERE profile_id = %s AND status = 'active'",
                        (data.profile_id,))
            cur.execute("INSERT INTO user_programs (profile_id, program_id, started_on) VALUES (%s, %s, %s)",
                        (data.profile_id, program_id, today))
        rebuild(conn, data.profile_id, today)
        conn.commit()
    return get_programs(data.profile_id, data.today)


@router.post("/programs/stop")
def stop_program(data: ProgramStart):
    today = local_today(data.today)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE user_programs SET status = 'stopped' WHERE profile_id = %s AND status = 'active'",
                        (data.profile_id,))
        rebuild(conn, data.profile_id, today)
        conn.commit()
    return get_programs(data.profile_id, data.today)


# ---------------------------------------------------------------- каталог и анализ состава
@router.get("/products/search")
def search(q: str = Query(min_length=2, max_length=120)):
    words = [w for w in re.findall(r"[a-zа-яё0-9]+", norm(q))][:6]
    if not words:
        return []
    with connect() as conn, conn.cursor() as cur:
        found = _rows(cur, """SELECT p.id, COALESCE(b.name, '') AS brand, p.name, p.category FROM products p
                              LEFT JOIN brands b ON b.id = p.brand_id
                              WHERE p.area = 'face' AND NOT p.discontinued AND p.duplicate_of IS NULL
                                AND """ + " AND ".join(["lower(COALESCE(b.name, '') || ' ' || p.name) LIKE %s"] * len(words))
                      + " ORDER BY length(p.name), p.id LIMIT 8", [f"%{w}%" for w in words])
    return [{**r, "full": full_name(r["brand"], r["name"]), "kind": reply.CATEGORY.get(r["category"], "средство")}
            for r in found]


@router.get("/products/{product_id}")
def product(product_id: int):
    with connect() as conn:
        p = _product(conn, product_id)
        return {"id": p["id"], "brand": p["brand"], "name": p["name"], "full": p["full"], "category": p["category"],
                "kind": reply.CATEGORY.get(p["category"], "средство"), "inci": p["inci"], "price": p["price"],
                "link": p["link"]}


# ---------------------------------------------------------------- удаление данных
@router.delete("/profile/{profile_id}")
def delete_everything(profile_id: str = Path(pattern=PID)):
    with connect() as conn:
        profiles.delete(conn, profile_id)
        conn.commit()
    return {"ok": True}


def handle_db_errors(app) -> None:
    """Ошибки базы: в журнал, клиенту — понятный текст."""
    @app.exception_handler(psycopg2.Error)
    def _db(request, exc):
        log.error("Ошибка базы данных на %s: %s", request.url.path, exc)
        return JSONResponse({"detail": "Не получается обратиться к базе данных. Проверьте, что она запущена."},
                            status_code=503)
