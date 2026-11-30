"""Аналоги в Skin Lab: три режима поиска.

  composition — аналоги по составу: тот же тип средства, близкая формула. Профиль кожи НЕ фильтрует
                выдачу: пригодность для клиента показывается отдельным полем fit.
  action      — аналоги по действию: те же функции (увлажнение, отшелушивание, УФ-защита…),
                даже если вещества другие.
  personal    — альтернативы для моей кожи: кандидаты обоих режимов без того, что профиль исключает.
Сходство считает app/similar.py; здесь — выбор кандидатов, объяснения и причины, если аналогов нет.
"""

from app import analysis, groups, reply, similar, skin
from app import profile as profiles
from app.catalog import full_name
from app.search import brand_key, product_key
from app.search import compositions_of
from app.text import canon

MODES = ("composition", "action", "personal")
PAGE = 3
# назначение собственного состава -> функции, ради которых средство выбирают
PURPOSES = {
    "hydration": ("Увлажнение", {"hydrator", "glycerin", "urea"}),
    "barrier": ("Восстановление барьера", {"ceramide", "barrier", "squalane", "occlusive"}),
    "soothing": ("Успокоение", {"soothing"}),
    "acne": ("Высыпания", {"exfoliant", "azelaic", "bpo", "retinoid", "sulfur", "zinc", "niacinamide"}),
    "pigmentation": ("Пигментация", {"brightening", "vitamin_c", "azelaic", "niacinamide"}),
    "aging": ("Признаки старения", {"retinoid", "peptide", "vitamin_c"}),
    "exfoliation": ("Отшелушивание", {"exfoliant"}),
    "sun": ("Защита от солнца", {"uv"}),
    "cleansing": ("Очищение", {"surfactant", "oil_cleanse"}),
}
CATEGORY_GUESS = (("sunscreen", {"uv_filter", "uv_mineral"}, 8), ("cleanser", {"surfactant"}, 5),
                  ("mask", {"clay"}, 5))


def guess_category(composition: list[tuple]) -> str | None:
    """Тип по составу — только по однозначным признакам в начале списка."""
    for category, wanted, depth in CATEGORY_GUESS:
        trial = similar.formula("", category, composition[:depth])
        if wanted & set(trial.active_codes):
            return category
    return None


def _rows(conn, category: str, exclude: set[int]) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("""SELECT p.id, COALESCE(b.name, ''), p.name, p.category FROM products p
                       LEFT JOIN brands b ON b.id = p.brand_id
                       WHERE p.category = %s AND p.area = 'face' AND NOT p.discontinued AND p.duplicate_of IS NULL
                       ORDER BY p.id""", (category,))
        rows = [{"id": r[0], "brand": r[1], "name": r[2], "category": r[3]} for r in cur.fetchall()
                if r[0] not in exclude]
        compositions = compositions_of(cur, [r["id"] for r in rows])
    conn.commit()
    for r in rows:
        r["composition"] = compositions.get(r["id"], [])
        r["full"] = full_name(r["brand"], r["name"])
    return [r for r in rows if r["composition"]]


def _copies(conn, product_id: int | None) -> set[int]:
    if not product_id:
        return set()
    with conn.cursor() as cur:   # оригинал под другим названием в базе — не аналог, а он сам
        cur.execute("""SELECT o.id FROM products s JOIN products o ON COALESCE(o.duplicate_of, o.id) = COALESCE(s.duplicate_of, s.id)
                       WHERE s.id = %s""", (product_id,))
        out = {r[0] for r in cur.fetchall()} | {product_id}
    conn.commit()
    return out


def personal_fit(product: dict, prof: profiles.Profile) -> dict:
    """Пригодность для профиля. «Ограничений не найдено» ≠ «подходит наверняка»."""
    if not (prof.skin_types or prof.concerns or prof.avoid_groups or prof.avoid_ingredients):
        return {"level": "unknown", "text": "Профиль кожи не заполнен", "reasons": []}
    reasons, level = [], "ok"
    for _, inci, display in product["composition"]:
        shown = display or inci
        hit = set(prof.avoid_groups) & (set(groups.classify(inci)) | analysis.codes(inci))
        if hit:
            reasons.append(f"{shown}: вы исключили «{reply.WITHOUT.get(sorted(hit)[0], sorted(hit)[0])}»")
        elif any(a and canon(a) in canon(shown) for a in prof.avoid_ingredients):
            reasons.append(f"{shown}: вы отметили, что это вам не подходит")
    if reasons:
        level = "bad"
    rules = skin.rules(prof.skin_types, prof.concerns)
    fit = analysis.assess_for(product, rules) if rules else None
    if fit:
        if fit.rejected:
            level = "bad"
            reasons += [f"{skin.LABELS.get(k, k)}: {', '.join(v[:3])}" for k, v in fit.rejected.items()]
        elif fit.minus and level == "ok":
            level = "caution"
        reasons += [m for m in fit.minus if m not in reasons]
    text = {"ok": "Известных ограничений для вашего профиля не найдено",
            "caution": "Есть оговорки для вашего профиля", "bad": "Есть то, что вашему профилю не подходит"}[level]
    return {"level": level, "text": text, "reasons": reasons[:4]}


def _purpose(source: similar.Formula, purpose: list[str]) -> set[str]:
    wanted = {code for p in purpose if p in PURPOSES for code in PURPOSES[p][1]}
    if wanted:
        return wanted
    if source.main:   # главное действие оригинала
        return {similar.FAMILY.get(source.main, source.main)}
    care = sorted(source.care, key=lambda c: -source.care[c])[:2]
    return set(care)


def _result(row: dict, match: dict | None, action: dict | None, fit: dict) -> dict:
    out = {"id": row["id"], "brand": row["brand"], "name": row["name"], "full": row["full"],
           "category": row["category"], "kind": reply.CATEGORY.get(row["category"], "средство"), "fit": fit}
    if match:
        out.update(level=match["level"], same_formula=match["same_formula"], shared=match["shared"],
                   functions=match["functions"], missing=match["missing"], lost_functions=match["lost_functions"],
                   extra=match["extra"], differences=match["notes"],
                   common=match["common"], total=match["total"])
    if action:
        out.update(action_covered=action["covered"], action_missing=action["missing"])
    return out


def find(conn, source: dict, mode: str = "composition", profile_id: str | None = None,
         purpose: list[str] = (), offset: int = 0, limit: int = PAGE) -> dict:
    """source: как catalog.details() (для вставленного состава id = None)."""
    category = source.get("category")
    if not category or category == "other":
        return {"mode": mode, "items": [], "more": False, "need_category": True,
                "reason": "Укажите тип средства: сравниваю только средства одного типа — крем с кремом, "
                          "сыворотку с сывороткой."}
    prof = profiles.load(conn, profile_id) if profile_id else profiles.Profile()
    original = similar.formula(source["name"], category, source["composition"])
    rows = _rows(conn, category, _copies(conn, source.get("id")))
    wanted = _purpose(original, list(purpose))
    scored = []
    for row in rows:
        other = similar.formula(row["name"], row["category"], row["composition"])
        match = similar.compare(original, other)
        # версия того же средства того же бренда — это оригинал, а не аналог
        if source.get("id") and brand_key(row["brand"]) == brand_key(source.get("brand", "")) \
                and product_key(row["brand"], row["name"]) == product_key(source.get("brand", ""), source["name"]):
            continue
        action = similar.functional(original, other, wanted)
        scored.append((row, match, action))
    by_composition = sorted(((r, m, a) for r, m, a in scored if similar.close_enough(m)),
                            key=lambda x: (-x[1]["same_formula"], -x[1]["score"], x[0]["id"]))
    composition_ids = {r["id"] for r, _, _ in by_composition}
    by_action = sorted(((r, m, a) for r, m, a in scored if a["score"] >= similar.FUNCTION_MINIMUM
                        and r["id"] not in composition_ids),
                       key=lambda x: (-x[2]["score"], -x[1]["score"], x[0]["id"]))
    if mode == "composition":
        picked = by_composition
    elif mode == "action":
        picked = by_action
    else:
        picked = []
        for r, m, a in [*by_composition, *by_action]:
            fit = personal_fit(r, prof)
            if fit["level"] != "bad":
                picked.append((r, m, a))
    page = picked[offset:offset + limit]
    items = []
    for row, match, action in page:
        items.append(_result(row, match if mode != "action" or similar.close_enough(match) else None,
                             action if mode != "composition" else None, personal_fit(row, prof)))
    out = {"mode": mode, "items": items, "more": len(picked) > offset + limit, "total": len(picked),
           "purpose": [similar.label(c) for c in sorted(wanted)], "category": category}
    if mode == "personal" and not (prof.skin_types or prof.avoid_groups or prof.avoid_ingredients):
        out["notice"] = "Профиль кожи не заполнен: показаны похожие средства без учёта вашей кожи."
    if not picked and offset == 0:
        out["reason"] = _why_none(original, rows, scored, mode, wanted, prof, len(composition_ids))
        if mode == "composition":   # отдельно — что работает так же
            out["alternatives"] = [_result(r, None, a, personal_fit(r, prof)) for r, _, a in by_action[:PAGE]]
    return out


def _why_none(original: similar.Formula, rows: list, scored: list, mode: str, wanted: set, prof,
              shown: int = 0) -> str:
    kind = None
    if not rows:
        return "В базе нет других средств этого типа с известным составом."
    if mode == "personal":
        return "Средства с похожим составом или действием есть, но в каждом есть то, что ваш профиль исключает."
    if mode == "action":
        names = ", ".join(similar.label(c) for c in sorted(wanted))
        if shown:
            return (f"Все средства этого типа с теми же функциями ({names}) похожи и по составу: "
                    "они в режиме «По составу». Других вариантов в базе нет.")
        return f"Средств этого типа с теми же функциями ({names}) в базе не нашлось."
    if original.main:
        kind = similar.label(original.main)
        with_main = sum(1 for _, m, _ in scored if m["main_active"])
        if not with_main:
            return (f"Ни у одного средства этого типа в базе нет главного актива оригинала: {kind}. "
                    "Похожий список вспомогательных веществ аналогом не считаю.")
        return (f"Главный актив ({kind}) есть ещё у {with_main} средств этого типа, но остальная формула "
                "заметно отличается. Их показываю как аналоги по действию.")
    return ("Близкой по основе формулы (увлажняющие, смягчающие, барьерные компоненты) не нашлось. "
            "Совпадение воды и вспомогательных веществ аналогом не считаю.")


def compare_formulas(a: dict, b: dict) -> dict:
    """«Сравнить составы»: общие ингредиенты по порядку, только в одном, роли."""
    fa = similar.formula(a["name"], a.get("category"), a["composition"])
    fb = similar.formula(b["name"], b.get("category"), b["composition"])

    def role(inci: str) -> str:
        found = analysis.codes(inci)
        code = next((c for c in sorted(found, key=lambda c: -similar.WEIGHT.get(c, 0)) if c in analysis.PURPOSE), None)
        return analysis.PURPOSE[code] if code else ""

    keys_b = {similar.ingredient_key(inci) for _, inci, _ in b["composition"]}
    keys_a = {similar.ingredient_key(inci) for _, inci, _ in a["composition"]}
    shared = [{"name": d or i, "role": role(i)} for _, i, d in a["composition"] if similar.ingredient_key(i) in keys_b]
    only_a = [{"name": d or i, "role": role(i)} for _, i, d in a["composition"] if similar.ingredient_key(i) not in keys_b]
    only_b = [{"name": d or i, "role": role(i)} for _, i, d in b["composition"] if similar.ingredient_key(i) not in keys_a]
    match = similar.compare(fa, fb)
    return {"a": a.get("full") or "Ваш состав", "b": b.get("full", ""), "level": match["level"],
            "shared": shared, "only_a": only_a, "only_b": only_b,
            "note": "Порядок в списке говорит о доле лишь приблизительно; концентраций в составе нет."}

