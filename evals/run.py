"""Проверочный набор вопросов (evals/cases.json) на фиксированном каталоге (evals/catalog.json).

    py -m evals.run --offline          поиск и инструменты по эталонным вызовам, без чата и модели
    py -m evals.run                    весь чат с настоящей локальной Ollama
    py -m evals.run --model qwen3:4b   то же с другой моделью, чтобы сравнить
    py -m evals.run --rules            весь чат без модели (ROUTER_MODE=rules)
    py -m evals.run --only S01,U06     отдельные вопросы
    py -m evals.run --semantic         диалоги с новыми формулировками (evals/semantic.json) на настоящей модели

Работает в отдельной базе (EVAL_DB_NAME, по умолчанию skincare_eval), схема в ней пересоздаётся.

Поля expect:
    tools / forbidden_tools   какое действие должно / не должно произойти (только весь чат)
    include / exclude / exact названия товаров среди показанных; last: последний в выдаче
    first_search_empty        первый поиск ничего не нашёл
    result_has                подстроки в результатах инструментов (только --offline)
    profile_after             поля профиля после разговора
    answer_any / answer_none  подстроки ответа, без учёта регистра (только весь чат)
"""
import argparse
import json
import os
import pathlib
import sys
import time

from app import chat, llm, planner, profile as profiles, reply
from app.db import get_connection
from app.search import norm, resolve_ingredients
from app.tools import Toolbox
from evals import scratch_db
from ingest.apply_tags import apply
from ingest.products import save_product

HERE = pathlib.Path(__file__).resolve().parent


def load_cases() -> list[dict]:
    return json.loads((HERE / "cases.json").read_text(encoding="utf-8"))


def seed(conn) -> None:
    catalog = json.loads((HERE / "catalog.json").read_text(encoding="utf-8"))
    ids = []
    for n, p in enumerate(catalog["products"], 1):
        ids.append(save_product(conn, {
            "brand": catalog["brand"], "name": p["name"], "category": p["category"],
            "source_url": f"https://eval.test/{n}",
            "ingredients": [{"position": i, "display_name": x, "inci_name": x}
                            for i, x in enumerate(p["ingredients"], 1)]}))
    apply(conn)
    with conn, conn.cursor() as cur:
        for product_id, p in zip(ids, catalog["products"]):
            cur.execute("UPDATE products SET price = %s, spf = %s WHERE id = %s",
                        (p["price"], p["spf"], product_id))
        for name, ref in catalog["reference"].items():
            cur.execute("UPDATE ingredients SET functions = %s, description = %s WHERE name_norm = %s",
                        (ref["functions"], ref["description"], norm(name)))


def prepare():
    """Чистая база с проверочным каталогом."""
    scratch_db.reset(os.environ.get("EVAL_DB_NAME", "skincare_eval"))
    conn = get_connection()
    seed(conn)
    return conn


def _with_ids(conn, value):
    """«@Название товара» -> id."""
    if isinstance(value, dict):
        return {k: _with_ids(conn, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_with_ids(conn, v) for v in value]
    if isinstance(value, str) and value.startswith("@"):
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM products WHERE name = %s", (value[1:],))
            return cur.fetchone()[0]
    return value


# какое действие чата соответствует инструменту из набора
ACTIONS = {"search_products": {"recommend", "routine"}, "get_ingredient_info": {"ingredient_info"},
           "get_group_info": {"ingredient_info"}, "search_knowledge": {"ingredient_info", "skin_advice", "general"},
           "check_compatibility": {"compatibility"}, "compare_products": {"compare"},
           "get_user_profile": {"profile_show"}}


class Trace:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []  # (инструмент, результат JSON)
        self.products: list[str] = []
        self.searches: list[int] = []  # сколько товаров вернул каждый поиск
        self.answer = ""
        self.errors: list[str] = []
        self.intent = ""
        self.profile_changed = False
        self.model_calls = 0

    def add(self, name: str, result) -> None:
        self.calls.append((name, result.to_json()))
        if result.is_error:
            self.errors.append(f"{name}: {result.data.get('error')}")
        if name == "search_products" and not result.is_error:
            self.searches.append(len(result.products))
        self.show(p["name"] for p in result.products)

    def show(self, names) -> None:
        self.products += [n for n in names if n not in self.products]

    def done(self, tool: str) -> bool:
        return self.profile_changed if tool == "update_user_profile" else self.intent in ACTIONS[tool]


def run_offline(conn, case: dict, profile_id: str) -> Trace:
    trace = Trace()
    toolbox = Toolbox(conn, profile_id)
    for call in case["reference"]:
        trace.add(call["tool"], toolbox.run(call["tool"], _with_ids(conn, call["input"])))
    return trace


def run_live(conn, case: dict, profile_id: str) -> Trace:
    trace = Trace()
    original = llm.complete

    def counted(*args, **kwargs):
        trace.model_calls += 1
        return original(*args, **kwargs)

    llm.complete = counted
    try:
        history = _with_ids(conn, case.get("history", []))
        events = list(chat.handle_chat(conn, case["question"], history, profile_id=profile_id))
    finally:
        llm.complete = original
    state = next(e["state"] for e in events if e["type"] == "state")
    trace.intent = state.get("last_intent") or "general"
    trace.profile_changed = any(e["type"] == "profile" for e in events)
    trace.errors = [e["message"] for e in events if e["type"] == "error"]
    trace.answer = reply.to_text(events)
    cards = [p["name"] for e in events if e["type"] == "products" for p in e["items"]]
    trace.show(cards)
    if trace.intent == "recommend":
        trace.searches.append(len(cards))
    elif trace.intent in ("compare", "compatibility", "routine"):  # товары без карточек
        with conn.cursor() as cur:
            for product_id in state.get("listed_ids", []):
                cur.execute("SELECT name FROM products WHERE id = %s", (product_id,))
                trace.show([cur.fetchone()[0]])
        conn.commit()
    return trace


def check(conn, case: dict, trace: Trace, profile_id: str, live: bool) -> list[str]:
    expect, problems = case["expect"], list(trace.errors)
    names = trace.products
    results = "\n".join(r for _, r in trace.calls)
    if missing := [n for n in expect.get("include", []) if n not in names]:
        problems.append(f"нет товаров {missing}, показаны {names}")
    if extra := [n for n in expect.get("exclude", []) if n in names]:
        problems.append(f"лишние товары {extra}")
    if "exact" in expect and set(names) != set(expect["exact"]):
        problems.append(f"ожидались {expect['exact']}, показаны {names}")
    if "last" in expect and (not names or names[-1] != expect["last"]):
        problems.append(f"последним должен быть {expect['last']}: {names}")
    if expect.get("first_search_empty") and trace.searches[:1] != [0]:
        problems.append(f"первый поиск должен быть пустым: {trace.searches}")
    if "profile_after" in expect:
        saved = profiles.load(conn, profile_id).model_dump()
        with conn.cursor() as cur:
            for key, wanted in expect["profile_after"].items():
                got = saved[key]
                if key == "avoid_ingredients":  # «niacinamide» и «ниацинамид» — одно и то же
                    got = resolve_ingredients(cur, got)[0]
                    wanted = resolve_ingredients(cur, wanted)[0]
                if sorted(got) != sorted(wanted):
                    problems.append(f"профиль {key}: {saved[key]}, ожидалось {expect['profile_after'][key]}")
        conn.commit()
    if not live:
        problems += [f"в результатах нет «{s}»" for s in expect.get("result_has", []) if s not in results]
        return problems
    if missing := [t for t in expect.get("tools", []) if not trace.done(t)]:
        problems.append(f"не выполнено действие {missing}, понято как {trace.intent}")
    if extra := [t for t in expect.get("forbidden_tools", []) if trace.done(t)]:
        problems.append(f"выполнено лишнее действие {extra}")
    low = trace.answer.lower()
    if "answer_any" in expect and not any(s.lower() in low for s in expect["answer_any"]):
        problems.append(f"в ответе нет ни одной из строк {expect['answer_any']}: {trace.answer[:300]}")
    problems += [f"в ответе есть «{s}»" for s in expect.get("answer_none", []) if s.lower() in low]
    return problems


def run_case(conn, case: dict, live: bool) -> tuple[list[str], Trace]:
    profile_id = f"eval-profile-{case['id']}"
    with conn:
        profiles.delete(conn, profile_id)
        if "profile" in case:
            profiles.save(conn, profile_id, profiles.Profile(**case["profile"]))
    trace = (run_live if live else run_offline)(conn, case, profile_id)
    return check(conn, case, trace, profile_id, live), trace


def load_dialogs() -> list[dict]:
    return json.loads((HERE / "semantic.json").read_text(encoding="utf-8"))["dialogs"]


def check_turn(conn, expect: dict, events: list[dict], state: dict, before: dict, ops: list[str]) -> list[str]:
    """Что не так в одном ходе диалога. ops — операции плана, по которому шёл ответ."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, name FROM products")
        names = dict(cur.fetchall())
    conn.commit()
    text = reply.to_text(events)
    low = text.lower()
    cards = [p["name"] for e in events if e["type"] == "products" for p in e["items"]]
    kinds = {e["block"]["kind"] for e in events if e["type"] == "block"}
    problems = [e["message"] for e in events if e["type"] == "error"]
    if missing := [o for o in expect.get("ops", []) if o not in ops]:
        problems.append(f"в плане нет операций {missing}: {ops}")
    if missing := [n for n in expect.get("cards", []) if n not in cards]:
        problems.append(f"нет карточек {missing}: {cards}")
    if extra := [n for n in expect.get("not", []) if n in cards]:
        problems.append(f"лишние карточки {extra}")
    if expect.get("no_cards") and cards or expect.get("has_cards") and not cards:
        problems.append(f"карточки: {cards}")
    if missing := [k for k in expect.get("blocks", []) if k not in kinds]:
        problems.append(f"нет блоков {missing}: {sorted(kinds)}")
    problems += [f"в ответе нет «{x}»" for x in expect.get("text", []) if x.lower() not in low]
    if "any" in expect and not any(x.lower() in low for x in expect["any"]):
        problems.append(f"в ответе нет ни одной из строк {expect['any']}: {text[:300]}")
    if expect.get("clarify") and not state.get("pending"):
        problems.append(f"нет уточняющего вопроса: {text[:300]}")
    if "skin" in expect and state.get("skin_types") != expect["skin"]:
        problems.append(f"тип кожи: {state.get('skin_types')}")
    if "product" in expect and names.get(state.get("product_id")) != expect["product"]:
        problems.append(f"обсуждается {names.get(state.get('product_id'))}, а не {expect['product']}")
    if "about" in expect:
        listed = before.get("listed_ids", [])
        wanted = listed[expect["about"] - 1] if len(listed) >= expect["about"] else None
        if wanted is None or state.get("product_id") != wanted:
            problems.append(f"речь не о средстве №{expect['about']}")
    return problems


def run_dialog(conn, dialog: dict) -> list[tuple[str, list[str], int, float]]:
    """(вопрос, замечания, обращений к модели, секунд) по каждому ходу, с настоящей моделью."""
    state: dict = {}
    out = []
    complete, understand = llm.complete, planner.understand
    calls, ops = [], []

    def counted(*args, **kwargs):
        calls.append(1)
        return complete(*args, **kwargs)

    def recorded(*args):
        plan = understand(*args)
        ops.extend(o.op for o in plan.operations) if plan else None
        return plan

    llm.complete, planner.understand = counted, recorded
    try:
        for turn in dialog["turns"]:
            calls.clear()
            ops.clear()
            started = time.perf_counter()
            events = list(chat.handle_chat(conn, turn["q"], state=state))
            seconds = round(time.perf_counter() - started, 1)
            after = next(e["state"] for e in events if e["type"] == "state")
            expect = dict(turn["expect"])
            if "plan" not in turn:  # продолжение по прежнему плану: разбора нет
                expect.pop("ops", None)
            out.append((turn["q"], check_turn(conn, expect, events, after, state, ops), len(calls), seconds))
            state = after
    finally:
        llm.complete, planner.understand = complete, understand
    return out


def semantic(conn, only: set[str] | None) -> None:
    failed = total = 0
    for dialog in load_dialogs():
        if only and dialog["id"] not in only:
            continue
        for question, problems, calls, seconds in run_dialog(conn, dialog):
            total += 1
            failed += bool(problems)
            print(f"{'FAIL' if problems else 'ok  '} {dialog['id']}  {question}  "
                  f"[{seconds} с, обращений к модели: {calls}]", flush=True)
            for p in problems:
                print("       ", p)
    print(f"\nПройдено ходов: {total - failed} из {total}")
    sys.exit(1 if failed else 0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--rules", action="store_true", help="весь чат без модели")
    ap.add_argument("--only", help="номера через запятую")
    ap.add_argument("--semantic", action="store_true", help="диалоги evals/semantic.json на настоящей модели")
    ap.add_argument("--model", help="модель Ollama вместо OLLAMA_MODEL")
    args = ap.parse_args()
    live = not args.offline
    if args.model:
        os.environ["OLLAMA_MODEL"] = args.model
    if args.rules:
        os.environ["ROUTER_MODE"] = "rules"
    elif live:
        try:
            llm.check()
        except llm.LLMError as exc:
            sys.exit(f"{exc} (или запустите с --offline либо --rules)")
        print(f"Модель: {llm.model_name()}")
    if args.semantic:
        if args.offline or args.rules:
            sys.exit("--semantic проверяет настоящую модель: без --offline и --rules")
        conn = prepare()
        semantic(conn, set(args.only.split(",")) if args.only else None)

    cases = load_cases()
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    conn = prepare()
    report, failed, skipped = [], 0, 0
    for case in cases:
        if not live and not case["reference"]:
            skipped += 1
            continue
        started = time.perf_counter()
        problems, trace = run_case(conn, case, live)
        seconds = round(time.perf_counter() - started, 1)
        failed += bool(problems)
        note = f"  [{seconds} с, обращений к модели: {trace.model_calls}]" if live else ""
        print(f"{'FAIL' if problems else 'ok  '} {case['id']}  {case['question']}{note}", flush=True)
        for p in problems:
            print("       ", p)
        report.append({"id": case["id"], "problems": problems, "intent": trace.intent,
                       "products": trace.products, "answer": trace.answer, "seconds": seconds})
    conn.close()
    (HERE / "last_run.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nПройдено {len(report) - failed} из {len(report)}"
          + (f", пропущено без эталонных вызовов: {skipped}" if skipped else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
