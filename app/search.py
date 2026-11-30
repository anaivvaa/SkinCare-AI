"""Подбор товаров одним SQL-запросом. LLM здесь не участвует.

Вход: Plan (параметры инструмента search_products, их заполняет агент).
Выход: топ товаров с «причинами совпадения», которые агент получает как результат инструмента.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app import groups, skin
from app.text import canon, clean_text, norm  # noqa: F401  (clean_text берут отсюда же)

Category = Literal["cleanser", "toner", "serum", "moisturizer", "sunscreen", "mask", "other"]
# группы для исключения («без ...»)
Group = Literal["oil", "essential_oil", "fragrance", "alcohol_denat", "acid", "retinoid", "silicone",
                "sulfate", "aha", "bha", "pha", "vitamins", "antioxidant", "vitamin_c", "vitamin_e", "peptide",
                "ceramide", "hyaluronic", "centella"]
# группы, наличие которых клиент может потребовать (описаны в app/groups.py)
Component = Literal["acid", "aha", "bha", "pha", "vitamins", "retinoid", "antioxidant", "vitamin_c", "vitamin_e",
                    "peptide", "ceramide", "hyaluronic", "centella"]
SkinType = Literal["oily", "dry", "combination", "sensitive", "normal"]
Concern = Literal["acne", "pores", "pigmentation", "aging", "redness", "dehydration", "barrier"]
# признаки из app/skin.py, которые клиент может запретить помимо групп
Strict = Literal["comedogenic", "exfoliant", "retinoid"]
# не уход за лицом: такие записи не предлагаются, даже если тип определён неверно
NOT_FACE = r"shampoo|conditioner|deodorant|antiperspirant|\mbody\M|\mhair\M|scalp|\mlips?\M|\mfeet\M|\mfoot\M|\mhands?\M"


class Plan(BaseModel):
    """Условия поиска."""
    # опечатка в названии фильтра должна быть ошибкой, а не молча пропущенным условием
    model_config = ConfigDict(extra="forbid")

    category: Category | None = None
    skin_types: list[SkinType] = Field(default_factory=list)
    concerns: list[Concern] = Field(default_factory=list, description="Проблемы кожи")
    allow_groups: list[Group] = Field(default_factory=list,
                                      description="Что клиент разрешил вопреки правилам типа кожи")
    must_have: list[str] = Field(default_factory=list,
                                 description="Ингредиенты, которые нужны: по-русски или INCI")
    must_have_groups: list[Component] = Field(default_factory=list,
                                              description="Группы, которые обязаны быть в составе")
    any_of: bool = Field(False, description="Достаточно любого из требуемого («или»)")
    avoid_ingredients: list[str] = Field(default_factory=list)
    avoid_groups: list[Group] = Field(default_factory=list,
                                      description="Например fragrance для «без отдушек»")
    max_price: float | None = Field(None, gt=0)
    limit: int = Field(5, ge=1, le=60)
    brand: str | None = None
    exclude_ids: list[int] = Field(default_factory=list, description="Уже показанные товары")
    exclude_brands: list[str] = Field(default_factory=list, description="Бренды, которые не предлагать")
    strict: list[Strict] = Field(default_factory=list, description="Запрещённые клиентом признаки")
    using: list[str] = Field(default_factory=list, description="Активы, которыми клиент уже пользуется")


def resolve_ingredients(cur, terms: list[str]) -> tuple[list[list[int]], list[str]]:
    """Названия (русские, INCI, синонимы) -> группы id: по одной группе на найденный термин,
    внутри группы все варианты написания. Второй список: не найденные термины."""
    unique = list({norm(t): t for t in terms if norm(t)}.values())
    if not unique:
        return [], []
    cur.execute("SELECT id, inci_name FROM ingredients")
    names = dict(cur.fetchall())
    by_canon: dict[str, set[int]] = {}
    for ing_id, name in names.items():
        by_canon.setdefault(canon(name), set()).add(ing_id)

    groups: list[list[int]] = []
    unknown: list[str] = []
    for term in unique:
        cur.execute(
            """SELECT id FROM ingredients WHERE name_norm = %(n)s
               UNION
               SELECT ingredient_id FROM ingredient_aliases WHERE alias_norm = %(n)s""",
            {"n": norm(term)},
        )
        found = {r[0] for r in cur.fetchall()} | by_canon.get(canon(term), set())
        for ing_id in list(found):
            found |= by_canon.get(canon(names[ing_id]), set())
        if found:
            groups.append(sorted(found))
        else:
            unknown.append(term)
    return groups, unknown


SQL = """
WITH m AS (   -- подтверждённые вхождения требуемого: (товар, позиция в составе, номер требования)
    SELECT r.product_id, count(DISTINCT r.req) AS hits,
           array_agg(i.inci_name ORDER BY r.position) AS matched,
           array_agg(r.req ORDER BY r.position) AS matched_req,
           array_agg(r.position ORDER BY r.position) AS matched_pos,
           sum(1.0 / (1 + r.position)) AS pos_score
    FROM unnest(%(hit_p)s::bigint[], %(hit_pos)s::int[], %(hit_req)s::int[]) AS r(product_id, position, req)
    JOIN product_ingredients pi ON pi.product_id = r.product_id AND pi.position = r.position
    JOIN ingredients i ON i.id = pi.ingredient_id
    GROUP BY r.product_id
)
SELECT p.id, b.name AS brand, p.name, p.category, p.price, p.currency, p.spf,
       p.source_url, p.inci_status, p.groups, p.actives,
       p.max_comedogenic, p.max_irritation,
       u.untagged, u.total,
       COALESCE(m.matched, '{}') AS matched,
       COALESCE(m.matched_req, '{}') AS matched_req,
       COALESCE(m.matched_pos, '{}') AS matched_pos,
       (  COALESCE(m.hits, 0) * 10
        + COALESCE(m.pos_score, 0) * 5
        + CASE WHEN p.inci_status = 'verified' THEN 1 ELSE 0 END
          -- неразмеченный состав: если клиенту важны исключения, гарантий меньше
        - CASE WHEN %(strict)s AND u.untagged > 0 THEN 1 + 4.0 * u.untagged / u.total ELSE 0 END
       ) AS score
FROM products p
LEFT JOIN brands b ON b.id = p.brand_id
CROSS JOIN LATERAL (
    SELECT count(*) AS total,
           count(*) FILTER (WHERE t.ingredient_id IS NULL) AS untagged
    FROM product_ingredients pi
    LEFT JOIN ingredient_tags t ON t.ingredient_id = pi.ingredient_id
    WHERE pi.product_id = p.id
) u
LEFT JOIN m ON m.product_id = p.id
WHERE (%(category)s IS NULL OR p.category = %(category)s)
  AND (%(max_price)s IS NULL OR p.price <= %(max_price)s)
  AND p.name !~* 'discontinued' AND NOT p.discontinued   -- снятое с производства не советуем
  AND p.area = 'face'             -- тело, волосы, глаза, губы и точечные средства в уход за лицом не входят
  AND p.duplicate_of IS NULL      -- копия той же записи
  AND (p.name !~* %(not_face)s OR p.name ~* 'face|facial|sunscreen|spf')
  AND (%(brand)s IS NULL OR b.name = %(brand)s)
  AND NOT (p.groups && %(avoid_groups)s::text[])
  AND NOT EXISTS (
        SELECT 1 FROM product_ingredients pi
        WHERE pi.product_id = p.id AND pi.ingredient_id = ANY(%(avoid_ids)s::bigint[]))
  AND COALESCE(m.hits, 0) >= %(need)s   -- всё требуемое (или любое из него при any_of)
ORDER BY score DESC, p.id
"""

WEAK_NOTE = " (в конце состава, вероятно мало)"


def product_key(brand: str | None, name: str) -> str:
    """Один товар под разными записями («Inkey list»/«The Inkey List», «(Old Version)»)."""
    brand = re.sub(r"^the ", "", norm(brand or ""))
    name = re.sub(r"\([^()]*\)|\[[^\[\]]*\]|\b(?:new formula|reformulated|discontinued)\b", " ", norm(name))
    name = re.sub(r"^the ", "", " ".join(name.split()))
    name = name.replace("moisturis", "moisturiz")  # британское и американское написание
    return re.sub(r"[^a-zа-яё0-9%+]", "", brand + name.removeprefix(brand))


def _requirements(cur, plan: Plan) -> tuple[list[str], list[tuple], list[tuple], list[str]]:
    """(названия требований, подтверждённые вхождения, слабые вхождения, неизвестные названия).
    Вхождение: (id товара, позиция, номер требования). Неизвестное требование не выполняется ничем."""
    cur.execute("SELECT id, inci_name FROM ingredients")
    names = dict(cur.fetchall())
    classes = {i: set(groups.classify(n)) for i, n in names.items()} if plan.must_have_groups else {}
    labels: list[str] = []
    wanted: list[tuple[set[int], str | None]] = []  # (id ингредиентов, код группы)
    unknown: list[str] = []
    for term in {norm(t): t for t in plan.must_have if norm(t)}.values():
        found, missing = resolve_ingredients(cur, [term])
        unknown += missing
        labels.append(term)
        wanted.append((set(found[0]) if found else set(), None))
    for code in dict.fromkeys(plan.must_have_groups):
        labels.append(groups.COMPONENTS[code].label)
        wanted.append(({i for i, c in classes.items() if code in c}, code))
    hits: list[tuple] = []
    weak: list[tuple] = []
    all_ids = sorted(set().union(*(ids for ids, _ in wanted))) if wanted else []
    if all_ids:
        markers = [i for i, n in names.items() if canon(n) in groups.MARKERS]
        cur.execute("""SELECT pi.product_id, pi.position, pi.ingredient_id, pi.display_name, p.name,
                              s.total, s.marker
                       FROM product_ingredients pi
                       JOIN products p ON p.id = pi.product_id
                       JOIN (SELECT product_id, count(*) AS total,
                                    min(position) FILTER (WHERE ingredient_id = ANY(%s)) AS marker
                             FROM product_ingredients GROUP BY product_id) s ON s.product_id = p.id
                       WHERE pi.ingredient_id = ANY(%s)""", (markers, all_ids))
        for product_id, position, ing_id, display, product, total, marker in cur.fetchall():
            real = groups.qualifies(names[ing_id], display, position, marker, total, product)
            for number, (ids, code) in enumerate(wanted):
                if ing_id not in ids:
                    continue
                # названный ингредиент засчитывается при любом количестве, «функциональная» группа нет
                if code and groups.COMPONENTS[code].strict and not real:
                    weak.append((product_id, position, number))
                else:
                    hits.append((product_id, position, number))
                    if not real:
                        weak.append((product_id, position, -1 - number))  # засчитано, но мало
    return labels, hits, weak, unknown


def reasons(row: dict, plan: Plan) -> list[str]:
    """Факты для агента: почему товар подошёл. Только то, что подтверждено данными."""
    out = []
    untagged = row["untagged"]
    out += [f"в составе есть {label}: " + ", ".join(found) for label, found in row["matched_by"].items()]
    if plan.avoid_groups:
        scope = "среди размеченных ингредиентов " if untagged else ""
        out.append(f"{scope}нет групп: " + ", ".join(plan.avoid_groups))
    if untagged:
        out.append(f"{untagged} из {row['total']} ингредиентов не размечены: "
                   "отсутствие нежелательных групп не гарантировано")
    if row["actives"]:
        out.append("ключевые активы: " + ", ".join(row["actives"][:5]))
    fit = row.get("fit") or {}
    out += ["подходит: " + x for x in fit.get("plus", [])[:3]]
    out += ["учтите: " + x for x in fit.get("minus", [])[:2]]
    if row["inci_status"] != "verified":
        out.append("состав не проверен по официальному источнику")
    return out


def compositions_of(cur, ids: list[int]) -> dict[int, list[tuple]]:
    cur.execute("""SELECT pi.product_id, pi.position, i.inci_name, pi.display_name
                   FROM product_ingredients pi JOIN ingredients i ON i.id = pi.ingredient_id
                   WHERE pi.product_id = ANY(%s) ORDER BY pi.position""", (ids,))
    out: dict = {}
    for product_id, *item in cur.fetchall():
        out.setdefault(product_id, []).append(tuple(item))
    return out


# польза, заметная и без названного типа кожи
_VALUED = ("hydrator", "ceramide", "soothing", "antioxidant", "peptide", "niacinamide", "barrier", "squalane")
_IRRITANTS = ("fragrance", "essential_oil", "alcohol_denat")


def general_score(name: str, category: str | None, composition: list[tuple]) -> float:
    """Порядок без типа кожи и проблем: полезные компоненты выше в составе, раздражители в минус."""
    first: dict[str, int] = {}
    for position, inci, _ in composition:
        for code in skin.traits(inci):
            first.setdefault(code, position)
    score = sum(1 + 3 / (2 + first[code]) for code in _VALUED if code in first)
    score -= 1.5 * sum(code in first for code in _IRRITANTS)
    spf = re.search(r"spf\D{0,2}(\d+)", name.lower())
    if category == "sunscreen" and spf:
        score += 3 if int(spf.group(1)) >= 50 else 2 if int(spf.group(1)) >= 30 else -3
    return score


def diversify(rows: list[dict], seen: Counter | None = None, penalty: float = 1.5) -> list[dict]:
    """Разнообразие брендов без случайности: за каждое уже выбранное средство бренда (не больше трёх)
    следующее его средство теряет penalty. Заметно более подходящие всё равно идут первыми.
    rows отсортированы: сначала без оговорок, внутри — по убыванию оценки."""
    left = [(row, brand_key(row["brand"]), float(row["score"]), bool(row.get("fit", {}).get("minus")))
            for row in rows]
    count, out = Counter(seen or {}), []
    while left:
        best, value = 0, None
        for index, (_, brand, score, warn) in enumerate(left):
            if warn != left[0][3] or value is not None and score <= value:
                break  # дальше только слабее найденного
            own = score - penalty * min(count[brand], 3)
            if value is None or own > value:
                best, value = index, own
        row, brand, _, _ = left.pop(best)
        count[brand] += 1
        out.append(row)
    return out


def brand_key(brand: str | None) -> str:
    return re.sub(r"[^a-zа-яё0-9]", "", re.sub(r"^the ", "", norm(brand or "")))


def _fit(cur, rules: skin.Rules, plan: Plan, rows: list[dict], pairs: list[tuple],
         removed: dict, routine: bool, analog: bool) -> list[dict]:
    """Отсев и порядок по правилам типа кожи (app/skin.py)."""
    if plan.category is None:  # губы, глаза, тело в уход за лицом не входят
        rows = [r for r in rows if r["category"] != "other"]
    compositions = compositions_of(cur, [r["id"] for r in rows])
    required: dict = {}
    for product_id, position, _ in pairs:
        required.setdefault(product_id, set()).add(position)
    # в уходе по шагам крем не обязан содержать актив от проблемы: за него отвечает сыворотка
    # аналогу не нужен актив от проблемы: он должен быть похож на оригинал
    need_active = (not analog and skin.needs_active(rules, plan.category)
                   and not (routine and plan.category == "moisturizer"))
    kept = []
    for row in rows:
        fit = skin.assess(rules, row["category"], row["name"], compositions.get(row["id"], []),
                          need_active, required.get(row["id"], set()))
        if fit.rejected:
            removed[product_key(row["brand"], row["name"])] = list(fit.rejected)
            continue
        row["fit"] = {"plus": fit.plus, "minus": fit.minus}
        row["asked"] = fit.asked
        row["score"] = float(row["score"]) + fit.score
        kept.append(row)
    # сначала средства без оговорок
    return sorted(kept, key=lambda r: (bool(r["fit"]["minus"]), -r["score"], r["id"]))


def search_products(conn, plan: Plan, routine: bool = False, analog: bool = False) -> dict:
    """analog: вернуть ВСЕХ подходящих по запретам кандидатов, порядок затем задаёт сходство составов."""
    with conn.cursor() as cur:
        labels, hits, weak, unknown = _requirements(cur, plan)
        avoid, avoid_unknown = resolve_ingredients(cur, plan.avoid_ingredients)
        avoid_ids = {i for group in avoid for i in group}
        if plan.avoid_groups:  # к разметке добавляется классификация по названиям
            cur.execute("SELECT id, inci_name FROM ingredients")
            avoid_ids |= {i for i, n in cur.fetchall() if set(groups.classify(n)) & set(plan.avoid_groups)}
        rules = skin.rules(plan.skin_types, plan.concerns, plan.allow_groups, plan.strict, plan.using)

        def run(pairs: list[tuple], removed: dict) -> list[dict]:
            cur.execute(SQL, {
                "category": plan.category,
                "max_price": plan.max_price,
                "avoid_groups": list(plan.avoid_groups),
                "hit_p": [p for p, _, _ in pairs],
                "hit_pos": [n for _, n, _ in pairs],
                "hit_req": [r for _, _, r in pairs],
                "need": min(1, len(labels)) if plan.any_of else len(labels),
                "avoid_ids": sorted(avoid_ids),
                "strict": bool(plan.avoid_groups),
                "not_face": NOT_FACE,
                "brand": plan.brand,
            })
            cols = [c[0] for c in cur.description]
            found = [dict(zip(cols, r)) for r in cur.fetchall()]
            if rules:
                found = _fit(cur, rules, plan, found, pairs, removed, routine, analog)
            else:
                compositions = compositions_of(cur, [r["id"] for r in found])
                for row in found:
                    row["score"] = float(row["score"]) + general_score(row["name"], row["category"],
                                                                       compositions.get(row["id"], []))
                found.sort(key=lambda r: (-r["score"], r["id"]))
            if analog:  # все версии формулы: какая ближе к оригиналу, решает сравнение составов
                return found
            unique: dict = {}
            for row in found:
                unique.setdefault(product_key(row["brand"], row["name"]), row)
            return list(unique.values())

        removed: dict = {}
        rows = run(hits, removed)
        weak_only = 0
        strict_weak = [w for w in weak if w[2] >= 0]
        if strict_weak:
            confirmed = {product_key(r["brand"], r["name"]) for r in rows}
            weak_only = sum(1 for r in run(hits + strict_weak, {})
                            if product_key(r["brand"], r["name"]) not in confirmed)
    shown_keys = {product_key(r["brand"], r["name"]) for r in rows}
    reasons_count: dict[str, int] = {}
    for key, codes in removed.items():
        if key not in shown_keys:  # другая запись того же товара прошла отбор
            for code in codes:
                reasons_count[code] = reasons_count.get(code, 0) + 1
    lifted = set().union(*(r.get("asked", ()) for r in rows)) if rules else set()
    low = {(p, pos) for p, pos, number in weak if number < 0}
    matched_total = len(rows)
    # уже показанное и чужие бренды убираются ДО ограничения количества
    seen: Counter = Counter()
    if plan.exclude_ids:
        with conn.cursor() as cur:
            cur.execute("""SELECT b.name, p.name FROM products p LEFT JOIN brands b ON b.id = p.brand_id
                           WHERE p.id = ANY(%s)""", (plan.exclude_ids,))
            old = cur.fetchall()
        shown = {product_key(b, n) for b, n in old}
        seen = Counter(brand_key(b) for b, _ in old)
        rows = [r for r in rows if product_key(r["brand"], r["name"]) not in shown]
    if plan.exclude_brands:
        banned = {brand_key(b) for b in plan.exclude_brands}
        rows = [r for r in rows if brand_key(r["brand"]) not in banned]
    found_total = len(rows)
    if not analog:
        rows = diversify(rows, seen)[: plan.limit]
    for row in rows:
        by: dict[str, list[str]] = {}
        for name, number, position in zip(row.pop("matched"), row.pop("matched_req"), row.pop("matched_pos")):
            text = name + (WEAK_NOTE if (row["id"], position) in low else "")
            if text not in by.setdefault(labels[number], []):
                by[labels[number]].append(text)
        row["matched_by"] = {label: by[label][:4] + ([f"ещё {len(by[label]) - 4}"] if len(by[label]) > 4 else [])
                             for label in labels if label in by}
        row["matched"] = list(dict.fromkeys(n for found in row["matched_by"].values() for n in found))
        row["reasons"] = reasons(row, plan)
    return {
        "products": rows,
        "found_total": found_total,      # без уже показанных
        "matched_total": matched_total,  # всего подходит под условия
        "weak_only": weak_only,
        "skin": None if not rules else {
            "for": rules.labels,
            "excluded": [skin.LABELS[c] for c in rules.avoid if c not in lifted],
            "removed": len([k for k in removed if k not in shown_keys]),
            "removed_by": {("нет нужных активов" if c == "no_active" else skin.LABELS[c]): n
                           for c, n in sorted(reasons_count.items(), key=lambda kv: -kv[1])},
            "advice": rules.advice,
        },
        # Это агент должен честно назвать, а не молча проигнорировать.
        "unknown_terms": unknown + avoid_unknown,
        "not_excluded": avoid_unknown,  # просили исключить, но таких названий в базе нет
    }
