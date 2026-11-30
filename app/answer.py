"""Короткий ответ словами прямо на вопрос клиента — только по проверенным данным.

Модель получает то, что уже нашёл и посчитал код, и пересказывает это в ответ на вопрос.
Текст проверяется: никаких новых средств, ингредиентов и чисел и никаких выводов против
вердиктов кода. Не прошёл проверку или модели нет — клиент видит только блоки с данными.

    MODEL_ANSWERS=0  отключить (один запрос к модели на вопрос вместо двух)
"""
import os
import re
from dataclasses import dataclass, field

from app import guard, intent, llm, mentions, reply
from app.groups import classify
from app.search import norm

ANSWER_TOKENS = 300
FACTS_LIMIT = 5000
ANSWER_LIMIT = 700

ANSWER = """Ты консультант по уходу за кожей лица. Ответь на вопрос клиента по-русски: 2–4 предложения, прямо по существу.
Используй только проверенные данные из сообщения. Не добавляй средства, ингредиенты, цифры и свойства, которых там нет.
Выводы о том, подходит ли средство и сочетается ли, не меняй. Не пересказывай данные целиком: клиент видит их ниже.
Если в данных нет ответа на вопрос, так и скажи. Без приветствий, списков и разметки."""

LATIN_OK = {"spf", "uv", "uva", "uvb", "ph", "inci", "aha", "bha", "pha"}
SERVICE = re.compile(r"[{}<>\[\]]|https?:|(?<![a-z])(?:id|json|tool|llm|ollama)(?![a-z])|инструмент|операци"
                     r"|(?<![a-zа-я0-9])[prр][1-9](?![0-9])", re.I)
PROMISES = re.compile(r"вылеч|излеч|исцел|лечит(?![а-я])|гарантир|100\s?%|(?:абсолютно|полностью) безопас", re.I)
NEGATION = re.compile(r"(?<![а-яё])(?:не|нет|ни|без)(?![а-яё])|отсутству")
ABSENT_WORDS = re.compile(r"(?<![а-яё])(?:нет|без)(?![а-яё])|не содерж|не найден|не обнаруж|отсутству")
FITS = re.compile(r"(?<!не )(?<![а-яё])(?:подойд[её]т|подойдут|подходит|подходят)")
NOT_FITS = re.compile(r"(?<![а-яё])не (?:очень )?(?:подойд|подход)")
TOGETHER = re.compile(r"(?<!не )(?<!нельзя )(?:можно (?:смело )?(?:использовать |сочетать |наносить )?вместе"
                      r"|хорошо сочета|отлично сочета|(?<![а-яё])совместимы)")
NO_IRRITANTS = re.compile(r"раздражител[а-я]* (?:в составе )?(?:нет|не найден|не обнаруж|отсутству)"
                          r"|нет (?:явных |никаких )?раздраж|не содержит раздраж|без раздраж")


def enabled() -> bool:
    return os.environ.get("MODEL_ANSWERS", "").strip() != "0"


@dataclass
class Claims:
    """Что код установил наверняка: ответ модели не должен этому противоречить."""
    present: list = field(default_factory=list)    # вещества, найденные в составе
    absent: list = field(default_factory=list)     # спрошенные и не найденные
    verdicts: list[str] = field(default_factory=list)  # подходит ли: evidence | irritation | ok | none
    compat: list[str] = field(default_factory=list)    # сочетаемость, те же уровни
    irritants: bool = False                        # потенциальные раздражители найдены


def facts(events: list[dict], extra: list[str]) -> str:
    shown = [e for e in events if not (e["type"] == "block" and e["block"]["kind"] == "choices")]
    return "\n\n".join(x for x in (reply.to_text(shown), *extra) if x)[:FACTS_LIMIT]


def compose(question: str, goal: str, data: str) -> str:
    """LLMError: модель недоступна."""
    user = f"Вопрос клиента: {question[:800]}\nЦель: {goal[:200] or '—'}\n\nПроверенные данные:\n{data}"
    return llm.complete(ANSWER, user, max_tokens=ANSWER_TOKENS)


def _substances(text: str, lexicon) -> tuple[set[str], set[int]]:
    low = norm(text)
    keys = {s.key for s in intent.substances_in(low)}
    ids = {i for m in mentions.find_mentions(low, lexicon) if not guard.pure_group(m.term) for i in m.ids}
    return keys, ids


def _clauses(text: str) -> list[str]:
    return re.split(r"[.!?;,:]|\s(?:а|но|зато|однако|хотя)\s", text)


def verify(text: str, question: str, data: str, catalog, lexicon, claims: Claims) -> tuple[str | None, str]:
    """(готовый текст, почему отклонён)."""
    text = re.sub(r"[*#`_]+", "", text or "").strip()
    if not text:
        return None, "пусто"
    source = f"{question}\n{data}"
    low, known = text.lower(), source.lower()
    latin = set(re.findall(r"[a-z]+", known)) | LATIN_OK
    own = [w for w in re.findall(r"[a-zа-яё]+", low) if w not in latin]
    letters = "".join(own)
    if not letters or sum(c >= "а" for c in letters) < 0.8 * len(letters):
        return None, "не по-русски"
    if found := SERVICE.search(text):
        return None, f"служебное: {found.group()}"
    if found := PROMISES.search(text):
        return None, f"обещание: {found.group()}"
    numbers = {n.replace(",", ".") for n in re.findall(r"\d+(?:[.,]\d+)?", known)}
    if extra := [n for n in re.findall(r"\d+(?:[.,]\d+)?", low) if n.replace(",", ".") not in numbers]:
        return None, f"новые числа: {extra}"
    if extra := set(re.findall(r"[a-z]+", low)) - latin:
        return None, f"новые названия: {sorted(extra)}"
    for item in catalog.items.values():
        brand = item.brand.lower().removeprefix("the ")
        if len(brand) > 3 and re.search(rf"(?<![a-zа-яё]){re.escape(brand)}(?![a-zа-яё])", low) and brand not in known:
            return None, f"чужой бренд: {brand}"
    for match in catalog.mentions(text):
        if match.status != "none" and match.query.lower() not in known \
                and not any(catalog.items[i].full.lower() in known for i in match.ids):
            return None, f"чужое средство: {match.query}"
    keys, ids = _substances(text, lexicon)
    had, had_ids = _substances(source, lexicon)
    had |= {s.group for k in had if (s := intent.substance_by_key(k)) and s.group}
    for part in re.split(r"[,;:•|\n()]", source):  # группы по названиям из состава
        if re.search(r"[A-Za-z]", part):
            had |= set(classify(part.strip()))
    if had & {"aha", "bha", "pha"}:
        had.add("acid")
    if extra := keys - had:
        return None, f"новые вещества: {sorted(extra)}"
    if ids - had_ids:
        return None, "новые ингредиенты"
    absent, present = {s.key for s in claims.absent}, {s.key for s in claims.present}
    for clause in _clauses(low):
        named = {s.key for s in intent.substances_in(norm(clause))}
        if named & absent - present and not NEGATION.search(clause):
            return None, "приписано отсутствующее вещество"
        if named & present - absent and ABSENT_WORDS.search(clause):
            return None, "отрицается найденное вещество"
    if claims.verdicts and set(claims.verdicts) == {"evidence"} and FITS.search(low):
        return None, "против вердикта: не подходит"
    if claims.verdicts and set(claims.verdicts) == {"ok"} and NOT_FITS.search(low):
        return None, "против вердикта: подходит"
    if claims.compat and set(claims.compat) == {"evidence"} and TOGETHER.search(low):
        return None, "против вердикта о сочетании"
    if claims.irritants and NO_IRRITANTS.search(low):
        return None, "раздражители отрицаются"
    if len(text) > ANSWER_LIMIT:
        cut = text[:ANSWER_LIMIT]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        if end < 0:
            return None, "слишком длинно"
        text = cut[: end + 1]
    return text, ""
