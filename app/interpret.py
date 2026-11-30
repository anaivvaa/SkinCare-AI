"""Объяснения моделью поверх проверенных фактов: Skin Lab и Skin Journey.

Python считает факты; модель только формулирует их понятнее и предлагает осторожные гипотезы.
Каждая строка ответа проверяется (app/answer.py): нет новых средств, ингредиентов и чисел, нет выдуманных
концентраций, pH и клинических результатов, нет причинных выводов. Не прошла — строка отбрасывается.
Модели нет или MODEL_ANSWERS=0 — раздел работает на одних фактах.
"""
import json
import logging
import re

from app import answer, llm, mentions
from app.catalog import Catalog

log = logging.getLogger("skincare")

# общее для всех объяснений: модель не знает того, чего нет в данных
UNKNOWABLE = re.compile(r"клиническ|доказан|исследовани|научно|концентрац[а-я]* (?:высок|низк|достаточ|оптимал)"
                        r"|(?:высок|низк|достаточн|оптимальн)[а-я]* концентрац|(?<![a-zа-я])ph(?![a-zа-я])"
                        r"|безопас(?:ен|на|но|ны)\b|гипоаллерген|не вызовет|не забьёт|не забьет", re.I)
CAUSAL = re.compile(r"вызвал|вызыва|из-за|привел|привёл|приводит|потому что|послужил|стал[а-я]* причин"
                    r"|точно|однозначно|наверняка", re.I)
HEDGE = re.compile(r"возможно|может|могут|не исключено|стоит проверить|вероятно|похоже", re.I)


def _schema(fields: dict[str, str]) -> dict:
    props = {k: ({"type": "string"} if kind == "text" else {"type": "array", "items": {"type": "string"}, "maxItems": 3})
             for k, kind in fields.items()}
    return {"type": "object", "properties": props, "required": list(fields)}


def explain(conn, system: str, facts: str, fields: dict[str, str], claims: answer.Claims | None = None,
            forbid: tuple = (UNKNOWABLE,), hedged: tuple[str, ...] = ()) -> dict:
    """{"available": bool, поля...}. fields: имя -> "text" | "list". hedged: поля-гипотезы,
    в которых обязательна оговорка («возможно», «может»)."""
    if not answer.enabled():
        return {"available": False, "reason": "Объяснения модели отключены в настройках: показаны только проверенные факты."}
    try:
        raw = llm.complete(system, f"Проверенные данные:\n{facts[:answer.FACTS_LIMIT]}", schema=_schema(fields),
                           max_tokens=500)
        data = json.loads(raw)
    except llm.LLMError as exc:
        log.warning("Объяснение без модели: %s", exc)
        return {"available": False, "reason": "Модель сейчас недоступна: показаны только проверенные факты."}
    except ValueError:
        log.warning("Модель вернула не JSON: %.200s", raw)
        return {"available": False, "reason": "Объяснение не получилось: показаны только проверенные факты."}
    catalog = Catalog.load(conn)
    with conn.cursor() as cur:
        lexicon = mentions.load_lexicon(cur)
    conn.commit()
    claims = claims or answer.Claims()
    out: dict = {"available": True}

    def check(text) -> str | None:
        if not isinstance(text, str) or not text.strip():
            return None
        for rx in forbid:
            if rx.search(text):
                log.warning("Объяснение отклонено (%s): %.200s", rx.pattern[:30], text)
                return None
        clean, why = answer.verify(text, "", facts, catalog, lexicon, claims)
        if not clean:
            log.warning("Объяснение отклонено (%s): %.200s", why, text)
        return clean

    for name, kind in fields.items():
        value = data.get(name)
        if kind == "text":
            out[name] = check(value)
            if out[name] and name in hedged and not HEDGE.search(out[name]):
                out[name] = None
        else:
            items = [check(x) for x in (value if isinstance(value, list) else [])[:3]]
            out[name] = [x for x in items if x and (name not in hedged or HEDGE.search(x))]
    if not any(out[k] for k in fields):
        return {"available": False, "reason": "Объяснение модели не прошло проверку фактов: показаны только факты."}
    return out
