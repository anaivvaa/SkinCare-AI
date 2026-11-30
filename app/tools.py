"""Действия поверх нашей БД. Их вызывают обработчики в app/chat.py (не модель).

Главные гарантии здесь, в коде:
- ограничения из профиля клиента (исключения, бюджет) добавляются к любому поиску;
- то, что исключить или найти не удалось, возвращается явно;
- факты берутся только из БД.
"""
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import get_args

import psycopg2
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import compatibility, effects, groups as taxonomy, profile as profiles, similar, skin as skincare
from app.catalog import details, full_name
from app.search import (Component, Concern, Group, Plan, SkinType, Strict, brand_key, canon, compositions_of,
                        diversify, norm, product_key, resolve_ingredients, search_products)

SKIN_TYPES = list(get_args(SkinType))


# ---------------------------------------------------------------- параметры
class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")  # лишний параметр — ошибка, которую увидит модель


class NoArgs(Args):
    pass


class NameArgs(Args):
    name: str = Field(min_length=1, max_length=120)


class GroupArgs(Args):
    group: Group


class CompositionArgs(Args):
    ids: list[int] = Field(min_length=1, max_length=10)
    groups: list[Component] = Field(default_factory=list)
    ingredients: list[str] = Field(default_factory=list, max_length=10)


class AdviceArgs(Args):
    skin_types: list[SkinType] = Field(default_factory=list)
    concerns: list[Concern] = Field(default_factory=list)
    allow_groups: list[Group] = Field(default_factory=list)
    ingredient: str | None = Field(None, max_length=120)
    group: Group | None = None
    ids: list[int] = Field(default_factory=list, max_length=10)


class AnalogArgs(Plan):
    source_id: int


class RoutineArgs(Args):
    skin_types: list[SkinType] = Field(default_factory=list)
    concerns: list[Concern] = Field(default_factory=list)
    allow_groups: list[Group] = Field(default_factory=list)
    avoid_ingredients: list[str] = Field(default_factory=list, max_length=20)
    avoid_groups: list[Group] = Field(default_factory=list)
    max_price: float | None = Field(None, gt=0)
    strict: list[Strict] = Field(default_factory=list)


class CompareArgs(Args):
    ids: list[int] = Field(min_length=2, max_length=5)


class PairArgs(Args):
    ingredient_a: str = Field(min_length=1, max_length=120)
    ingredient_b: str = Field(min_length=1, max_length=120)


class TextArgs(Args):
    text: str = Field(min_length=1, max_length=200)


class ProfileArgs(Args):
    skin_types: list[SkinType] | None = None
    add_avoid_ingredients: list[str] = Field(default_factory=list, max_length=20)
    remove_avoid_ingredients: list[str] = Field(default_factory=list, max_length=20)
    add_avoid_groups: list[Group] = Field(default_factory=list)
    remove_avoid_groups: list[Group] = Field(default_factory=list)
    max_price: float | None = Field(None, gt=0, lt=10_000_000)
    clear_max_price: bool = False


@dataclass
class Result:
    data: dict
    products: list[dict] = field(default_factory=list)  # карточки для интерфейса
    is_error: bool = False
    profile: dict | None = None  # заполнено, если профиль изменился

    def to_json(self) -> str:
        return json.dumps(self.data, ensure_ascii=False, default=str, separators=(",", ":"))


# ---------------------------------------------------------------- помощники
def _uniq(items) -> list:
    return list(dict.fromkeys(items))


def _num(value):
    return float(value) if isinstance(value, Decimal) else value


def public_product(p: dict) -> dict:
    """Что показываем в карточке на странице."""
    card = {"id": p["id"], "brand": p["brand"], "name": p["name"], "category": p["category"],
            "price": _num(p["price"]), "currency": p["currency"], "actives": p["actives"],
            "link": p["source_url"], "verified": p["inci_status"] == "verified"}
    if p.get("matched_by"):  # что из требуемого найдено в составе
        card["matched"] = p["matched_by"]
    if p.get("fit"):  # почему подходит типу кожи и что учесть
        card["fit"] = p["fit"]
    return card


def active_effects(cur, names: list[str]) -> dict[str, list[str]]:
    """Название актива -> что он делает по справочнику (по-русски). Пусто, если данных нет."""
    if not names:
        return {}
    cur.execute("SELECT inci_name, functions FROM ingredients WHERE inci_name = ANY(%s)", (names,))
    return {name: effects.functions_ru(functions) for name, functions in cur.fetchall()}


def fact_product(p: dict, does: dict[str, list[str]]) -> dict:
    """Что отдаём модели: коротко и только проверяемое."""
    out = {"id": p["id"], "name": f"{p['brand']} {p['name']}", "type": p["category"],
           "actives": [{"n": a, "does": does.get(a, [])} for a in p["actives"][:5]]}
    if "reasons" in p:
        out["why"] = p["reasons"]
    if p.get("fit"):
        out["fit"] = p["fit"]
    if p["price"] is not None:
        out["price"] = f"{_num(p['price'])} {p['currency'] or ''}".strip()
    if p["spf"] is not None:
        out["spf"] = p["spf"]
    return out


PRODUCT_SQL = """SELECT p.id, b.name AS brand, p.name, p.category, p.price, p.currency, p.spf,
                        p.source_url, p.inci_status, p.groups, p.actives,
                        p.max_comedogenic, p.max_irritation
                 FROM products p LEFT JOIN brands b ON b.id = p.brand_id"""

STOP_WORDS = {"какие", "какими", "какой", "ингредиент", "ингредиенты", "ингредиентами", "компоненты",
              "знаете", "для", "что", "как", "это", "или", "при", "кожа", "кожи", "коже", "кожу", "кожей",
              "средство", "средства", "ингредиент", "ингредиенты", "skin", "the", "for", "and"}

# задача по-русски -> функции справочника (без этого «увлажнить» не находит humectant)
SYNONYMS = {"увлажн": ("humectant", "moisturising"), "успок": ("soothing",), "смягч": ("emollient",),
            "отшелуш": ("exfoliating", "keratolytic"), "антиоксид": ("antioxidant",)}

KNOWLEDGE_SQL = """
WITH fn AS (SELECT * FROM unnest(%(keys)s::text[], %(ru)s::text[]) AS t(key, ru))
SELECT i.inci_name, i.functions, i.description
FROM ingredients i
CROSS JOIN (SELECT websearch_to_tsquery('russian', %(q)s)
                || websearch_to_tsquery('english', %(q)s)
                || websearch_to_tsquery('simple', %(q)s) AS q) s
CROSS JOIN LATERAL (SELECT
       setweight(to_tsvector('simple', i.inci_name), 'A')
    || setweight(to_tsvector('russian', COALESCE((
           SELECT string_agg(a.alias_norm, ' ') FROM ingredient_aliases a
           WHERE a.ingredient_id = i.id), '')), 'A')
    || setweight(to_tsvector('russian', COALESCE((
           SELECT string_agg(fn.ru, ' ') FROM unnest(i.functions) f
           JOIN fn ON fn.key = lower(f)), '')), 'B')
    || setweight(to_tsvector('english',
           array_to_string(i.functions, ' ') || ' ' || COALESCE(i.description, '')), 'C') AS doc
) d
WHERE d.doc @@ s.q
ORDER BY ts_rank(d.doc, s.q) DESC, (i.description IS NULL), length(i.inci_name), i.id
LIMIT 60
"""


class Toolbox:
    """Инструменты одного разговора."""

    def __init__(self, conn, profile_id: str | None = None, form_skin_type: str | None = None):
        self.conn = conn
        self.profile_id = profile_id
        self.form_skin_type = form_skin_type
        self._handlers = {
            "search_products": (Plan, self.search_products),
            "get_skin_advice": (AdviceArgs, self.get_skin_advice),
            "build_routine": (RoutineArgs, self.build_routine),
            "replace_step": (Plan, lambda plan: self.search_products(plan, routine=True)),
            "find_alternatives": (AnalogArgs, self.find_alternatives),
            "get_ingredient_info": (NameArgs, self.get_ingredient_info),
            "get_group_info": (GroupArgs, self.get_group_info),
            "check_composition": (CompositionArgs, self.check_composition),
            "compare_products": (CompareArgs, self.compare_products),
            "check_compatibility": (PairArgs, self.check_compatibility),
            "search_knowledge": (TextArgs, self.search_knowledge),
            "get_user_profile": (NoArgs, self.get_user_profile),
            "update_user_profile": (ProfileArgs, self.update_user_profile),
        }

    def run(self, name: str, args: dict) -> Result:
        """Выполняет инструмент в отдельной транзакции. Ошибки возвращает модели, а не роняет чат."""
        if name not in self._handlers:
            return Result({"error": f"Нет инструмента {name}"}, is_error=True)
        schema, handler = self._handlers[name]
        try:
            parsed = schema.model_validate(args or {})
            result = handler(parsed)
            self.conn.commit()
            return result
        except ValidationError as exc:
            self.conn.rollback()
            problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            return Result({"error": "Неверные параметры: " + problems}, is_error=True)
        except psycopg2.Error as exc:
            self.conn.rollback()
            print(f"Ошибка БД в инструменте {name}: {exc}")
            return Result({"error": "Ошибка базы данных, инструмент не выполнен"}, is_error=True)

    # ------------------------------------------------------------ профиль
    def profile(self) -> profiles.Profile:
        return profiles.load(self.conn, self.profile_id) if self.profile_id else profiles.Profile()

    def _merge(self, plan: Plan, prof: profiles.Profile) -> Plan:
        """Запрос + профиль. Исключения складываются; тип кожи и бюджет берутся из запроса,
        а если их там нет, из формы и профиля."""
        form = [self.form_skin_type] if self.form_skin_type else []
        return plan.model_copy(update={
            "skin_types": plan.skin_types or form or prof.skin_types,
            "avoid_ingredients": _uniq([*plan.avoid_ingredients, *prof.avoid_ingredients]),
            "avoid_groups": _uniq([*plan.avoid_groups, *prof.avoid_groups]),
            "max_price": plan.max_price if plan.max_price is not None else prof.max_price,
        })

    def _conflicts(self, plan: Plan) -> list[str]:
        """Нужный ингредиент одновременно исключён (в запросе или профиле)."""
        out = []
        out += [f"группа «{taxonomy.label(g)}» одновременно нужна и исключена"
                for g in plan.must_have_groups if g in plan.avoid_groups]
        with self.conn.cursor() as cur:
            avoid, _ = resolve_ingredients(cur, plan.avoid_ingredients)
            banned = {i for group in avoid for i in group}
            for term in plan.must_have:
                groups, _ = resolve_ingredients(cur, [term])
                if not groups:
                    continue
                cur.execute("SELECT DISTINCT g FROM ingredient_tags t, unnest(t.groups) g "
                            "WHERE t.ingredient_id = ANY(%s)", (groups[0],))
                hit = sorted({r[0] for r in cur.fetchall()} & set(plan.avoid_groups))
                if hit:
                    out.append(f"«{term}» входит в исключённые группы: {', '.join(hit)}")
                elif banned & set(groups[0]):
                    out.append(f"«{term}» одновременно нужен и исключён")
        return out

    # ------------------------------------------------------------ инструменты
    def search_products(self, plan: Plan, routine: bool = False) -> Result:
        prof = self.profile()
        merged = self._merge(plan, prof)
        found = search_products(self.conn, merged, routine)
        rows = found["products"]
        with self.conn.cursor() as cur:
            does = active_effects(cur, sorted({a for p in rows for a in p["actives"][:5]}))
        data: dict = {
            "applied_filters": {k: v for k, v in merged.model_dump(exclude={"limit", "exclude_ids"}).items() if v},
            "products": [fact_product(p, does) for p in rows],
        }
        data["matched_total"] = found["matched_total"]
        if found["found_total"] > len(rows):
            data["found_total"] = found["found_total"]
        if found["skin"]:
            data["skin_rules"] = found["skin"]
        if found["weak_only"]:
            data["trace_only_not_offered"] = found["weak_only"]
        used = {k: v for k, v in prof.filters().items() if v}
        if used:
            data["profile"] = used
        if found["unknown_terms"]:
            data["unknown_terms"] = found["unknown_terms"]
        if found["not_excluded"]:
            data["not_excluded"] = found["not_excluded"]
        conflicts = self._conflicts(merged)
        if conflicts:
            data["conflicts"] = conflicts
        notes = []
        if merged.max_price is not None:
            with self.conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM products WHERE price IS NULL AND area = 'face' "
                            "AND NOT discontinued AND duplicate_of IS NULL "
                            "AND (%(c)s IS NULL OR category = %(c)s)", {"c": merged.category})
                unpriced = cur.fetchone()[0]
            if unpriced:
                notes.append(f"У {unpriced} товаров цена неизвестна: в подбор с бюджетом они не вошли")
        if any(p["inci_status"] != "verified" for p in rows):
            notes.append("Составы взяты с сайта-источника и не проверены производителем")
        if notes:
            data["notes"] = notes
        if not rows:
            data["if_relaxed"] = self._relaxations(plan, prof)
        return Result(data, [public_product(p) for p in rows])

    def find_alternatives(self, args: AnalogArgs) -> Result:
        """Средства того же типа, похожие по составу. Сам оригинал и его дубликаты исключены."""
        source = details(self.conn, args.source_id)
        if source is None:
            self.conn.commit()
            return Result({"error": "Нет такого товара"}, is_error=True)
        merged = self._merge(args, self.profile())
        with self.conn.cursor() as cur:  # оригинал под другим названием тоже не аналог
            cur.execute("""SELECT o.id FROM products s JOIN products o
                             ON COALESCE(o.duplicate_of, o.id) = COALESCE(s.duplicate_of, s.id)
                           WHERE s.id = %s""", (args.source_id,))
            copies = [r[0] for r in cur.fetchall()]
        merged = merged.model_copy(update={"category": source["category"],
                                           "exclude_ids": _uniq([args.source_id, *copies, *args.exclude_ids])})
        found = search_products(self.conn, merged, analog=True)
        with self.conn.cursor() as cur:
            compositions = compositions_of(cur, [r["id"] for r in found["products"]])
        original = similar.formula(source["name"], source["category"], source["composition"])
        close: dict[str, dict] = {}  # один товар — одна рекомендация: самая близкая из его версий
        for row in found["products"]:
            other = similar.formula(row["name"], row["category"], compositions.get(row["id"], []))
            # та же формула того же бренда под другим названием — это дубликат, а не аналог
            if brand_key(row["brand"]) == brand_key(source["brand"]) \
                    and other.ingredients.keys() == original.ingredients.keys():
                continue
            match = similar.compare(original, other)
            key = product_key(row["brand"], row["name"])
            if similar.close_enough(match) and (key not in close
                                                or match["score"] > close[key]["similarity"]["score"]):
                close[key] = {**row, "similarity": match}
        # средства с оговорками для кожи клиента чуть ниже; среди равных чередуются бренды
        by_id = {r["id"]: r for r in close.values()}
        order = sorted(({"id": i, "brand": r["brand"], "score": r["similarity"]["score"]
                         - (0.05 if r.get("fit", {}).get("minus") else 0)} for i, r in by_id.items()),
                       key=lambda x: (-x["score"], x["id"]))
        rows = [by_id[x["id"]] for x in diversify(order, penalty=0.02)[: args.limit]]
        return Result({"source": source["full"], "found_total": len(close),
                       "unknown_terms": found["unknown_terms"], "not_excluded": found["not_excluded"]},
                      [{**public_product(r), "similarity": r["similarity"]} for r in rows])

    def _relaxations(self, plan: Plan, prof: profiles.Profile) -> list[dict]:
        """Если убрать одно условие запроса, что найдётся. Требуемые ингредиенты и группы,
        а также ограничения профиля не ослабляются никогда."""
        attempts = [
            ("max_price", "ограничение по цене"),
            ("avoid_ingredients", "исключённые в запросе ингредиенты"),
            ("avoid_groups", "исключённые в запросе группы"),
            ("category", "тип средства"),
        ]
        out = []
        for name, label in attempts:
            value = getattr(plan, name)
            if not value:
                continue
            empty = [] if isinstance(value, list) else None
            relaxed = self._merge(plan.model_copy(update={name: empty, "limit": 3}), prof)
            rows = search_products(self.conn, relaxed)["products"]
            if rows:
                out.append({"drop": label, "examples": [
                    {"id": p["id"], "name": f"{p['brand']} {p['name']}"} for p in rows]})
        return out[:3]

    def build_routine(self, args: RoutineArgs) -> Result:
        """Уход на утро и вечер. Утром без ретиноидов и отшелушивания, вечером активное средство."""
        skin_types = self._skin_types(args.skin_types)
        rules = skincare.rules(skin_types, args.concerns, args.allow_groups, args.strict)
        if not rules:
            return Result({"need_skin": True})
        chosen: dict[int, dict] = {}
        others: dict = {}  # другие подходящие варианты того же шага

        def pick(category: str, gentle: bool = False, skip: tuple = ()) -> dict | None:
            strict = _uniq([*args.strict, *(["retinoid", "exfoliant"] if gentle else [])])
            plan = Plan(**args.model_dump(exclude={"skin_types", "strict"}), skin_types=skin_types,
                        category=category, strict=strict, limit=6)
            cards = self.search_products(plan, routine=True).products
            options = [p for p in cards if p["id"] not in {x["id"] for x in skip if x}]
            found = (options or cards or [None])[0]
            if found:
                chosen[found["id"]] = found
                others.setdefault((found["id"], category), [full_name(p["brand"], p["name"])
                                                           for p in options if p["id"] != found["id"]][:2])
            return found

        cleanser = pick("cleanser")
        am_active = pick("serum", gentle=True)
        pm_active = pick("serum", skip=(am_active,)) or pick("toner")
        am_cream = pick("moisturizer", gentle=True)
        pm_cream = pick("moisturizer", gentle=True, skip=(am_cream,))
        slots = [("am", [("Очищение", cleanser), ("Сыворотка", am_active), ("Крем", am_cream),
                         ("SPF", pick("sunscreen"))]),
                 ("pm", [("Очищение", cleanser), ("Активный уход", pm_active), ("Крем", pm_cream)])]

        kinds = {"am": ["cleanser", "serum", "moisturizer", "sunscreen"], "pm": ["cleanser", "serum", "moisturizer"]}

        def entry(title: str, p: dict | None) -> dict:
            if not p:
                return {"step": title, "id": None, "name": None}
            return {"step": title, "id": p["id"], "category": p["category"],
                    "name": full_name(p["brand"], p["name"]), **p.get("fit", {}),
                    "alternatives": others.get((p["id"], p["category"]), [])}

        return Result({"for": rules.labels, "excluded": [skincare.LABELS[c] for c in rules.avoid],
                       "skin_known": bool(rules.skin), "advice": rules.advice,
                       "slots": [{"when": when, "steps": [{**entry(t, p), "slot": c} for (t, p), c
                                                          in zip(steps, kinds[when])]} for when, steps in slots],
                       "active_id": pm_active["id"] if pm_active else None,
                       "profile_used": any(self.profile().filters().values())}, list(chosen.values()))

    def _skin_types(self, asked: list[str]) -> list[str]:
        form = [self.form_skin_type] if self.form_skin_type in SKIN_TYPES else []
        return asked or form or self.profile().skin_types

    def get_skin_advice(self, args: AdviceArgs) -> Result:
        rules = skincare.rules(self._skin_types(args.skin_types), args.concerns, args.allow_groups)
        if not rules:
            return Result({"need_skin": True})
        data: dict = {"for": rules.labels}
        if args.ids:
            data["products"] = self._suitability(rules, _uniq(args.ids))
        elif args.ingredient:
            with self.conn.cursor() as cur:
                groups, _ = resolve_ingredients(cur, [args.ingredient])
                if not groups:
                    return Result({**data, "unknown_ingredient": args.ingredient})
                cur.execute("SELECT inci_name FROM ingredients WHERE id = ANY(%s) ORDER BY id", (groups[0],))
                names = [r[0] for r in cur.fetchall()]
            codes = set().union(*(skincare.traits(n) for n in names))
            status, why = skincare.verdict(rules, codes)
            data["ingredient"] = {"name": args.ingredient, "inci": names[0], "status": status, "why": why}
        elif args.group:
            parts = (["aha", "bha", "pha", "azelaic"] if args.group == "acid"
                     else [skincare.GROUP_TRAITS.get(args.group, args.group)])
            verdicts = []
            for code in parts:
                status, why = skincare.verdict(rules, {code, "exfoliant"} if code in ("aha", "bha", "pha")
                                               else {code})
                verdicts.append({"name": skincare.LABELS.get(code, taxonomy.label(code)),
                                 "status": status, "why": why})
            data["group"] = verdicts
        else:
            data["good"] = [f"{skincare.LABELS[c]}: {why}" for c, (why, w) in rules.good.items() if w > 1]
            data["also"] = [f"{skincare.LABELS[c]}: {why}" for c, (why, w) in rules.good.items() if w == 1]
            data["avoid"] = [f"{skincare.LABELS[c]}: {why}" for c, why in rules.avoid.items()]
            data["caution"] = [f"{skincare.LABELS[c]}: {why}" for c, why in rules.caution.items()]
            data["advice"] = rules.advice
        return Result(data)

    def _suitability(self, rules, ids: list[int]) -> list[dict]:
        out = []
        with self.conn.cursor() as cur:
            for product_id in ids:
                cur.execute("""SELECT concat_ws(' ', b.name, p.name), p.name, p.category FROM products p
                               LEFT JOIN brands b ON b.id = p.brand_id WHERE p.id = %s""", (product_id,))
                row = cur.fetchone()
                if row is None:
                    continue
                full, name, category = row
                cur.execute("""SELECT pi.position, i.inci_name, pi.display_name FROM product_ingredients pi
                               JOIN ingredients i ON i.id = pi.ingredient_id
                               WHERE pi.product_id = %s ORDER BY pi.position""", (product_id,))
                composition = cur.fetchall()
                fit = skincare.assess(rules, category, name, composition)
                avoid = {**rules.avoid, **rules.extra.get(category, {})}
                bad = [f"{skincare.LABELS[c]} ({', '.join(_uniq(v)[:3])}): {avoid[c]}"
                       for c, v in fit.rejected.items()]
                status = "avoid" if bad else "caution" if fit.minus else "good" if fit.plus else "neutral"
                if not composition:
                    status = "neutral"
                out.append({"id": product_id, "name": full, "status": status, "bad": bad,
                            "plus": fit.plus, "minus": fit.minus})
        return out

    def _ingredient(self, cur, ids: list[int]) -> tuple[str, list[str], str | None]:
        cur.execute("SELECT inci_name, functions, description FROM ingredients "
                    "WHERE id = ANY(%s) ORDER BY (description IS NULL), id LIMIT 1", (ids,))
        return cur.fetchone()

    def get_ingredient_info(self, args: NameArgs) -> Result:
        with self.conn.cursor() as cur:
            groups, unknown = resolve_ingredients(cur, [args.name])
            if unknown or not groups:
                return Result({"found": False, "name": args.name,
                               "note": "Такого названия нет в нашей базе"})
            ids = groups[0]
            name, functions, description = self._ingredient(cur, ids)
            cur.execute("SELECT groups, comedogenic, irritation FROM ingredient_tags "
                        "WHERE ingredient_id = ANY(%s) ORDER BY reviewed DESC, ingredient_id LIMIT 1", (ids,))
            tags = cur.fetchone()
            cur.execute("""SELECT p.id, concat_ws(' ', b.name, p.name), count(*) OVER ()
                           FROM products p LEFT JOIN brands b ON b.id = p.brand_id
                           WHERE EXISTS (SELECT 1 FROM product_ingredients pi
                                         WHERE pi.product_id = p.id AND pi.ingredient_id = ANY(%s))
                           ORDER BY p.id LIMIT 5""", (ids,))
            products = cur.fetchall()
        data = {"found": True, "inci": name, "does": effects.functions_ru(functions),
                "description": (description or "")[:800],
                "products_total": products[0][2] if products else 0,
                "found_in_products": [{"id": i, "name": n} for i, n, _ in products]}
        member = [taxonomy.label(c) for c in taxonomy.classify(name)]
        if member:
            data["belongs_to"] = member
        if tags:
            data["draft_tags"] = {"groups": tags[0], "comedogenic_0_5": tags[1], "irritation_0_5": tags[2]}
        prof = self.profile()
        with self.conn.cursor() as cur:
            avoid, _ = resolve_ingredients(cur, prof.avoid_ingredients)
        if any(set(g) & set(ids) for g in avoid) or (tags and set(tags[0]) & set(prof.avoid_groups)):
            data["conflicts_with_profile"] = True
        return Result(data)

    def get_group_info(self, args: GroupArgs) -> Result:
        code = args.group
        with self.conn.cursor() as cur:
            cur.execute("""SELECT i.inci_name, pi.product_id, COALESCE(t.groups, '{}')
                           FROM product_ingredients pi JOIN ingredients i ON i.id = pi.ingredient_id
                           LEFT JOIN ingredient_tags t ON t.ingredient_id = i.id""")
            rows = cur.fetchall()
        members: dict[str, tuple[str, set[int]]] = {}
        for name, product_id, tags in rows:
            inside = code in taxonomy.classify(name) or code not in taxonomy.COMPONENTS and code in tags
            if inside:
                members.setdefault(canon(name), (name, set()))[1].add(product_id)
        top = sorted(members.values(), key=lambda m: (-len(m[1]), m[0]))
        component = taxonomy.COMPONENTS.get(code)
        data: dict = {"group": taxonomy.label(code),
                      "in_catalog": [{"inci": n, "products": len(p)} for n, p in top[:20]],
                      "ingredients_total": len(top),
                      "products_total": len({i for _, p in top for i in p}),
                      "source": "черновая классификация, не проверена специалистом"}
        if component:
            data["about"] = component.about
        return Result(data)

    def check_composition(self, args: CompositionArgs) -> Result:
        items = []
        with self.conn.cursor() as cur:
            terms = [(t, set(g[0]) if (g := resolve_ingredients(cur, [t])[0]) else set())
                     for t in args.ingredients]
            for product_id in _uniq(args.ids):
                cur.execute("""SELECT concat_ws(' ', b.name, p.name) FROM products p
                               LEFT JOIN brands b ON b.id = p.brand_id WHERE p.id = %s""", (product_id,))
                row = cur.fetchone()
                if row is None:
                    continue
                cur.execute("""SELECT i.id, i.inci_name FROM product_ingredients pi
                               JOIN ingredients i ON i.id = pi.ingredient_id
                               WHERE pi.product_id = %s ORDER BY pi.position""", (product_id,))
                composition = cur.fetchall()
                found = {taxonomy.label(c): _uniq(n for _, n in composition if c in taxonomy.classify(n))
                         for c in args.groups}
                found |= {term: _uniq(n for i, n in composition if i in ids) for term, ids in terms}
                items.append({"id": product_id, "name": row[0], "found": found})
        return Result({"products": items,
                       "note": "Наличие в списке состава; концентрации не указаны"})

    def compare_products(self, args: CompareArgs) -> Result:
        ids = _uniq(args.ids)
        prof = self.profile()
        with self.conn.cursor() as cur:
            cur.execute(PRODUCT_SQL + " WHERE p.id = ANY(%s)", (ids,))
            cols = [c[0] for c in cur.description]
            by_id = {row[0]: dict(zip(cols, row)) for row in cur.fetchall()}
            rows = [by_id[i] for i in ids if i in by_id]
            does = active_effects(cur, sorted({a for p in rows for a in p["actives"][:5]}))
            avoid, unknown_avoid = resolve_ingredients(cur, prof.avoid_ingredients)
            banned = {i for group in avoid for i in group}
            items = []
            for p in rows:
                cur.execute("""SELECT i.id, i.inci_name, t.ingredient_id IS NULL
                               FROM product_ingredients pi JOIN ingredients i ON i.id = pi.ingredient_id
                               LEFT JOIN ingredient_tags t ON t.ingredient_id = i.id
                               WHERE pi.product_id = %s ORDER BY pi.position""", (p["id"],))
                composition = cur.fetchall()
                item = fact_product(p, does)
                item.update({
                    "groups": p["groups"],
                    "max_comedogenic_0_5": p["max_comedogenic"],
                    "max_irritation_0_5": p["max_irritation"],
                    "ingredients_total": len(composition),
                    "ingredients_untagged": sum(1 for *_, untagged in composition if untagged),
                    "first_ingredients": [n for _, n, _ in composition[:8]],
                })
                conflicts = [n for i, n, _ in composition if i in banned]
                conflicts += [f"группа {g}" for g in p["groups"] if g in prof.avoid_groups]
                if conflicts:
                    item["conflicts_with_profile"] = conflicts
                items.append(item)
        data: dict = {"products": items}
        if len(rows) > 1:
            data["common_actives"] = [a for a in rows[0]["actives"]
                                      if all(a in p["actives"] for p in rows[1:])]
        missing = [i for i in ids if i not in by_id]
        if missing:
            data["unknown_ids"] = missing
        if unknown_avoid:
            data["profile_terms_not_checked"] = unknown_avoid
        return Result(data, [public_product(p) for p in rows])

    def check_compatibility(self, args: PairArgs) -> Result:
        sides, unknown = [], []
        with self.conn.cursor() as cur:
            for term in (args.ingredient_a, args.ingredient_b):
                groups, _ = resolve_ingredients(cur, [term])
                if not groups:
                    unknown.append(term)
                    continue
                cur.execute("SELECT inci_name FROM ingredients WHERE id = ANY(%s) ORDER BY id", (groups[0],))
                sides.append(compatibility.from_ingredient(term, [r[0] for r in cur.fetchall()]))
        if unknown:
            return Result({"status": "unknown_ingredient", "unknown_terms": unknown})
        found = compatibility.check(*sides)
        status = {"evidence": "caution", "irritation": "caution", "ok": "ok", "none": "no_data"}[found["level"]]
        return Result({"a": found["a"], "b": found["b"], "status": status, "level": found["level"],
                       "verdict": found["verdict"], "notes": [*found["points"], *found["how"]],
                       "source": "черновые правила, не проверены специалистом"})

    def search_knowledge(self, args: TextArgs) -> Result:
        words = [w for w in re.findall(r"[a-zа-яё0-9]+", args.text.lower())
                 if len(w) >= 3 and w not in STOP_WORDS and w != "or"]
        words += [extra for stem, extras in SYNONYMS.items()
                  if any(w.startswith(stem) for w in words) for extra in extras]
        rows = []
        if words:
            with self.conn.cursor() as cur:
                cur.execute(KNOWLEDGE_SQL, {"q": " or ".join(words), "keys": list(effects.FUNCTIONS_RU),
                                            "ru": list(effects.FUNCTIONS_RU.values())})
                rows = cur.fetchall()
        unique: dict = {}  # «Panthenol (10%)» и «Panthenol» — один ингредиент
        for row in rows:
            unique.setdefault(canon(row[0]), row)
        data: dict = {"results": [{"inci": n, "does": effects.functions_ru(f),
                                   "description": (d or "")[:400]} for n, f, d in list(unique.values())[:8]]}
        if not rows:
            data["note"] = "В справочнике ничего не найдено"
        return Result(data)

    def get_user_profile(self, _: NoArgs) -> Result:
        data: dict = {"profile": self.profile().filters(), "saved": bool(self.profile_id)}
        if self.form_skin_type:
            data["skin_type_selected_in_form"] = self.form_skin_type
        return Result(data)

    def update_user_profile(self, args: ProfileArgs) -> Result:
        if not self.profile_id:
            return Result({"error": "Профиль не подключён: сохранить нельзя"}, is_error=True)
        prof = self.profile()
        with self.conn.cursor() as cur:
            def ids_of(term: str) -> set[int]:
                groups, _ = resolve_ingredients(cur, [term])
                return set(groups[0]) if groups else set()

            kept = list(prof.avoid_ingredients)
            for term in args.remove_avoid_ingredients:
                target = ids_of(term)
                kept = [k for k in kept if norm(k) != norm(term) and not (target & ids_of(k))]
            removed = [k for k in prof.avoid_ingredients if k not in kept]
            added = [" ".join(t.split())[:120] for t in args.add_avoid_ingredients if t.strip()]
            for term in added:
                if norm(term) not in {norm(k) for k in kept}:
                    kept.append(term)
            _, unknown = resolve_ingredients(cur, added)
        updated = prof.model_copy(update={   # опрос и цели профиля из разделов ухода сохраняются
            "skin_types": _uniq(args.skin_types) if args.skin_types is not None else prof.skin_types,
            "avoid_ingredients": kept[:50],
            "avoid_groups": _uniq(g for g in [*prof.avoid_groups, *args.add_avoid_groups]
                                  if g not in args.remove_avoid_groups),
            "max_price": None if args.clear_max_price else (args.max_price or prof.max_price)})
        profiles.save(self.conn, self.profile_id, updated)
        data: dict = {"saved": True, "profile": updated.filters()}
        if args.remove_avoid_ingredients and not removed:
            data["nothing_removed"] = args.remove_avoid_ingredients
        if unknown:
            data["not_in_database"] = unknown
            data["warning"] = "Этих названий нет в базе: исключать их из подборов пока не получится"
        return Result(data, profile=updated.filters())
