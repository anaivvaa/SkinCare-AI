"""Skin Lab: разбор состава, карта функциональных групп, аналоги, сравнение формул, проверка всей рутины.

Факты (группы, совпадения, ограничения) считает Python — это источник истины. Модель (app/interpret.py)
только объясняет их, и каждая её строка проходит проверку. Нигде не утверждается безопасность или
пригодность: «известных ограничений не найдено» — это не «подходит наверняка».
"""
import re

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app import analogs, analysis, answer, compatibility, effects, interpret, reply, routine, similar
from app import profile as profiles
from app.care import PID, _items, _product, connect, describe
from app.text import canon, clean_text

router = APIRouter(prefix="/api")
CATEGORIES = ("cleanser", "toner", "serum", "moisturizer", "sunscreen", "mask")

# карта состава: равные плитки, число — количество компонентов, а не их доля
MAP = (
    ("actives", "Активы", "Определяют действие средства.", similar.ACTIVE),
    ("hydration", "Увлажнение", "Притягивают и удерживают воду.", {"hydrator", "glycerin", "urea"}),
    ("barrier", "Восстановление барьера", "Липиды и компоненты, похожие на собственные липиды кожи.",
     {"ceramide", "barrier"}),
    ("emollients", "Смягчение", "Смягчают и уменьшают потерю влаги, задают текстуру.",
     {"squalane", "oil", "occlusive", "wax", "silicone"}),
    ("soothing", "Успокаивающие", "Компоненты, которые используют для успокоения кожи.", {"soothing"}),
    ("irritants", "Возможные раздражители", "Чаще других связаны с раздражением у чувствительной кожи.",
     {"fragrance", "essential_oil", "alcohol_denat", "sulfate", "cooling"}),
    ("base", "Основа формулы", "Вода, консерванты, загустители, регуляторы pH и прочие вспомогательные вещества.", set()),
)
LIMITS = ("Концентрации и pH в списке ингредиентов не указаны — силу действия по составу оценить нельзя.",
          "Списки комедогенности и раздражителей — ориентир: реакция зависит от концентрации, формулы и кожи.",
          "Отсутствие известных рисков не означает доказанную безопасность.",
          "Разметка ингредиентов — черновик: специалист её не проверял.")


def split_inci(text: str) -> list[str]:
    """Список INCI из вставленного текста: запятые вне скобок, без «Ingredients:» и звёздочек."""
    text = re.sub(r"^\s*(?:ingredients|inci|состав)\s*[:\-]\s*", "", clean_text(text), flags=re.I)
    parts, depth, cur = [], 0, ""
    for n, ch in enumerate(text):
        if ch in "([":
            depth += 1
        elif ch in ")]" and depth:
            depth -= 1
        # «1,2-Hexanediol»: запятая между цифрами — часть названия
        inside = ch == "," and cur[-1:].isdigit() and text[n + 1:n + 2].isdigit()
        if ch in ",;\n" and depth == 0 and not inside:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return [p.strip(" .*†‡\t") for p in parts if p.strip(" .*†‡\t")][:120]


class Source(BaseModel):
    profile_id: str | None = Field(None, pattern=PID)
    product_id: int | None = None
    inci: str | None = Field(None, max_length=8000)
    category: str | None = Field(None, pattern="^(cleanser|toner|serum|moisturizer|sunscreen|mask)$")
    purpose: list[str] = Field(default_factory=list, max_length=4)


def load_source(conn, data: Source) -> dict:
    if data.product_id:
        product = _product(conn, data.product_id)
        if data.category and data.category != product["category"]:
            product = {**product, "category": data.category}
        return product
    if not (data.inci and data.inci.strip()):
        raise HTTPException(422, "Вставьте состав или выберите средство.")
    names = split_inci(data.inci)
    if len(names) < 2:
        raise HTTPException(422, "Похоже, это не список ингредиентов: вставьте состав через запятую.")
    composition = [(n, name, name) for n, name in enumerate(names, 1)]
    category = data.category or analogs.guess_category(composition)
    return {"id": None, "brand": "", "name": "", "full": "Вставленный состав", "category": category,
            "category_guessed": bool(category and not data.category), "composition": composition, "inci": names,
            "link": None}


def _role(codes: set[str], described: list[str]) -> str:
    code = next((c for c in sorted(codes, key=lambda c: (-similar.WEIGHT.get(c, 0), c)) if c in analysis.PURPOSE), None)
    return analysis.PURPOSE[code] if code else (", ".join(described[:2]) if described else "")


def composition_map(conn, product: dict) -> list[dict]:
    formula = similar.formula(product["name"], product["category"], product["composition"])
    with conn.cursor() as cur:
        cur.execute("SELECT name_norm, functions FROM ingredients WHERE name_norm = ANY(%s)",
                    ([canon(i) for _, i, _ in product["composition"]],))
        described = {k: effects.functions_ru(v) for k, v in cur.fetchall()}
    conn.commit()
    found = analysis.sections(product)
    traces = {c.name for items in found.values() for c in items if c.trace}
    tiles = {key: [] for key, *_ in MAP}
    for (position, inci, display), shown in zip(product["composition"], product["inci"]):
        key = similar.ingredient_key(inci)
        codes = analysis.codes(inci)
        if product["category"] == "cleanser" and similar.SURFACTANT.fullmatch(canon(inci)):
            codes.add("surfactant")
        real_active = key in formula.actives
        about = _role(codes, described.get(canon(inci), []))
        if codes & {"aha", "bha", "pha", "retinoid"} and real_active:
            pct = formula.percent.get(key)
            about += (". Частоту определяют инструкция производителя, концентрация и переносимость кожи; "
                      + (f"на этикетке указано {pct}." if pct else "концентрация в составе не указана."))
        entry = {"name": shown, "position": position, "role": about[:1].upper() + about[1:] if about else "Вспомогательное вещество: роль в базе не описана",
                 "trace": shown in traces, "percent": formula.percent.get(key)}
        placed = False
        for tile, _, _, wanted in MAP[:-1]:
            if tile == "actives" and not real_active:
                continue
            if codes & wanted:
                tiles[tile].append(entry)
                placed = True
        if not placed:
            tiles["base"].append(entry)
    for name in (k for k in formula.actives if k.startswith("named:")):
        tiles["actives"].append({"name": formula.names[name], "position": None, "trace": False, "percent": None,
                                 "role": "Указан в названии, но в списке ингредиентов его нет: проверьте упаковку."})
    return [{"key": key, "title": title, "about": about, "count": len(tiles[key]), "components": tiles[key]}
            for key, title, about, _ in MAP]


def verdict(product: dict, prof: profiles.Profile) -> dict:
    fit = analogs.personal_fit(product, prof)
    level = {"bad": "conflict", "caution": "caution", "ok": "no_known", "unknown": "unknown"}[fit["level"]]
    found = analysis.sections(product)
    if level == "no_known" and found["irritants"]:
        level = "caution"
    title = {"conflict": "Есть несовместимое с вашим профилем", "caution": "Есть оговорки",
             "no_known": "Известных ограничений для вашего профиля не найдено",
             "unknown": "Общий разбор: профиль кожи не заполнен"}[level]
    return {"level": level, "title": title, "reasons": fit["reasons"],
            "summary": [x for x in analysis.summary(product, found) if "не найдено" not in x][:3]}


def facts_of(product: dict) -> list[dict]:
    """Только то, что найдено или не найдено по названиям, — не оценки безопасности."""
    found = analysis.sections(product)

    def names(codes) -> list[str]:
        return [c.name for c in [*found["irritants"], *found["formula"]] if c.code in codes]

    out = []
    for label, codes, absent in (("Отдушки и эфирные масла", ("fragrance", "essential_oil"), "по названиям не найдены"),
                                 ("Денатурированный спирт", ("alcohol_denat",), "по названию не найден"),
                                 ("Из списков комедогенности", ("comedogenic",), "компонентов не найдено")):
        hit = names(codes)
        out.append({"label": label, "value": ", ".join(hit[:3]) if hit else absent, "found": bool(hit)})
    formula = similar.formula(product["name"], product["category"], product["composition"])
    stated = [f"{formula.names[k]} {v}" for k, v in formula.percent.items()]
    out.append({"label": "Концентрации", "value": "; ".join(stated[:3]) if stated else "в составе не указаны",
                "found": False})
    return out


def bag_notes(conn, product: dict, profile_id: str | None) -> tuple[list[dict], int]:
    if not profile_id:
        return [], 0
    with conn.cursor() as cur:
        bag = _items(cur, profile_id)
    conn.commit()
    side = compatibility.from_product(product)
    notes = []
    look = describe(product) if product["category"] else {"groups": ["base"]}
    for row in bag:
        if row["product_id"] == product.get("id"):
            continue
        other = _product(conn, row["product_id"])
        result = compatibility.check(side, compatibility.from_product(other))
        if result["level"] == "evidence":
            notes.append({"level": "warn", "text": f"Не в один день с {other['full']}: "
                                                   f"{result['verdict'][:1].lower()}{result['verdict'][1:]}"})
        elif result["level"] == "irritation":
            notes.append({"level": "warn", "text": f"{other['full']}: {result['verdict'][:1].lower()}{result['verdict'][1:]}"})
        if product["category"] and product["category"] == other["category"] and product["category"] in routine.STAGES \
                and look["groups"] == ["base"] and row["active_group"] == "base":
            notes.append({"level": "info", "text": f"Этот этап у вас уже есть: {other['full']}. Два одинаковых этапа "
                                                   "в один слот календарь не ставит."})
        shared = [compatibility.LABELS.get(c, c) for c in side.classes if c in compatibility.from_product(other).classes
                  and c in ("niacinamide", "vitamin_c", "aha", "bha", "pha", "retinoid")]
        if shared and result["level"] != "evidence":
            text = " и ".join(shared)
            notes.append({"level": "info", "text": f"{text[:1].upper()}{text[1:]} уже есть в {other['full']}."})
    return notes[:6], len(bag)


@router.post("/analysis")
def analyze(data: Source):
    with connect() as conn:
        product = load_source(conn, data)
        prof = profiles.load(conn, data.profile_id) if data.profile_id else profiles.Profile()
        notes, bag_count = bag_notes(conn, product, data.profile_id)
        found = analogs.find(conn, product, "composition", data.profile_id, data.purpose) if product["category"] \
            else {"mode": "composition", "items": [], "more": False, "need_category": True,
                  "reason": "Укажите тип средства, чтобы искать аналоги среди средств того же типа."}
        in_bag = False
        if product["id"] and data.profile_id:
            with conn.cursor() as cur:
                in_bag = any(r["product_id"] == product["id"] for r in _items(cur, data.profile_id))
            conn.commit()
        return {
            "product": {k: product[k] for k in ("id", "brand", "name", "full", "category")} if product["id"] else None,
            "title": product["full"], "category": product["category"],
            "category_guessed": product.get("category_guessed", False),
            "kind": reply.CATEGORY.get(product["category"], "тип не указан"),
            "verdict": verdict(product, prof), "facts": facts_of(product), "limits": list(LIMITS),
            "map": composition_map(conn, product), "bag": notes, "bag_count": bag_count,
            "analogs": found, "in_bag": in_bag}


class AnalogQuery(Source):
    mode: str = Field("composition", pattern="^(composition|action|personal)$")
    offset: int = Field(0, ge=0, le=60)


@router.post("/analogs")
def find_analogs(data: AnalogQuery):
    with connect() as conn:
        product = load_source(conn, data)
        return analogs.find(conn, product, data.mode, data.profile_id, data.purpose, data.offset)


class CompareQuery(Source):
    other_id: int


@router.post("/analogs/compare")
def compare(data: CompareQuery):
    with connect() as conn:
        product = load_source(conn, data)
        return analogs.compare_formulas(product, _product(conn, data.other_id))


LAB_PROMPT = """Ты косметический химик-консультант. Объясни разбор состава по-русски, просто и осторожно.
Используй только проверенные данные. Не придумывай ингредиенты, концентрации, pH, свойства и результаты исследований.
Не обещай безопасность и результат. Если чего-то нет в данных, не утверждай этого.
summary — 2–3 предложения о том, что это за формула; pros и cons — до трёх коротких пунктов;
for_you — одно предложение о профиле клиента, если он есть в данных, иначе пусто;
analogs — одно предложение о том, чем найденные аналоги похожи и чем отличаются, если они есть, иначе пусто."""


@router.post("/analysis/explain")
def explain(data: Source):
    """Интерпретация моделью. Факты пересчитываются здесь же: присланному клиентом не доверяем."""
    with connect() as conn:
        product = load_source(conn, data)
        prof = profiles.load(conn, data.profile_id) if data.profile_id else profiles.Profile()
        found = analysis.sections(product)
        v = verdict(product, prof)
        lines = [f"Средство: {product['full']} ({reply.CATEGORY.get(product['category'], 'тип не указан')}).",
                 *analysis.summary(product, found)]
        for tile in composition_map(conn, product):
            if tile["components"] and tile["key"] != "base":
                lines.append(f"{tile['title']}: " + ", ".join(
                    c["name"] + (f" — {c['role']}" if c["role"] else "") for c in tile["components"][:6]))
        lines.append(f"Профиль клиента: {', '.join(prof.skin_types) or 'не заполнен'}. Вывод кода: {v['title']}."
                     + (" Причины: " + "; ".join(v["reasons"]) if v["reasons"] else ""))
        if product["category"]:
            top = analogs.find(conn, product, "composition", data.profile_id, data.purpose)["items"][:3]
            for a in top:
                lines.append(f"Аналог {a['full']}: общие {', '.join(a['shared']) or '—'}; "
                             f"нет {', '.join(a['missing']) or '—'}; отличия: {'; '.join(a['differences']) or '—'}.")
        lines += list(LIMITS[:2])
        claims = answer.Claims(irritants=bool(found["irritants"]),
                               verdicts=["evidence"] if v["level"] == "conflict" else [])
        return interpret.explain(conn, LAB_PROMPT, "\n".join(lines),
                                 {"summary": "text", "pros": "list", "cons": "list", "for_you": "text", "analogs": "text"},
                                 claims)


@router.get("/lab/routine")
def routine_review(profile_id: str = Query(pattern=PID)):
    """Вся рутина: конфликты, повторы этапов, одинаковые активы, пропущенные этапы, раздражители."""
    with connect() as conn:
        with conn.cursor() as cur:
            bag = _items(cur, profile_id)
        conn.commit()
        if not bag:
            return {"count": 0, "findings": [], "summary": "Косметичка пуста — проверять нечего."}
        products = {r["id"]: _product(conn, r["product_id"]) for r in bag}
        sides = {i: compatibility.from_product(p) for i, p in products.items()}
        findings = []
        ids = list(products)
        for n, a in enumerate(ids):
            for b in ids[n + 1:]:
                result = compatibility.check(sides[a], sides[b])
                if result["level"] in ("evidence", "irritation"):
                    findings.append({"level": "warn", "kind": "conflict",
                                     "text": f"{products[a]['full']} + {products[b]['full']}: {result['verdict']}"})
        for slot in ("am", "pm"):
            for stage in routine.STAGES:
                same = [r for r in bag if r["category"] == stage and r["active_group"] == "base"
                        and (r["slot"] in (slot, "both") or (stage == "sunscreen" and slot == "am"))]
                if len(same) > 1:
                    findings.append({"level": "info", "kind": "duplicate",
                                     "text": f"{reply.CATEGORY[stage].capitalize()} {'утром' if slot == 'am' else 'вечером'}: "
                                             + ", ".join(r["full"] for r in same)
                                             + ". В календаре будет только первое."})
        families: dict[str, list[str]] = {}
        for i, p in products.items():
            for code in similar.formula(p["name"], p["category"], p["composition"]).active_codes:
                if code in ("retinoid", "aha", "bha", "pha", "vitamin_c", "niacinamide", "azelaic"):
                    families.setdefault(code, []).append(p["full"])
        for code, names in families.items():
            if len(names) > 1:
                findings.append({"level": "info", "kind": "same_active",
                                 "text": f"{similar.label(code).capitalize()} сразу в нескольких средствах: {', '.join(names)}."})
        strong = [r for r in bag if r["active_group"] in ("retinoid", "acid")]
        if strong and not any(r["category"] == "sunscreen" for r in bag):
            findings.append({"level": "warn", "kind": "missing",
                             "text": "Есть ретиноиды или кислоты, но нет SPF: при таких активах дневная защита особенно важна."})
        for stage, label in (("cleanser", "очищения"), ("moisturizer", "крема")):
            if not any(r["category"] == stage for r in bag):
                findings.append({"level": "info", "kind": "missing", "text": f"В косметичке нет {label}."})
        fragrant = [p["full"] for p in products.values()
                    if any(c.code in ("fragrance", "essential_oil") for c in analysis.sections(p)["irritants"])]
        if len(fragrant) > 1:
            findings.append({"level": "info", "kind": "irritants",
                             "text": f"Отдушки или эфирные масла в {len(fragrant)} средствах: {', '.join(fragrant)}."})
        defaults = [r["full"] for r in bag if r["active_group"] != "base" and r["frequency_source"] == "default"]
        if defaults:
            findings.append({"level": "info", "kind": "frequency",
                             "text": "Частота стоит по умолчанию — сверьте с инструкцией производителя: " + ", ".join(defaults) + "."})
        return {"count": len(bag), "findings": findings,
                "summary": "Явных конфликтов и повторов не найдено." if not any(f["level"] == "warn" for f in findings)
                else "Есть что поправить."}


def category_options() -> list[dict]:
    return [{"value": c, "label": reply.CATEGORY[c]} for c in CATEGORIES]


@router.get("/lab/options")
def options():
    return {"categories": category_options(),
            "purposes": [{"value": k, "label": v[0]} for k, v in analogs.PURPOSES.items()]}
