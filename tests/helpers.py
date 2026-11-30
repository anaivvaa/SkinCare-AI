import os
import re

from app import chat
from evals import scratch_db

# служебное, чего клиент видеть не должен
FORBIDDEN = re.compile(r"намерени|обработчик|handler|intent|(?<![a-z])sql(?![a-z])|select |json|<think|traceback|exception"
                       r"|search_products|check_compatib|get_[a-z_]+|инструмент|без обращения к базе|⚠️|[{}]|(?<![a-z])id ?[=:] ?\d"
                       r"|роутер|маршрутизац|llm|ollama|none(?![a-z])", re.IGNORECASE)


def reset_schema():
    """Пустая схема в тестовой базе (имя обязано оканчиваться на _test)."""
    scratch_db.reset(os.environ["DB_NAME"])


def strings(value, key: str = "") -> list[str]:
    """Все тексты, которые увидит клиент."""
    if isinstance(value, str):
        return [] if key in ("type", "kind", "level", "category", "link") else [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in strings(v, k)]
    if isinstance(value, list):
        return [s for v in value for s in strings(v, key)]
    return []


class Answer:
    def __init__(self, events: list[dict]):
        self.events = events
        self.blocks = [e["block"] for e in events if e["type"] == "block"]
        self.cards = [p for e in events if e["type"] == "products" for p in e["items"]]
        self.names = [p["name"] for p in self.cards]
        self.errors = [e["message"] for e in events if e["type"] == "error"]
        self.text = "\n".join(s for e in events if e["type"] not in ("state", "profile") for s in strings(e))

    def of(self, kind: str) -> list[dict]:
        return [b for b in self.blocks if b["kind"] == kind]


class Talk:
    """Один диалог: как страница, возвращает серверу его же память. Новый объект — новый диалог."""

    def __init__(self, conn, **options):
        self.conn, self.options, self.state = conn, options, None

    def __call__(self, question: str) -> Answer:
        events = list(chat.handle_chat(self.conn, question, state=self.state, **self.options))
        assert [e["type"] for e in events[-2:]] == ["state", "done"], events
        assert {e["type"] for e in events} <= {"block", "products", "profile", "error", "state", "done"}
        self.state = events[-2]["state"]
        answer = Answer(events)
        found = FORBIDDEN.search(answer.text)
        assert not found, f"служебное в ответе: {found.group()!r}\n{answer.text}"
        return answer


def seed_real(conn) -> dict[int, int]:
    """Снимок реальной базы (tests/data/real_catalog.json): ref -> id товара в тестовой базе."""
    import json
    from pathlib import Path

    from ingest.apply_tags import apply
    from ingest.products import save_product
    data = json.loads((Path(__file__).parent / "data" / "real_catalog.json").read_text(encoding="utf-8"))
    ids = {}
    for p in data["products"]:
        ids[p["ref"]] = save_product(conn, {"brand": p["brand"], "name": p["name"], "category": p["category"],
                                            "source_url": p["source_url"], "ingredients": p["ingredients"]})
    with conn, conn.cursor() as cur:
        for p in data["products"]:
            cur.execute("UPDATE products SET area = %s, discontinued = %s, duplicate_of = %s WHERE id = %s",
                        (p["area"], p["discontinued"], ids.get(p["duplicate_of"]), ids[p["ref"]]))
    apply(conn)
    return ids
