"""Понимание запроса: вопрос клиента + контекст диалога -> план операций по строгой схеме.

Модель решает, ЧТО нужно сделать: цель, о каких средствах речь, ограничения и операции.
Составов она здесь не получает и о средствах ничего не утверждает. Всё, что она вернула,
проверяет этот файл:
  - значения только из списков схемы, лишние поля и чужие типы не принимаются;
  - ссылки на средства — по памяти диалога, названия — только прозвучавшие в вопросе;
  - прямо названные клиентом условия (app/guard.py) модель отменить не может.
Операции выполняет app/chat.py существующими обработчиками. Если модель недоступна
или план негоден, вопрос разбирают правила app/intent.py.

    ROUTER_MODE=hybrid   (по умолчанию) короткие однозначные команды без модели, остальное — план модели
    ROUTER_MODE=model    план модели на каждом вопросе (кроме приветствий и тревожных симптомов)
    ROUTER_MODE=rules    без модели
"""
import dataclasses
import difflib
import json
import logging
import re
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app import answer, guard, intent, llm, mentions, reply
from app.catalog import GENERIC, TOKEN, Match
from app.dialog import BASE_SKIN, State
from app.groups import COMPONENTS
from app.search import Concern, SkinType, norm
from app.text import clean_text

log = logging.getLogger("skincare")

MAX_OPERATIONS = 4
CONTEXT_PRODUCTS = 8
PLAN_TOKENS = 500

# операция -> (обработчик app/chat.py, что она делает: попадает в подсказку модели)
OPERATIONS = {
    "get_product": ("find_product", "найти средство по названию и показать карточку"),
    "analyze_composition": ("composition", "любой вопрос о том, что внутри средства и как это действует"),
    "check_suitability": ("suitability", "подойдёт ли средство коже клиента, не навредит ли ей"),
    "search_products": ("recommend", "подобрать средства по условиям"),
    "compare_products": ("compare", "сравнить средства, выбрать из них"),
    "check_compatibility": ("compatibility", "можно ли использовать вместе средства или ингредиенты"),
    "find_alternatives": ("find_alternatives", "аналог, замена или похожее на конкретное средство"),
    "build_routine": ("routine", "составить уход на утро и вечер"),
    "change_routine": ("routine", "заменить средство в уже составленном уходе"),
    "review_routine": ("analyze_routine", "проверить уход, которым клиент уже пользуется"),
    "explain_ingredient": ("ingredient_info", "что такое ингредиент или группа, зачем нужен"),
    "skin_advice": ("skin_advice", "что нужно и чего избегать при типе кожи или проблеме"),
    "how_to_use": ("usage", "как, когда, как часто и в каком порядке наносить"),
    "profile": ("profile_save", "показать, запомнить или снять сведения о клиенте (action)"),
    "general_question": ("general", "другой вопрос об уходе за кожей"),
    "off_topic": ("off_face", "не об уходе за кожей лица"),
}
# операции, которые работают с названным или обсуждаемым средством
PRODUCT_OPS = ("get_product", "analyze_composition", "check_suitability", "compare_products",
               "check_compatibility", "find_alternatives", "how_to_use", "change_routine")
SUBSTANCE_OPS = ("analyze_composition", "check_compatibility", "explain_ingredient", "skin_advice", "how_to_use")
# после них клиенту нужен ответ словами, а не только блоки с данными (app/answer.py)
INFORMATIVE = ("analyze_composition", "check_suitability", "compare_products", "check_compatibility", "how_to_use",
               "explain_ingredient", "skin_advice")

SECTIONS = ("full_list", "overview", "actives", "irritants", "hydrating", "soothing", "repair", "uv", "formula")
PAGING = ("none", "more", "other_brands", "all")
TIMES = ("any", "morning", "evening")
ACTIONS = ("show", "save", "remove")
CATEGORIES = ("none", "cleanser", "toner", "serum", "moisturizer", "sunscreen", "mask")


# ---------------------------------------------------------------- строгая схема
class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Name = Annotated[str, StringConstraints(max_length=160)]


class Operation(_Strict):
    op: Literal[tuple(OPERATIONS)]
    products: list[Name] = Field(default_factory=list, max_length=5)
    ingredients: list[Name] = Field(default_factory=list, max_length=6)
    category: Literal[CATEGORIES] = "none"
    sections: list[Literal[SECTIONS]] = Field(default_factory=list, max_length=len(SECTIONS))
    paging: Literal[PAGING] = "none"
    time: Literal[TIMES] = "any"
    action: Literal[ACTIONS] = "show"


class QueryPlan(_Strict):
    goal: str = Field("", max_length=400)
    operations: list[Operation] = Field(default_factory=list, max_length=MAX_OPERATIONS)
    skin: list[SkinType] = Field(default_factory=list, max_length=5)
    concerns: list[Concern] = Field(default_factory=list, max_length=7)
    avoid: list[Name] = Field(default_factory=list, max_length=12)
    require: list[Name] = Field(default_factory=list, max_length=8)
    max_price: float | None = Field(None, ge=0)
    continues: bool = False
    clarify: str = Field("", max_length=400)


def _list(items: dict, limit: int) -> dict:
    return {"type": "array", "items": items, "maxItems": limit}


def _one(values) -> dict:
    return {"type": "string", "enum": list(values)}


_TEXT = {"type": "string"}
# форма ответа для Ollama (format): те же поля, что в моделях выше
SCHEMA = {"type": "object", "required": ["goal", "operations"], "properties": {
    "goal": _TEXT,
    "operations": _list({"type": "object", "required": ["op", "products"], "properties": {
        "op": _one(OPERATIONS), "products": _list(_TEXT, 3), "ingredients": _list(_TEXT, 4),
        "category": _one(CATEGORIES), "sections": _list(_one(SECTIONS), 4), "paging": _one(PAGING),
        "time": _one(TIMES), "action": _one(ACTIONS)}}, MAX_OPERATIONS),
    "skin": _list(_one(get_args(SkinType)), 3), "concerns": _list(_one(get_args(Concern)), 4),
    "avoid": _list(_TEXT, 8), "require": _list(_TEXT, 6), "max_price": {"type": "integer"},
    "continues": {"type": "boolean"}, "clarify": _TEXT}}

PROMPT = """Ты разбираешь запросы клиента консультанта по уходу за кожей лица. Не отвечай на вопрос: составь план действий в JSON.
goal — что клиент хочет узнать или получить, одной фразой.
operations — действия по порядку, не больше четырёх. op:
""" + "\n".join(f"{name} — {about}" for name, (_, about) in OPERATIONS.items()) + """
products — о каких средствах действие: ссылка из контекста (P1, P2), R1 — первое средство из результата предыдущей операции этого плана, или название дословно из вопроса. Названия не выдумывай. Не о конкретном средстве — [].
ingredients — ингредиенты и группы, о которых спрашивают.
category — тип средства: cleanser, toner, serum, moisturizer, sunscreen, mask.
sections — что интересует в составе: full_list (весь список), overview (общий разбор), actives, irritants (раздражители, отдушки, спирт), hydrating, soothing, repair (барьер), uv, formula (силиконы, комедогенные).
paging — more (ещё варианты), other_brands (другие марки), all (все подходящие).
time — morning или evening, если речь об утре или вечере.
action — для profile: show, save, remove.
Вне operations:
skin — тип кожи клиента, если следует из слов: oily, dry, combination, sensitive, normal.
concerns — acne, pores, pigmentation, aging, redness, dehydration, barrier.
avoid — чего клиент не хочет в составе: fragrance, essential_oil, oil, alcohol_denat, silicone, sulfate, acid, retinoid или название ингредиента.
require — что обязательно должно быть в составе.
max_price — бюджет числом.
continues — true, если это уточнение прошлого запроса.
clarify — вопрос клиенту, только если непонятно, что нужно или о каком средстве речь; тогда operations пустой.
Примеры (в контексте P1 = Alpha Toner, сейчас обсуждаем):
Вопрос: после него лицо потом не горит? кожа у меня капризная
{"goal":"не вызовет ли тоник раздражение","operations":[{"op":"analyze_composition","products":["P1"],"sections":["irritants"]},{"op":"check_suitability","products":["P1"]}],"skin":["sensitive"]}
Вопрос: к обеду весь блещу, чем бы увлажниться, только чтоб ничем не пахло
{"goal":"подобрать увлажняющее средство","operations":[{"op":"search_products","products":[],"category":"moisturizer"}],"skin":["oily"],"avoid":["fragrance"]}
Вопрос: а у других марок такое есть?
{"goal":"варианты других брендов","operations":[{"op":"search_products","products":[],"paging":"other_brands"}],"continues":true}
Вопрос: чем бы заменить Beta Cream и можно ли замену с ретинолом
{"goal":"аналог и его сочетаемость","operations":[{"op":"find_alternatives","products":["Beta Cream"]},{"op":"check_compatibility","products":["R1"],"ingredients":["ретинол"]}]}
Вопрос: вечерний крем в этом уходе мне не зашёл
{"goal":"заменить крем вечером","operations":[{"op":"change_routine","products":[],"category":"moisturizer","time":"evening"}],"continues":true}
Вопрос (средств в разговоре нет): а он вообще нормальный?
{"goal":"оценить средство","operations":[],"clarify":"О каком средстве речь? Напишите название."}"""


def parse(raw: str) -> tuple[QueryPlan | None, str]:
    """(план, почему не принят)."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "это не JSON"
    if not isinstance(data, dict):
        return None, "нужен объект"
    operations = data.get("operations")
    if isinstance(operations, list) and len(operations) > MAX_OPERATIONS:
        log.warning("План из %s операций сокращён до %s", len(operations), MAX_OPERATIONS)
        data["operations"] = operations[:MAX_OPERATIONS]
    try:
        plan = QueryPlan.model_validate(data)
    except ValidationError as exc:
        return None, "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:3])
    for op in plan.operations:  # «#12» — внутренняя ссылка кода, модели она недоступна
        op.products = [p for p in op.products if p.strip() and not p.strip().startswith("#")]
    if not plan.operations and "?" not in plan.clarify:
        return None, "нет ни операций, ни уточняющего вопроса"
    return plan, ""


def restore(stored) -> tuple[QueryPlan, int] | None:
    """Отложенный план из состояния диалога. Оно хранится у клиента, поэтому проверяется заново."""
    try:
        return QueryPlan.model_validate(stored["plan"]), max(0, int(stored["start"]))
    except (ValidationError, KeyError, TypeError, ValueError):
        return None


def understand(question: str, context: str) -> QueryPlan | None:
    """Не больше двух обращений к модели. None: ответу доверять нельзя. LLMError: модель недоступна."""
    user = f"{context}\n\nВопрос клиента: {question[:800]}"
    for attempt in (1, 2):
        raw = llm.complete(PROMPT, user, schema=SCHEMA, max_tokens=PLAN_TOKENS)
        plan, problem = parse(raw)
        if plan:
            return plan
        log.warning("План не принят (попытка %s): %s. Ответ: %.200s", attempt, problem, raw)
        user += f"\n\nПрошлый ответ не принят: {problem}. Верни JSON строго по схеме."
    return None


UNCLEAR_QUESTION = "Уточните, пожалуйста, о чём вы: о каком средстве или какой задаче речь?"


def clarification(text: str, question: str, catalog) -> str:
    """Уточняющий вопрос модели: только обычный текст без служебного и без выдуманных названий."""
    text = " ".join(text.split())
    asked = question.lower()
    latin = set(re.findall(r"[a-z]+", asked)) | {"spf", "uv", "ph"}
    invented = set(re.findall(r"[a-z]+", text.lower())) - latin or any(
        m.status != "none" and m.query.lower() not in asked for m in catalog.mentions(text))
    if invented or not 8 <= len(text) <= 200 or "?" not in text or answer.SERVICE.search(text):
        return UNCLEAR_QUESTION
    return text


# ---------------------------------------------------------------- контекст диалога
_ACTION_OF = {handler: name for name, (handler, _) in reversed(OPERATIONS.items())}


def context(state: State, catalog, skin_types: list[str]) -> tuple[str, dict[str, int]]:
    """(краткий пересказ разговора для модели, ссылки «P1» -> id). Составы сюда не входят."""
    items = catalog.items
    listed = [i for i in state.listed_ids if i in items]
    ids = listed[:CONTEXT_PRODUCTS]
    built = state.built.steps if state.built else []
    for extra in (state.product_id, *state.compare_ids, state.analog.source if state.analog else None,
                  *(s.id for s in built)):
        if extra in items and extra not in ids and len(ids) < CONTEXT_PRODUCTS + 4:
            ids.append(extra)
    refs = {f"P{n}": i for n, i in enumerate(ids, 1)}
    label = {i: key for key, i in refs.items()}
    lines = ["Средства из разговора:" if ids else "Средств в разговоре ещё не было."]
    for key, i in refs.items():
        notes = [f"№{listed.index(i) + 1} в последнем списке"] if i in listed else []
        if i == state.product_id:
            notes.append("сейчас обсуждаем")
        kind = reply.CATEGORY.get(items[i].category, "средство")
        lines.append(f"{key} = {items[i].full} ({kind})" + (": " + ", ".join(notes) if notes else ""))
    if len(listed) > CONTEXT_PRODUCTS:
        lines.append(f"Всего в последнем списке: {len(listed)}.")
    for when, name in (("am", "утро"), ("pm", "вечер")):
        steps = [f"{s.title} {label.get(s.id, '—')}" for s in built if s.when == when]
        if steps:
            lines.append(f"Составленный уход, {name}: " + ", ".join(steps))
    if state.analog and state.analog.source in label:
        lines.append(f"Искали аналоги для {label[state.analog.source]}.")
    if state.last_intent in _ACTION_OF:
        lines.append("Прошлое действие: " + _ACTION_OF[state.last_intent])
    search = state.search
    conditions = [*([search.category] if search.category else search.categories),
                  *(f"без {g}" for g in search.avoid_groups), *(f"без {t}" for t in search.avoid_ingredients),
                  *(f"с {t}" for t in [*search.want, *search.want_groups]), *search.concerns]
    if conditions and state.last_intent in ("recommend", "routine"):
        lines.append("Условия прошлого подбора: " + ", ".join(conditions))
    topics = [s.label for k in state.substances if (s := intent.substance_by_key(k))]
    if topics:
        lines.append("Ингредиенты из прошлого вопроса: " + ", ".join(topics))
    about = [*skin_types, *(["беременность"] if state.pregnant else []),
             *(f"без {x}" for x in [*state.lasting_groups, *state.lasting_ingredients])]
    if about:
        lines.append("О клиенте уже известно: " + ", ".join(about))
    if state.recent:
        lines.append("Прежние вопросы клиента: " + "; ".join(f"«{q}»" for q in state.recent))
    return "\n".join(lines), refs


# ---------------------------------------------------------------- команды без модели
# целиком совпавший вопрос: это тексты кнопок и столь же однозначные фразы
COMMAND = re.compile(
    r"(?:а )?(?:ещ[её]|другие)(?: варианты)?|другие бренды|покажи ещ[её](?: варианты)?"
    r"|покажи все(?: подходящие)?(?: средства| варианты)?|цена не важна"
    r"|ещ[её] варианты (?:очищающих средств|сыворотки|крема|spf)"
    r"|замени (?:очищение|сыворотку|тоник|крем|spf|средство) (?:утром|вечером)"
    r"|(?:покажи )?(?:полный )?состав(?: этого средства)?|покажи (?:полный )?состав(?: этого средства)?"
    r"|разбери состав|подойд[её]т ли он мне|с чем его сочетать, а с чем нет|составь уход|подбери крем"
    r"|что (?:ты |вы )?(?:помнишь|помните|знаешь|знаете) обо мне|мой профиль")
SHOW_NAMED = re.compile(r"(?:покажи|выведи) (?:мне )?(?:полный )?состав (?:средства )?¤")


def direct(question: str, router: intent.Router, strict: bool = False) -> bool:
    """Надо ли обойтись без модели. strict (ROUTER_MODE=model): только приветствия и безопасность."""
    text = norm(question)
    if intent.GREETING.match(text) or intent.THANKS.match(text) or intent.RESET.match(text) \
            or guard.SYMPTOMS.search(text):
        return True
    if strict:
        return False
    if COMMAND.fullmatch(text.strip(" .!?")):
        return True
    return bool(SHOW_NAMED.fullmatch(router.parse(question).text.strip(" .!?")))


# ---------------------------------------------------------------- проверка плана и разрешение ссылок
# «этот крем», «вторая», «он» вместо названия: такую ссылку код разрешает по самому вопросу
VAGUE = re.compile(r"(?:(?:эт[а-я]{0,3}|тот|та|то|те|же|он[аио]?|его|е[её]|их|них|мой|моя|мо[её]|нов[а-я]+|ваш[а-я]*"
                   r"|перв[а-я]+|втор[а-я]+|трет[а-я]+|последн[а-я]+|вечерн[а-я]+|утренн[а-я]+|средств[а-я]*"
                   r"|продукт[а-я]*|вариант[а-я]*|замен[а-я]*|аналог[а-я]*|крем[а-я]{0,3}|сыворотк[а-я]{0,3}"
                   r"|тоник[а-я]{0,3}|тонер[а-я]{0,3}|маск[а-я]{0,3}|пенк[а-я]{0,3}|гел[ья][а-я]?)(?:\s+|$))+")
def _words(text: str) -> list[str]:
    return TOKEN.findall(clean_text(text).lower())


def _stems(text: str) -> list[str]:
    return [w.replace("ё", "е") for w in re.findall(r"[a-zа-яё0-9]+", text.lower())]


def grounded(term: str, question: str) -> bool:
    """Прозвучало ли это в вопросе (с учётом окончаний): защита от выдуманных названий и условий."""
    said = _stems(question)
    words = [w for w in _stems(term) if len(w) >= 3]
    if any(word.startswith(w[:4]) for w in words for word in said):
        return True
    asked = {s.key for s in intent.substances_in(norm(question))}
    return any(s.key in asked for s in intent.substances_in(norm(term)))


def _uniq(items) -> list:
    return list(dict.fromkeys(items))


class Resolver:
    """Превращает операции плана в проверенные запросы для обработчиков, по одной и по порядку."""

    def __init__(self, router: intent.Router, state: State, plan: QueryPlan, question: str,
                 picks: dict[str, int], refs: dict[str, int]):
        self.router, self.catalog, self.state, self.plan = router, router.catalog, state, plan
        self.question, self.picks, self.refs = question, picks, refs
        self.base = router.parse(question, picks)
        self.mentions = self.catalog.mentions(question)
        listed = [i for i in state.listed_ids if i in self.catalog.items]
        self.listed = listed
        found = sorted((m.start(), n) for rx, n in intent.ORDINALS for m in rx.finditer(self.base.text))
        self.ordinals = [listed[n] for _, n in found if listed and n < len(listed)]

    # ------------------------------------------------ названия и ссылки
    def _named(self, name: str) -> Match | None:
        """Название из плана. None: в вопросе его не было, значит модель его придумала."""
        if name.lower() in self.picks:
            return Match("one", [self.picks[name.lower()]], name)
        found = self.catalog.find(name)
        words = {w for w in _words(name) if w not in GENERIC and len(w) > 1}

        def score(m: Match) -> float:
            other = {w for w in _words(m.query) if w not in GENERIC and len(w) > 1}
            shared = len(words & other) / len(words | other) if words | other else 0.0
            same = found.status != "none" and m.status != "none" and bool(set(found.ids) & set(m.ids))
            return shared + same

        best = max(self.mentions, key=score, default=None)  # то, что код сам нашёл в вопросе, точнее
        if best and score(best) >= 0.5:
            if best.query.lower() in self.picks:
                return Match("one", [self.picks[best.query.lower()]], best.query)
            return best
        said = _words(self.question)
        close = [w for w in words if any(difflib.SequenceMatcher(None, w, q).ratio() >= 0.8 for q in said)]
        if not words or len(close) * 2 < len(words) or not close:
            return None
        found.query = name
        return found

    def _targets(self, op: Operation, results: list[int]) -> tuple[list[int], list[Match], list[int], str | None]:
        """(товары, неопределённые названия, «о каком из этих?», названный тип без товара)."""
        if op.op not in PRODUCT_OPS:  # подбору, справке и профилю конкретное средство не нужно
            return [], [], [], None
        items = self.catalog.items
        ids: list[int] = []
        unresolved: list[Match] = []
        bad = False
        for raw in op.products:
            name = raw.strip().strip("«»\"' ")
            if m := re.fullmatch(r"#(\d+)", name):  # только из отложенного плана
                ids += [int(m[1])] if int(m[1]) in items else []
            elif m := re.match(r"[PpРр](\d{1,2})(?!\w)", name):  # «P1» и «P1 = название»
                ref = self.refs.get(f"P{int(m[1])}")
                ids += [ref] if ref in items else []
                bad |= ref not in items
            elif m := re.fullmatch(r"[Rr](\d{1,2})", name):
                n = int(m[1]) - 1
                ids += results[n:n + 1] if n >= 0 else []
                bad |= not results[n:n + 1] if n >= 0 else True
            elif ref := next((i for i in self.refs.values()
                              if norm(name) in (norm(items[i].full), norm(items[i].name))), None):
                ids.append(ref)  # название средства из разговора: оно не выдумано
            elif name and not VAGUE.fullmatch(norm(name)):
                match = self._named(name)
                if match is None:
                    log.warning("Модель назвала средство, которого нет в вопросе: %.100s", name)
                    bad = True
                elif match.status == "one":
                    ids.append(match.ids[0])
                else:
                    unresolved.append(match)
        single = sum(o.op in PRODUCT_OPS for o in self.plan.operations) == 1
        if self.ordinals and single and ids and not set(ids) & set(self.ordinals):
            ids = list(self.ordinals)  # «второй» код считает надёжнее модели
        pair = op.op == "compare_products"
        if pair and len(ids) + len(unresolved) < 2:
            ids = _uniq([*ids, *self.base.products, *results])
        elif op.op == "check_compatibility" and len(self.plan.operations) == 1 and len(ids) < 2:
            ids = _uniq([*ids, *self.base.products])  # второе средство из вопроса модель могла пропустить
        # названное в вопросе, но не найденное, не должно молча потеряться
        if not ids or pair and len(ids) < 2:
            unresolved += [m for m in self.base.unresolved if all(m.query != u.query for u in unresolved)]
        if ids or unresolved:
            return _uniq(ids), unresolved, [], None
        many = op.op in ("compare_products", "check_suitability")
        if bad and not self.base.products:  # ссылка в никуда: спрашиваем, а не берём что попало
            return [], [], self.listed[:5] if len(self.listed) > 1 else [], None
        if results and not bad:
            return results[:3 if many else 1], [], [], None
        if self.base.products:
            return list(self.base.products), [], [], None
        if self.base.ask_which or self.base.missing:
            return [], [], list(self.base.ask_which), self.base.missing
        between = op.op == "check_compatibility" and len(op.ingredients) >= 2  # вопрос об ингредиентах
        # «как наносить» без ссылки на средство — общий вопрос: местоимения код уже разрешил выше
        if between or op.op in ("compare_products", "change_routine", "how_to_use"):
            return [], [], [], None
        if self.state.product_id in items:
            return [self.state.product_id], [], [], None
        if op.op == "check_suitability":  # оценит все показанные
            return [], [], [], None
        if len(self.listed) == 1:
            return list(self.listed), [], [], None
        return [], [], self.listed[:5], None

    # ------------------------------------------------ ингредиенты и условия
    def _substances(self, op: Operation) -> tuple[list[intent.Substance], list[str]]:
        if op.op not in SUBSTANCE_OPS:
            return [], []
        found, unknown = [], []
        for term in op.ingredients:
            known = [s for s in intent.substances_in(norm(term), self.router.lexicon)]
            if grounded(term, self.question):
                found += known
                unknown += [] if known else [term.strip()]
            else:  # «а там это есть?» — вещество из прошлого вопроса
                found += [s for s in known if s.key in self.state.substances]
        if sum(o.op in SUBSTANCE_OPS for o in self.plan.operations) == 1:
            found += self.base.substances  # то, что клиент назвал сам, модель могла пропустить
        return list({s.key: s for s in found}.values()), unknown

    def _said(self, category: str = "none") -> guard.Said:
        """Условия: что код нашёл в словах клиента плюс то, что понял из них план."""
        base, plan = self.base.said, self.plan
        said = dataclasses.replace(base, **{f.name: list(v) for f in dataclasses.fields(base)
                                            if isinstance(v := getattr(base, f.name), list)})
        typed = any(s in BASE_SKIN for s in said.skin)  # названный клиентом тип кожи модель не меняет
        said.skin = _uniq([*said.skin, *(s for s in plan.skin if s == "sensitive" or not typed)])
        said.concerns = _uniq([*said.concerns, *plan.concerns])
        for term in plan.avoid:  # лишнее исключение безопасно, но требование клиента важнее
            groups = [g] if (g := guard.pure_group(term)) else guard.groups_in(norm(term))
            if groups:
                said.groups += [g for g in groups if g not in said.required and g not in said.allow
                                and g not in said.groups]
            elif grounded(term, self.question):
                known = [m.term for m in mentions.find_mentions(norm(term), self.router.lexicon)]
                if known:
                    said.avoid = _uniq([*said.avoid, *(t for t in known if t not in said.wanted)])
                elif not said.avoid and not said.unrecognized:
                    said.unrecognized.append(term.strip())
        for term in plan.require:  # обязательное в составе принимается только из слов клиента
            if not grounded(term, self.question):
                continue
            group = guard.pure_group(term) or next(iter(guard.groups_in(norm(term))), None)
            if group:
                if group in COMPONENTS and group not in said.groups and group not in said.required:
                    said.required.append(group)
                continue
            known = [m.term for m in mentions.find_mentions(norm(term), self.router.lexicon)]
            if known and not said.wanted:
                said.wanted = [t for t in known if t not in said.avoid]
            elif not known and not said.unknown_wanted:
                said.unknown_wanted.append(term.strip())
        if plan.max_price and not said.price and str(int(plan.max_price)) in self.question.replace(" ", ""):
            said.price = float(plan.max_price)
        if category != "none":
            said.categories, said.category = [category], category
        return said

    def _drop_foreign(self, said: guard.Said) -> None:
        """«Найди замену и проверь её с ретинолом»: ретинол относится к проверке, а не к условиям подбора."""
        def keys(term: str) -> set[str]:
            return {x for s in intent.substances_in(norm(term), self.router.lexicon) for x in (s.key, s.group) if x}

        if len(self.plan.operations) > 1:  # «с …» в соседней части вопроса — не требование к составу
            said.unknown_wanted = [t for t in said.unknown_wanted
                                   if t not in self.base.said.unknown_wanted or t in self.plan.require]
        foreign = {x for o in self.plan.operations if o.op in SUBSTANCE_OPS for t in o.ingredients for x in keys(t)}
        foreign -= {x for t in self.plan.require for x in keys(t)}
        if foreign:
            said.wanted = [t for t in said.wanted if not keys(t) & foreign]
            said.required = [g for g in said.required if g not in foreign]
            said.unknown_wanted = [t for t in said.unknown_wanted if not keys(t) & foreign]

    # ------------------------------------------------ запрос обработчику
    def head(self) -> intent.Request:
        """Сведения клиента о себе из всего вопроса (запоминаются один раз)."""
        kinds = [o.op for o in self.plan.operations]
        profile = next((o for o in self.plan.operations if o.op == "profile"), None)
        name = ("profile_save" if profile else "ingredient_info" if set(kinds) == {"explain_ingredient"}
                else "off_face" if set(kinds) == {"off_topic"} else OPERATIONS[kinds[0]][0])
        return dataclasses.replace(self.base, intent=name, said=self._said())

    def request(self, op: Operation, results: list[int]) -> intent.Request:
        ids, unresolved, ask, missing = self._targets(op, results)
        substances, unknown = self._substances(op)
        search = op.op in ("search_products", "find_alternatives")
        said = self._said(op.category if search or op.op == "change_routine" else "none")
        if search:
            self._drop_foreign(said)
        if unknown and op.op in ("analyze_composition", "explain_ingredient", "check_compatibility"):
            if op.op == "check_compatibility":
                said.unknown_wanted = _uniq([*unknown, *said.unknown_wanted])
            else:
                substances += [intent.Substance("term:" + norm(t), t, (t,)) for t in unknown]
        handler = OPERATIONS[op.op][0]
        r = dataclasses.replace(
            self.base, intent=handler, said=said, substances=substances, products=ids, unresolved=unresolved,
            ask_which=ask, missing=missing, explicit=bool(op.products),
            sections=list(op.sections), paging=None if op.paging == "none" else op.paging, time=None,
            steps=[], refine=None, mode=None)
        follows = self.plan.continues or op.paging != "none"
        if op.op == "search_products":
            r.refine = follows and (self.state.last_intent in ("recommend", "routine") or bool(self.state.shown))
            r.mode = "refine" if r.refine else None
        elif op.op == "find_alternatives":
            analog = self.state.analog
            if follows and analog and not unresolved and (not op.products or ids == [analog.source]):
                r.mode, r.products, r.ask_which = "refine", [], []
        elif op.op == "change_routine":
            r.mode = "replace"
            r.steps = [] if op.category == "none" else [op.category]
            r.time = None if op.time == "any" else op.time
        elif op.op == "profile":
            if op.action == "show":
                r.intent = "profile_show"
            else:
                r.mode = "remove" if op.action == "remove" else "add"
                if r.mode == "remove":
                    said.groups = _uniq([*said.groups, *guard.groups_in(r.text)])
                    said.avoid = _uniq([*said.avoid, *said.wanted])
        return r

    def freeze(self, start: int, results: list[int]) -> dict:
        """Оставшиеся операции для продолжения после уточнения: ссылки заменены на id."""
        plan = self.plan.model_copy(deep=True)
        for op in plan.operations[start:]:
            fixed = []
            for name in op.products:
                key = name.strip().upper().replace("Р", "P")
                if ref := re.match(r"P\d{1,2}(?!\w)", key):
                    key = ref[0]
                if key in self.refs:
                    fixed.append(f"#{self.refs[key]}")
                elif re.fullmatch(r"R\d{1,2}", key) and results[int(key[1:]) - 1:int(key[1:])]:
                    fixed.append(f"#{results[int(key[1:]) - 1]}")
                else:
                    fixed.append(name)
            op.products = fixed
        return {"plan": plan.model_dump(mode="json", exclude_defaults=True), "start": start}
