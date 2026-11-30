"""Один ход разговора: понять запрос -> проверить параметры -> вызвать обработчик -> показать ответ.

Что нужно сделать, решает план модели (app/planner.py): одна или несколько операций по порядку.
Однозначные команды и случаи без модели разбирают правила app/intent.py. Операции выполняет только код:
товары, составы и выводы берутся из базы; модель может добавить проверенный ответ словами
(app/answer.py). Клиенту уходят только блоки ответа, карточки, профиль и состояние диалога;
всё служебное пишется в журнал сервера.
"""
import hashlib
import json
import logging
import os
import re
import time
from typing import Iterator

import psycopg2

from app import analysis, answer, compatibility, dialog, guard, intent, llm, planner, reply, skin
from app.catalog import TYPE_WORDS, Catalog, details
from app.dialog import Analog, Built, Constraints, Pending, RoutineItem, State, Step
from app.groups import COMPONENTS, classify, label as group_label
from app.search import NOT_FACE, product_key, resolve_ingredients
from app.text import canon, clean_text
from app.tools import Toolbox

log = logging.getLogger("skincare")

MAX_TOOL_CALLS = 40  # предел обращений к инструментам за один вопрос
PARTLY_FAILED = "Эту часть вопроса обработать не получилось."
SECTION_TITLES = {key: title for key, title, _ in analysis.SECTIONS}
SECTION_EMPTY = {
    "actives": "Выраженных активных компонентов по названиям в составе не видно.",
    "uv": "УФ-фильтров в составе не найдено.",
    "hydrating": "Выраженных увлажняющих компонентов по названиям не видно.",
    "repair": "Липидов барьера и смягчающих компонентов по названиям не видно.",
    "soothing": "Выраженных успокаивающих компонентов по названиям не видно.",
    "irritants": "Отдушек, эфирных масел, денатурированного спирта, сульфатов и охлаждающих веществ "
                 "по названиям не найдено.",
    "formula": "Силиконов, восков, глины и веществ с риском комедогенности по названиям не найдено."}
DB_ERROR = "Не получается обратиться к базе средств. Проверьте, что она запущена, и повторите вопрос."
FAILED = "Не получилось обработать этот вопрос. Попробуйте сформулировать его иначе."
NO_MODEL = ("Сейчас не могу ответить на вопрос в свободной форме. Составы, поиск, "
            "сравнение, сочетаемость и подбор средств работают.")
WHICH = {"cleanser": "каком очищающем средстве", "serum": "какой сыворотке", "toner": "каком тонике",
         "moisturizer": "каком креме", "sunscreen": "каком санскрине", "mask": "какой маске"}
TIME = r"(?<![а-яё])(?:утр[а-яё]*|вечер[а-яё]*|на ночь|перед сном)"
UNSURE = ("Не уверен, что правильно понял вопрос. Могу показать или разобрать состав средства, проверить "
          "сочетаемость, сравнить два средства или подобрать уход. Что нужно?")
NEED_SKIN = "Какой у вас тип кожи и что беспокоит? Без этого оценка будет случайной."
SKIN_CHOICES = [("Жирная", "жирная кожа"), ("Сухая", "сухая кожа"), ("Комбинированная", "комбинированная кожа"),
                ("Нормальная", "нормальная кожа"), ("Чувствительная", "чувствительная кожа")]
CATEGORY_CHOICES = [("Очищение", "очищающее средство"), ("Тоник", "тоник"), ("Сыворотка", "сыворотку"),
                    ("Крем", "крем"), ("SPF", "солнцезащитный крем")]
UNCLEAR = " (уточните название)"
META = ("greeting", "thanks", "general", "reset")
# «состав крема La Mer» -> «La Mer»: тип средства не часть названия
TYPE_PREFIX = re.compile(r"^(?:(?:крем|сыворотк|тоник|тонер|пенк|умывалк|санскрин|маск|средств|гел|лосьон)"
                         r"[а-яё]*\s+)+(?=[A-Za-z0-9])", re.IGNORECASE)
SAME = re.compile(r"так(?:ой|ая|ую|ие|ое) же|тот же|ту же|(?<![а-яё])теперь")
ANY_PRICE = re.compile(r"цена не важна|без (?:уч[её]та )?(?:цены|бюджета)|любая цена")
SHOWN_BY_DEFAULT, SHOWN_PER_KIND, SHOWN_MAX = 5, 3, 60
ROUTINE_POOL = 6  # сколько кандидатов смотрим на каждый шаг ухода
# какой шаг ухода имеет в виду клиент
STEP_NAMES = (("cleanser", r"очищ|умыва|пенк|гель"), ("serum", r"сыворот|serum"), ("toner", r"тоник|тонер"),
              ("moisturizer", r"крем(?!н)|увлажня"), ("sunscreen", r"spf|спф|санскрин|солнцезащит|защит[ауы] от"),
              ("active", r"(?<![а-яё])актив"))
SWAP_CHOICES = {"cleanser": "очищение", "serum": "сыворотку", "toner": "тоник", "moisturizer": "крем",
                "sunscreen": "SPF"}
TYPE_SUFFIX = re.compile(r"\s+(?:крем|сыворотк|тоник|тонер|пенк|умывалк|санскрин|маск|средств|гел|лосьон)[а-яё]*$",
                         re.IGNORECASE)
NOT_FACE_NAME = NOT_FACE.replace(r"\m", r"\b").replace(r"\M", r"\b")  # шаблон SQL -> Python


class DatabaseError(RuntimeError):
    pass


def _uniq(items) -> list:
    return list(dict.fromkeys(items))


def _and(items: list[str]) -> str:
    return " и ".join([", ".join(items[:-1]), items[-1]] if len(items) > 1 else items)


class Turn:
    def __init__(self, conn, state: State, profile_id: str | None):
        self.conn, self.state, self.profile_id = conn, state, profile_id
        self.catalog = Catalog.load(conn)
        self.router = intent.Router(conn, self.catalog, state)
        self.toolbox = Toolbox(conn, profile_id)
        self.profile = self.toolbox.profile()
        conn.commit()
        self.out: list[dict] = []
        self.question = ""
        self.picks: dict[str, int] = {}
        self.model_down = False             # не ответила: в этом ходу больше не обращаемся
        self.calls = 0                      # обращения к инструментам
        self.facts: list[str] = []          # данные для ответа словами сверх показанных блоков
        self.claims = answer.Claims()       # что установлено кодом наверняка

    # ------------------------------------------------------------ общее
    def say(self, *events: dict) -> None:
        self.out += events

    def tool(self, name: str, args: dict):
        self.calls += 1
        result = self.toolbox.run(name, args)
        if result.is_error:
            log.error("Инструмент %s: %s (параметры %s)", name, result.data.get("error"), args)
            raise DatabaseError(result.data.get("error"))
        return result

    def product(self, product_id: int) -> dict:
        found = details(self.conn, product_id)
        if found is None:
            raise DatabaseError(f"нет товара {product_id}")
        return found

    def name(self, product_id: int) -> str:
        return self.catalog.items[product_id].full

    def skin_now(self) -> list[str]:
        return self.state.skin_types or self.profile.skin_types

    def rules(self, concerns: list[str] | None = None) -> skin.Rules | None:
        return skin.rules(self.skin_now(), concerns if concerns is not None else self.state.search.concerns)

    def need(self, kind: str, request, message: str, options: list[tuple[str, str]] | None = None) -> None:
        """Не хватает данных: спрашиваем только их и запоминаем исходный вопрос."""
        self.state.pending = Pending(kind="need", question=self.question[:2000], intent=kind, picks=self.picks)
        self.say(reply.text(message))
        if options:
            self.say(reply.choices("", options))

    def ask_choice(self, request, ids: list[int], message: str, mention: str = "", versions: bool = False) -> None:
        labels = self.version_labels(ids) if versions else [self.name(i) for i in ids]
        self.state.pending = Pending(kind="choice", question=self.question[:2000], intent=request.intent,
                                     mention=mention.lower()[:300], options=ids, picks=self.picks)
        self.state.show(ids)
        self.say(reply.text(message), reply.choices("", [(x, str(n)) for n, x in enumerate(labels, 1)]))

    def version_labels(self, ids: list[int]) -> list[str]:
        """Чем версии отличаются друг от друга: своими компонентами или их порядком."""
        products = [self.product(i) for i in ids]
        orders = [self.catalog.items[i].composition for i in ids]
        shown = [dict(zip(order, p["inci"])) for order, p in zip(orders, products)]
        out = []
        for n, p in enumerate(products):
            others = [order for m, order in enumerate(orders) if m != n]
            only = [name for key, name in shown[n].items() if not any(key in order for order in others)]
            if only:
                hint = "только здесь: " + ", ".join(only[:3])
            else:
                other = max(others, key=len, default=())
                at = next((k for k, (x, y) in enumerate(zip(orders[n], other)) if x != y), None)
                hint = f"{len(orders[n])} ингредиентов"
                if at is not None:
                    hint += f", {at + 1}-м идёт {shown[n][orders[n][at]]}"
            out.append(f"{p['full']} — {hint}")
        return out

    def unresolved(self, request) -> bool:
        """Названное средство не определено однозначно: спрашиваем или честно говорим, что его нет."""
        if request.ask_which:
            self.ask_choice(request, request.ask_which, "Уточните, о каком средстве речь:")
            return True
        if not request.unresolved:
            return False
        match = request.unresolved[0]
        query = clean_text(match.query).strip(" ?!.,")
        query = TYPE_SUFFIX.sub("", TYPE_PREFIX.sub("", query)) or query
        if match.status == "versions":
            self.ask_choice(request, match.ids, f"У средства «{self.catalog.items[match.ids[0]].full}» в базе "
                            "несколько версий с разными составами. Выберите нужную:", match.query, versions=True)
        elif match.status == "many":
            self.ask_choice(request, match.ids, f"По запросу «{query}» подходит несколько средств. Какое из них?",
                            match.query)
        else:
            unknown = ("поэтому сравнить с ним составы и подобрать аналог я не могу"
                       if request.intent == "find_alternatives" else "поэтому его состав мне неизвестен")
            if match.ids:
                self.ask_choice(request, match.ids, f"Средства «{query}» в базе нет, {unknown}. "
                                "Если вы имели в виду одно из этих, выберите:", match.query)
            else:
                self.say(reply.text(f"Средства «{query}» в базе нет, {unknown}. "
                                    "Проверьте название или пришлите другое средство."))
        return True

    # ------------------------------------------------------------ вход
    def run(self, question: str) -> None:
        mode = os.environ.get("ROUTER_MODE", "").strip().lower()
        mode = mode if mode in ("model", "rules") else "hybrid"
        self.question = asked = question
        pending, self.state.pending = self.state.pending, None
        if pending and pending.plan:
            if self.resume(pending, question):
                return
        elif pending and pending.intent == "clarify":
            if len(question.split()) <= 12 and not planner.direct(question, self.router):
                asked = f"{pending.question}. {question}"[:2000]
        elif pending and (request := self.pending_answer(pending, question)):
            return self.dispatch(request)
        if mode != "rules" and not planner.direct(asked, self.router, mode == "model") and self.plan_turn(asked):
            return
        self.question = asked
        self.dispatch(self.router.route(asked))

    def dispatch(self, request) -> None:
        """Один запрос, разобранный правилами."""
        log.info("намерение=%s режим=%s товары=%s вещества=%s", request.intent, request.mode,
                 request.products, [s.key for s in request.substances])
        self.remember(request)
        self.handle(request)
        if request.intent not in META:
            self.state.last_intent = request.intent
            self.remember_question()

    def handle(self, request) -> None:
        if request.missing and not (request.products or request.unresolved) \
                and request.intent not in ("recommend", "routine", "analyze_routine", "ingredient_info", "compare"):
            if request.intent == "general":
                request.intent = "suitability"
            self.need(request.intent, request, f"О {WHICH[request.missing]} речь? Напишите название.")
        else:
            getattr(self, "do_" + request.intent)(request)

    def remember_question(self) -> None:
        """Последние вопросы клиента: по ним модель понимает продолжение разговора."""
        asked = " ".join(self.question.split())[:200]
        if asked:
            self.state.recent = [*(q for q in self.state.recent if q != asked), asked][-3:]

    # ------------------------------------------------------------ план модели
    def plan_turn(self, question: str) -> bool:
        """False: плана нет, вопрос разберут правила."""
        context, refs = planner.context(self.state, self.catalog, self.skin_now())
        try:
            plan = planner.understand(question, context)
        except llm.LLMError as exc:
            log.warning("Вопрос разбираю без модели: %s", exc)
            self.model_down = True
            return False
        if plan is None:
            return False
        log.info("план: %s", plan.model_dump(exclude_defaults=True))
        self.question = question
        if not plan.operations:
            self.state.pending = Pending(kind="need", question=question[:2000], intent="clarify")
            self.say(reply.text(planner.clarification(plan.clarify, question, self.catalog)))
            return True
        if all(o.op in ("general_question", "off_topic") for o in plan.operations) \
                and self.router.parse(question).products:
            log.warning("План не учитывает названное средство: разбираю правилами")
            return False
        self.execute(plan, refs)
        return True

    def execute(self, plan: planner.QueryPlan, refs: dict[str, int], start: int = 0) -> None:
        """Операции по порядку; каждая следующая видит результаты предыдущих."""
        resolver = planner.Resolver(self.router, self.state, plan, self.question, self.picks, refs)
        self.remember(resolver.head())
        first = len(self.out)
        results: list[int] = []      # о чём была предыдущая операция
        listed: list[int] = []       # все показанные карточки
        shown = 0
        lost: set[str] = set()       # названия, о которых уже сказано, что они не определены
        done: list[str] = []
        for n in range(start, len(plan.operations)):
            op = plan.operations[n]
            if self.calls >= MAX_TOOL_CALLS:
                log.warning("Достигнут предел обращений к инструментам: %s", self.calls)
                self.say(reply.note("Остальное не выполнил: запрос слишком большой. Спросите об этом отдельно."))
                break
            request = resolver.request(op, results)
            names = {m.query.lower() for m in request.unresolved}
            depends = not op.products or any(p.upper().startswith("R") for p in op.products)
            if lost and op.op in planner.PRODUCT_OPS and not request.products and (names <= lost and (names or depends)):
                continue
            at = len(self.out)
            log.info("операция %s товары=%s вещества=%s", op.op, request.products,
                     [s.key for s in request.substances])
            self.perform(op.op, request)
            if self.state.pending:  # не хватает данных: остальное выполним после ответа
                self.state.pending.plan = resolver.freeze(n, results)
                break
            lost |= names
            done.append(op.op)
            if request.intent not in META:
                self.state.last_intent = request.intent
            if n < len(plan.operations) - 1:  # подсказки-кнопки только после последнего шага
                self.out[at:] = [e for e in self.out[at:]
                                 if not (e["type"] == "block" and e["block"]["kind"] == "choices")]
            cards = [p["id"] for e in self.out[at:] if e["type"] == "products" for p in e["items"]]
            results = cards or ([] if names else request.products or results)
            if cards:
                shown += 1
                listed += cards
        if shown > 1:  # «первый» и «второй» считаются по всему, что клиент увидел
            self.state.show(_uniq(listed))
            self.state.recommended_ids = _uniq(listed)[:SHOWN_MAX]
        if not self.state.pending:
            self.explain(plan, done, first)
        if any(o not in ("general_question", "off_topic") for o in done) or self.state.pending:
            self.remember_question()

    def resume(self, pending: Pending, question: str) -> bool:
        """Клиент ответил на уточнение: продолжаем прежний план без нового разбора."""
        stored = planner.restore(pending.plan)
        if not stored or stored[1] >= len(stored[0].operations):
            return False
        plan, start = stored
        if pending.kind == "choice":
            chosen = self.chosen(pending, question)
            if not chosen:
                return False
            if not pending.mention:
                plan.operations[start].products = [f"#{chosen}"]
        else:
            if len(question.split()) > 12 or not self.supplies(question, pending):
                return False
            self.question = f"{pending.question}. {question}"[:2000]
            self.picks = dict(pending.picks)
        self.execute(plan, {}, start)
        return True

    def perform(self, op: str, request) -> None:
        try:
            if op == "analyze_composition":
                self.do_inspect(request)
            elif op == "change_routine" and not self.state.built:
                self.say(reply.text("Менять пока нечего: ухода в этом разговоре ещё нет."),
                         reply.choices("", [("Составить уход", "составь уход")]))
            else:
                if request.intent == "profile_save" and request.mode == "add":
                    said = request.said
                    self.state.lasting_groups = _uniq([*self.state.lasting_groups, *said.groups])[:30]
                    self.state.lasting_ingredients = _uniq([*self.state.lasting_ingredients, *said.avoid,
                                                            *said.unrecognized])[:20]
                self.handle(request)
        except (psycopg2.Error, DatabaseError):
            raise
        except Exception:  # остальные операции и ответ клиенту не должны пропасть
            log.exception("Ошибка в операции %s", op)
            self.conn.rollback()
            self.say(reply.text(PARTLY_FAILED))

    def explain(self, plan: planner.QueryPlan, done: list[str], first: int) -> None:
        """Ответ словами прямо на вопрос: поверх блоков, только по проверенным данным."""
        asked = [o for o in plan.operations if o.op in done and o.op in planner.INFORMATIVE]
        if self.model_down or not answer.enabled() or not asked \
                or all(o.op == "analyze_composition" and o.sections == ["full_list"] for o in asked):
            return
        events = self.out[first:]
        if not any(e["type"] == "block" and e["block"]["kind"] in ("list", "verdict", "table", "composition")
                   for e in events):
            return
        data = answer.facts(events, self.facts)
        try:
            text = answer.compose(self.question, plan.goal, data)
        except llm.LLMError as exc:
            log.warning("Ответ словами не получен: %s", exc)
            return
        checked, why = answer.verify(text, self.question, data, self.catalog, self.router.lexicon, self.claims)
        if checked:
            self.out.insert(first, reply.text(checked))
        else:
            log.warning("Ответ модели отклонён (%s): %.300s", why, text)

    # ------------------------------------------------------------ ответы на уточнения
    def chosen(self, pending: Pending, question: str) -> int | None:
        """Какой из предложенных вариантов выбран; запоминает выбор в диалоге."""
        options = [i for i in pending.options if i in self.catalog.items]
        chosen = intent.choice(question, options, {i: self.name(i) for i in options})
        if not chosen:
            return None
        self.picks = {**pending.picks, pending.mention: chosen} if pending.mention else dict(pending.picks)
        self.question = pending.question
        if len({product_key(self.catalog.items[i].brand, self.catalog.items[i].name) for i in options}) == 1:
            self.state.show([chosen])  # выбрали версию: остальные дальше не обсуждаем
        if not pending.mention:  # выбирали, о каком «этом средстве» речь
            self.state.product_id, self.state.listed_ids = chosen, [chosen]
        else:
            self.state.product_id = chosen
        return chosen

    def supplies(self, question: str, pending: Pending) -> bool:
        """Это ответ на «чего не хватает», а не новый вопрос."""
        answered = self.router.rules(self.router.parse(question))
        said, operand = answered.said, bool(answered.products or answered.unresolved)
        supplied = {"routine": said.skin or said.concerns, "recommend": said.categories,
                    "compatibility": operand or answered.substances, "composition": operand,
                    "suitability": operand or said.skin or said.concerns, "usage": operand,
                    "contains": operand, "compare": operand, "find_alternatives": operand,
                    "analyze_routine": operand or answered.substances
                    or said.categories}.get(pending.intent)
        new_question = "?" in question and (guard.EXPLAIN.search(answered.text) or answered.intent not in (
            pending.intent, "find_product", "general", "skin_advice", "ingredient_info"))
        return bool(supplied and not new_question and not guard.REQUEST.search(answered.text))

    def pending_answer(self, pending: Pending, question: str):
        """Ответ на уточнение, заданное без плана: готовый запрос или None."""
        if pending.kind == "choice" and self.chosen(pending, question):
            chosen = self.state.product_id
            request = self.router.route(self.question, self.picks)
            if request.intent != pending.intent:
                request.intent = pending.intent
                request.mode = "inci" if pending.intent == "composition" else request.mode
            if not pending.mention:
                request.products, request.ask_which = [chosen], []
            if request.intent == "find_product":
                request.products = [chosen]
            return request
        if pending.kind == "need" and len(question.split()) <= 12 and self.supplies(question, pending):
            self.question = f"{pending.question}. {question}"
            self.picks = dict(pending.picks)
            request = self.router.route(self.question, self.picks)
            request.intent = pending.intent
            if pending.intent in ("suitability", "usage", "composition", "contains", "find_alternatives") \
                    and not request.products and not request.unresolved and self.state.product_id:
                request.products = [self.state.product_id]
            return request
        return None

    def remember(self, request) -> None:
        """То, что клиент сказал о себе, действует до конца диалога."""
        state, said, text = self.state, request.said, request.question.lower()
        if intent.NOT_PREGNANT.search(text):
            state.pregnant = False
        elif intent.PREGNANT.search(text):
            state.pregnant = True
        if said.skin and request.intent not in ("ingredient_info", "off_face"):
            state.set_skin(said.skin)
        if guard.SAVE_NOW.search(text) and not intent.LIFT.search(text) and (said.groups or said.avoid or said.unrecognized):
            state.lasting_groups = _uniq([*state.lasting_groups, *said.groups])[:30]
            state.lasting_ingredients = _uniq([*state.lasting_ingredients, *said.avoid, *said.unrecognized])[:20]
            if self.profile_id and "?" not in text and request.intent != "profile_save":
                self.save_profile(request)

    def save_profile(self, request) -> None:
        said = request.said
        args = {k: v for k, v in {"skin_types": said.skin or None,
                                  "add_avoid_ingredients": [*said.avoid, *said.unrecognized],
                                  "add_avoid_groups": said.groups}.items() if v}
        if not args or not self.profile_id:
            return
        result = self.tool("update_user_profile", args)
        self.profile = self.toolbox.profile()
        self.say({"type": "profile", "profile": result.profile}, reply.note("Сохранил это в вашем профиле."))
        if result.data.get("not_in_database"):
            self.say(reply.text("Названий " + ", ".join(result.data["not_in_database"]) + " нет в базе, поэтому "
                                "исключать их автоматически я не смогу: проверяйте составы."))

    # ------------------------------------------------------------ простое
    def do_greeting(self, request):
        self.say(reply.text("Здравствуйте! Подберу уход, разберу состав, сравню средства или проверю, "
                            "сочетаются ли они. С чего начнём?"))

    def do_thanks(self, request):
        self.say(reply.text("Пожалуйста. Если нужно что-то ещё, спрашивайте."))

    def do_reset(self, request):
        form = self.state.form_skin
        fresh = State(form_skin=form, skin_types=[s for s in (form or "").split("+") if s])
        self.state.__dict__.update(fresh.__dict__)
        self.say(reply.text("Начинаем заново. Что подобрать или разобрать?"))

    def do_off_face(self, request):
        self.say(reply.text("Я консультирую только по уходу за кожей лица: очищение, тоники, сыворотки, "
                            "кремы, SPF и маски. Подобрать что-то из этого?"))

    def do_safety(self, request):
        self.say(reply.text("Прекратите пользоваться средством, после которого появилась реакция, и смойте его. "
                            "При отёке, сильной сыпи или ожоге обратитесь к врачу. Если отекает лицо или трудно "
                            "дышать, звоните 112."),
                 reply.note("Когда кожа успокоится, помогу разобрать состав и найти, что могло не подойти."))

    # ------------------------------------------------------------ профиль
    def do_profile_show(self, request):
        profile = self.profile.filters()
        items = []
        if profile["skin_types"]:
            items.append("тип кожи: " + ", ".join(skin.SKIN[s].label for s in profile["skin_types"]))
        banned = [*(reply.WITHOUT.get(g, g) for g in profile["avoid_groups"])]
        if banned:
            items.append("без " + ", ".join(banned))
        if profile["avoid_ingredients"]:
            items.append("исключать: " + ", ".join(profile["avoid_ingredients"]))
        if profile["max_price"]:
            items.append(f"цена до {profile['max_price']:g}")
        state, session = self.state, []
        if self.skin_now() and not profile["skin_types"]:
            session.append("тип кожи: " + ", ".join(skin.SKIN[s].label for s in self.skin_now()))
        lasting = [reply.WITHOUT.get(g, g) for g in state.lasting_groups if g not in profile["avoid_groups"]]
        if lasting:
            session.append("без " + ", ".join(lasting))
        extra = [t for t in state.lasting_ingredients if t not in profile["avoid_ingredients"]]
        if extra:
            session.append("исключать: " + ", ".join(extra))
        if state.pregnant:
            session.append("беременность или кормление")
        if items:
            self.say(reply.bullets("В вашем профиле", items))
        if session:
            self.say(reply.bullets("Учитываю в этом разговоре", session))
        if not items and not session:
            self.say(reply.text("Пока ничего не сохранено. Напишите, например: «запомни, у меня аллергия на "
                                "отдушки»."))

    def do_profile_save(self, request):
        said = request.said
        if request.mode == "remove":
            self.state.lasting_groups = [g for g in self.state.lasting_groups if g not in said.groups]
            self.state.search.avoid_groups = [g for g in self.state.search.avoid_groups if g not in said.groups]
            self.state.lasting_ingredients = [t for t in self.state.lasting_ingredients if t not in said.avoid]
            self.state.search.avoid_ingredients = [t for t in self.state.search.avoid_ingredients
                                                   if t not in said.avoid]
            if self.profile_id:
                result = self.tool("update_user_profile", {k: v for k, v in {
                    "remove_avoid_groups": said.groups, "remove_avoid_ingredients": said.avoid}.items() if v})
                self.profile = self.toolbox.profile()
                self.say({"type": "profile", "profile": result.profile})
            self.say(reply.text("Хорошо, это ограничение снял."))
            return
        if self.profile_id and (said.skin or said.groups or said.avoid or said.unrecognized):
            self.save_profile(request)
        else:
            self.say(reply.text("Учту это до конца разговора."))

    # ------------------------------------------------------------ товары
    def do_find_product(self, request):
        if self.unresolved(request):
            return
        if not request.products:
            return self.need("composition", request, "Напишите название средства.")
        product = self.product(request.products[0])
        self.state.product_id = product["id"]
        self.state.show([product["id"]])
        rules = self.rules()
        fit = analysis.assess_for(product, rules)
        self.say(reply.text("Нашёл это средство в базе."), {"type": "products", "items": [reply.card(
            product, None if not fit else {"plus": fit.plus, "minus": fit.minus})]})
        self.say(reply.choices("", [("Показать состав", "покажи состав"), ("Разобрать формулу", "разбери состав"),
                                    ("Подойдёт ли мне?", "подойдёт ли он мне?")]))

    # ------------------------------------------------------------ состав
    def do_composition(self, request):
        if self.unresolved(request):
            return
        if not request.products:
            listed = [i for i in self.state.listed_ids if i in self.catalog.items]
            if len(listed) > 1 and len({product_key(self.catalog.items[i].brand, self.catalog.items[i].name)
                                        for i in listed}) == 1:
                return self.ask_choice(request, listed, "Выберите версию средства:", versions=True)
            options = [(self.name(i), f"покажи состав {self.name(i)}") for i in listed[:5]]
            return self.need("composition", request, "Состав какого средства показать? Напишите название.", options)
        ids = request.products[:2]
        for product_id in ids:
            self.composition(self.product(product_id), request.mode or "inci")
        self.state.product_id = ids[0] if len(ids) == 1 else None
        if len(ids) == 1 and ids[0] not in self.state.listed_ids:
            self.state.show(ids)

    def composition(self, product: dict, mode: str) -> None:
        sub = reply.CATEGORY.get(product["category"], "")
        if self.catalog.items[product["id"]].discontinued:
            sub += (", " if sub else "") + "снято с производства"
        self.say(reply.title(product["full"], sub))
        if not product["composition"]:
            self.say(reply.text("Состав этого средства в базе не указан, поэтому разобрать его я не могу."))
            return
        if mode != "actives":
            self.say(reply.block("composition", name=product["full"], ingredients=product["inci"],
                                 open=mode in ("inci", "overview")))
        found = analysis.sections(product)

        def described(keys, limit):
            items = [c for k in keys for c in found[k] if not c.trace]
            return [f"{c.name} — {analysis.PURPOSE.get(c.code, '')}" for c in
                    list({c.name: c for c in items}.values())[:limit]]

        if mode == "actives":
            strong = described(("actives", "uv"), 12)
            self.say(reply.bullets("Активные компоненты", strong) if strong else
                     reply.text("Выраженных активных компонентов по составу не видно: это базовый уход."))
            support = [c.name for k in ("hydrating", "repair", "soothing") for c in found[k] if not c.trace]
            if support:
                self.say(reply.text("Поддерживающие компоненты (увлажнение, барьер, успокоение): "
                                    + ", ".join(_uniq(support)[:8]) + "."))
            traces = [c.name for c in found["actives"] if c.trace]
            if traces:
                self.say(reply.note("В конце состава, вероятно в небольшом количестве: " + ", ".join(traces) + "."))
            self.say(reply.choices("", [("Показать полный состав", "покажи полный состав")]))
            return
        key = described(("actives", "uv", "hydrating", "repair", "soothing"), 9)
        if key:
            self.say(reply.bullets("Ключевые компоненты", key))
        if mode == "analysis":
            self.say(reply.bullets("Разбор формулы", analysis.summary(product, found)))
            rules = self.rules()
            if rules:
                self.fit_blocks(product, rules)
        else:
            self.say(reply.choices("", [("Разобрать формулу", "разбери состав"),
                                        ("С чем не сочетать?", "с чем его сочетать, а с чем нет?")]))

    def do_inspect(self, request):
        """Вопрос о составе с любым фокусом: показываем именно то, о чём спросили."""
        if self.unresolved(request):
            return
        if not request.products:
            return self.need("composition", request, "О составе какого средства речь? Напишите название.")
        ids = request.products[:3]
        for product_id in ids:
            product = self.product(product_id)
            found = analysis.sections(product)
            self.claims.irritants |= bool(found["irritants"])
            if request.substances or set(request.sections) - {"full_list", "overview"}:
                self.focus(product, found, request.sections, request.substances)
            else:  # весь список или общий разбор
                self.composition(product, "inci" if request.sections == ["full_list"] else "analysis")
            if product["composition"]:
                known = [(name, sorted(analysis.codes(inci))) for (_, inci, _), name
                         in zip(product["composition"], product["inci"])]
                self.facts.append(f"{product['full']}, действие компонентов состава: " + "; ".join(
                    f"{name} — {analysis.PURPOSE[code]}" for name, codes in known
                    for code in [next((c for c in codes if c in analysis.PURPOSE), None)] if code))
        self.state.product_id = ids[0] if len(ids) == 1 else None
        if len(ids) == 1 and ids[0] not in self.state.listed_ids:
            self.state.show(ids)
        if request.substances:
            self.state.substances = [s.key for s in request.substances][:6]

    def focus(self, product: dict, found: dict, sections: list[str], substances: list) -> None:
        self.say(reply.title(product["full"], reply.CATEGORY.get(product["category"], "")))
        if not product["composition"]:
            self.say(reply.text("Состав этого средства в базе не указан, поэтому разобрать его я не могу."))
            return
        if "full_list" in sections:
            self.say(reply.block("composition", name=product["full"], ingredients=product["inci"], open=True))
        if substances:
            self.say(*(reply.text(line) for line in self.presence(product, found, substances)))
        for key in _uniq(sections):
            if key == "overview":
                self.say(reply.bullets("Разбор формулы", analysis.summary(product, found)))
            elif key in SECTION_TITLES:
                items = list({c.name: c for c in found[key]}.values())[:10]
                lines = [c.name + (f" — {analysis.PURPOSE[c.code]}" if c.code in analysis.PURPOSE else "")
                         + (" (в конце состава, вероятно немного)" if c.trace else "") for c in items]
                self.say(reply.bullets(SECTION_TITLES[key], lines) if lines else reply.text(SECTION_EMPTY[key]))
        self.say(reply.choices("", [("Показать полный состав", "покажи полный состав")]
                               if "full_list" not in sections else [("Разобрать формулу", "разбери состав")]))

    def do_contains(self, request):
        if self.unresolved(request):
            return
        if not request.products or not request.substances:
            return self.need("contains", request, "Какое средство и какой компонент проверить?")
        product = self.product(request.products[0])
        self.state.product_id = product["id"]
        self.state.substances = [s.key for s in request.substances][:6]
        if not product["composition"]:
            self.say(reply.text(f"Состав «{product['full']}» в базе не указан, проверить не могу."))
            return
        lines = self.presence(product, analysis.sections(product), request.substances)
        self.say(reply.title(product["full"]), *(reply.text(line) for line in lines))

    def presence(self, product: dict, found: dict, substances: list) -> list[str]:
        """Есть ли в составе названные вещества: по строке на каждое."""
        trace = {c.name for items in found.values() for c in items if c.trace}
        lines = []
        for substance in substances[:4]:
            names, near = self.in_composition(product, substance)
            label = reply.sentence(substance.label)
            (self.claims.present if names else self.claims.absent).append(substance)
            if names:
                low = " (в конце состава, вероятно немного)" if set(names) <= trace else ""
                lines.append(f"{label}: да, есть — {', '.join(names[:8])}{low}.")
            elif near:
                lines.append(f"{label}: именно этого нет, но есть родственные: {', '.join(near[:5])}.")
            elif substance.key.startswith("term:"):
                lines.append(f"«{substance.label}»: такого названия в списке не вижу, но и самого вещества не "
                             "узнаю. Названия в составе даны по-английски — проверьте по полному списку.")
            else:
                lines.append(f"{label}: в списке ингредиентов не найдено.")
        return lines

    def in_composition(self, product: dict, substance) -> tuple[list[str], list[str]]:
        """(найденное, родственное) по названиям из состава."""
        items = [(inci, shown) for (_, inci, _), shown in zip(product["composition"], product["inci"])]
        exact: list[str] = []
        if substance.inci:
            with self.conn.cursor() as cur:
                found, _ = resolve_ingredients(cur, list(substance.inci))
                ids = [i for group in found for i in group]
                cur.execute("SELECT inci_name FROM ingredients WHERE id = ANY(%s)", (ids,))
                wanted = {canon(r[0]) for r in cur.fetchall()} | {canon(n) for n in substance.inci}
            self.conn.commit()
            exact = [shown for inci, shown in items if canon(inci) in wanted]
        family = []
        if substance.group:
            family = [shown for inci, shown in items
                      if substance.group in classify(inci) or substance.group in skin.traits(inci)]
        if substance.key == substance.group or not substance.inci:  # спрашивали о группе целиком
            return _uniq([*family, *exact]), []
        return _uniq(exact), [x for x in _uniq(family) if x not in exact]

    # ------------------------------------------------------------ сочетаемость
    def side(self, substance) -> compatibility.Side:
        if substance.key in ("acid", "retinoid", "aha", "bha", "pha"):
            return compatibility.from_group(substance.key, substance.label)
        names = list(substance.inci)
        if substance.key.startswith("name:"):
            with self.conn.cursor() as cur:
                found, _ = resolve_ingredients(cur, names)
                cur.execute("SELECT inci_name FROM ingredients WHERE id = ANY(%s)",
                            ([i for group in found for i in group],))
                names = [r[0] for r in cur.fetchall()]
            self.conn.commit()
        side = compatibility.from_ingredient(substance.label, names)
        if substance.key == "tretinoin":
            side.classes = {"tretinoin": [substance.label]}
        elif substance.key in ("adapalene", "retinal"):
            side.classes = {"retinoid": [substance.label]}
        return side

    def do_compatibility(self, request):
        if self.unresolved(request):
            return
        ids = _uniq(request.products)
        subs = request.substances
        said = request.said
        if not subs and said.unknown_wanted and ids:
            self.say(reply.text(f"Не знаю ингредиента «{said.unknown_wanted[0]}», поэтому оценить это сочетание "
                                "не могу."))
            return
        pairs: list[tuple[compatibility.Side, compatibility.Side]] = []
        if len(ids) >= 2:
            sides = [compatibility.from_product(self.product(i)) for i in ids[:3]]
            pairs = [(a, b) for n, a in enumerate(sides) for b in sides[n + 1:]]
        elif ids and subs:
            base = compatibility.from_product(self.product(ids[0]))
            pairs = [(base, self.side(s)) for s in subs[:3]]
        elif len(subs) >= 2:
            sides = [self.side(s) for s in subs[:3]]
            pairs = [(a, b) for n, a in enumerate(sides) for b in sides[n + 1:]]
        elif ids:
            others = [i.product_id for i in self.state.routine if i.product_id and i.product_id != ids[0]]
            if others:
                base = compatibility.from_product(self.product(ids[0]))
                pairs = [(base, compatibility.from_product(self.product(i))) for i in _uniq(others)[:3]]
            else:
                self.state.product_id = ids[0]
                return self.need("compatibility", request, f"С чем сочетать «{self.name(ids[0])}»? Напишите "
                                 "ингредиент или второе средство.",
                                 [("Ретинол", "с ретинолом"), ("Кислоты", "с кислотами"),
                                  ("Витамин C", "с витамином C"), ("Ниацинамид", "с ниацинамидом")])
        elif subs:
            listed = [i for i in self.state.listed_ids if i in self.catalog.items][:3]
            if not listed:
                self.state.substances = [subs[0].key]
                return self.need("compatibility", request, f"С чем вы хотите сочетать: {subs[0].label}? Напишите "
                                 "второй ингредиент или название средства.")
            other = self.side(subs[0])
            pairs = [(compatibility.from_product(self.product(i)), other) for i in listed]
        else:
            return self.need("compatibility", request, "Что с чем проверить? Назовите два средства или ингредиента.")
        results = [compatibility.check(a, b) for a, b in pairs]
        results.sort(key=lambda r: ("evidence", "irritation", "ok", "none").index(r["level"]))
        self.claims.compat += [r["level"] for r in results]
        for n, found in enumerate(results):
            self.say(reply.block("verdict", level=found["level"], title=f"{found['a']} + {found['b']}",
                                 text=found["verdict"]))
            if found["points"]:
                self.say(reply.bullets("Почему", found["points"]))
            if n == 0 or found["level"] != results[0]["level"]:
                if found["how"]:
                    self.say(reply.bullets("Как использовать", found["how"]))
                for line in found["notes"]:
                    self.say(reply.note(line))
        retinoid = any(s.group == "retinoid" for s in subs)
        if self.state.pregnant and retinoid:
            self.say(reply.text("При беременности и кормлении ретиноиды обычно не рекомендуют: сначала "
                                "обсудите это с врачом."))
        self.state.substances = [s.key for s in subs][:6]
        if len(ids) == 1:
            self.state.product_id = ids[0]
        elif len(ids) >= 2:
            self.state.compare_ids = ids[:3]
            self.state.show(ids[:3])

    # ------------------------------------------------------------ сравнение
    def do_compare(self, request):
        if self.unresolved(request):
            return
        ids = _uniq(request.products)
        if len(ids) < 2:
            listed = [i for i in self.state.listed_ids if i in self.catalog.items]
            if not ids and len(listed) >= 2:
                ids = listed[:3]
            else:
                if ids:
                    self.state.product_id = ids[0]
                    self.picks = {}
                return self.need("compare", request, "Назовите два средства, которые сравнить."
                                 if not ids else f"С чем сравнить «{self.name(ids[0])}»?")
        ids = ids[:3]
        products = [self.product(i) for i in ids]
        found = analysis.compare(products, self.rules(request.said.concerns or None), reply.CATEGORY)
        self.say(reply.block("table", columns=found["columns"], rows=found["rows"]),
                 reply.bullets("Основные различия", found["differences"]),
                 reply.bullets("Что выбрать", found["recommendation"]))
        if any(not p["composition"] for p in products):
            self.say(reply.note("У одного из средств состав в базе не указан, поэтому сравнение неполное."))
        self.state.compare_ids, self.state.product_id = ids, None
        self.state.show(ids)

    # ------------------------------------------------------------ подходит ли
    def do_suitability(self, request):
        if self.unresolved(request):
            return
        ids = request.products or [i for i in self.state.listed_ids if i in self.catalog.items][:3]
        if not ids:
            return self.need("suitability", request, "О каком средстве речь? Напишите название.")
        rules = self.rules(request.said.concerns or None)
        if not rules:
            self.state.product_id = ids[0] if len(ids) == 1 else None
            return self.need("suitability", request, NEED_SKIN, SKIN_CHOICES)
        for product_id in ids[:3]:
            self.fit_blocks(self.product(product_id), rules)
        if len(ids) == 1:
            self.state.product_id = ids[0]

    def fit_blocks(self, product: dict, rules: skin.Rules) -> None:
        who = reply.labels(rules)
        if not product["composition"]:
            self.say(reply.text(f"Состав «{product['full']}» в базе не указан, оценить не могу."))
            return
        fit = analysis.assess_for(product, rules)
        avoid = {**rules.avoid, **rules.extra.get(product["category"] or "", {})}
        bad = [f"{skin.LABELS[c]}" + (f" ({', '.join(_uniq(v)[:3])})" if v else "")
               + (f": {avoid[c]}" if c in avoid else "") for c, v in fit.rejected.items() if c in skin.LABELS]
        level, verdict = (("evidence", "Скорее не подойдёт.") if bad else
                          ("irritation", "Подойдёт с оговорками.") if fit.minus else
                          ("ok", "По составу подходит.") if fit.plus else
                          ("none", "Явных плюсов и противопоказаний по составу не видно."))
        self.claims.verdicts.append(level)
        self.say(reply.block("verdict", level=level, title=f"{product['full']}: {who}", text=verdict))
        if bad:
            self.say(reply.bullets("Что мешает", [reply.sentence(x) for x in bad]))
        if fit.plus:
            self.say(reply.bullets("Плюсы", [reply.sentence(x) for x in fit.plus[:4]]))
        if fit.minus:
            self.say(reply.bullets("Что учесть", [reply.sentence(x) for x in fit.minus[:4]]))
        if self.state.pregnant and any(c.code == "retinoid" for c in analysis.sections(product)["actives"]):
            self.say(reply.text("В составе есть ретиноид: при беременности и кормлении его обычно не используют."))

    # ------------------------------------------------------------ применение
    def do_usage(self, request):
        if self.unresolved(request):
            return
        if request.products:
            product = self.product(request.products[0])
            found = analysis.sections(product)
            codes = {c.code for c in analysis.actives(found)}
            lines = [x for x in [reply.usage(product["category"], codes)] if x]
            if not product["category"] or product["category"] == "other":
                lines.append("Тип средства в базе не определён: следуйте инструкции на упаковке.")
            if codes & {"retinoid", "aha"} and product["category"] != "cleanser":
                lines.append("Новое средство вводите по одному и следите за реакцией кожи.")
            if found["irritants"]:
                lines.append("Перед первым применением проверьте на небольшом участке: в составе есть "
                             + ", ".join(c.name for c in found["irritants"][:3]) + ".")
            self.say(reply.bullets(f"Как использовать {product['full']}",
                                   lines or ["Следуйте инструкции на упаковке."]))
            self.state.product_id = product["id"]
            return
        topic = " ".join([request.text, *(s.label for s in request.substances)])
        answer = reply.faq(topic)
        if answer:
            self.say(*answer)
            self.state.substances = [s.key for s in request.substances][:6]
        elif request.substances:
            self.do_ingredient_info(request)
        else:
            self.do_general(request)

    # ------------------------------------------------------------ ингредиенты
    def do_ingredient_info(self, request):
        if not request.substances:
            named = re.search(r"(?:что такое|что за|для чего|зачем|про|о) (?:нуж[а-яё]+ )?([a-zа-яё0-9 -]{3,40}?)"
                              r"(?= в (?:косметике|составе)|[?!.,]|$)", request.text)
            if named and not re.search(r"кож|уход|средств", named.group(1)):
                self.say(reply.text(f"«{named.group(1).strip()}» нет среди ингредиентов нашей базы, поэтому "
                                    "рассказать о нём по проверенным данным не могу."))
                return
            return self.do_general(request)
        for substance in request.substances[:3]:
            group = substance.group if substance.group == substance.key else None
            if substance.key in ("acid", "retinoid", "peptide", "ceramide", "antioxidant", "aha", "bha", "pha") or group:
                data = self.tool("get_group_info", {"group": substance.group or substance.key}).data
                self.say(reply.title(reply.sentence(data["group"])))
                if data.get("about"):
                    self.say(reply.text(data["about"]))
                names = [i["inci"] for i in data["in_catalog"][:10]]
                self.say(reply.text("В средствах из нашей базы встречаются: " + ", ".join(names) + ".") if names
                         else reply.text("В средствах из нашей базы таких ингредиентов нет."))
                continue
            name = substance.inci[0] if substance.inci else substance.label
            data = self.tool("get_ingredient_info", {"name": name}).data
            codes = analysis.codes(data.get("inci", name))
            purpose = [analysis.PURPOSE[c] for _, _, wanted in analysis.SECTIONS for c in wanted if c in codes]
            known = _uniq([*purpose, *data.get("does", [])])[:3]
            self.say(reply.title(reply.sentence(substance.label), data.get("inci", "")))
            self.say(reply.text(reply.sentence("; ".join(known)) + "." if known else
                                "Подробных сведений о его действии в нашем справочнике нет."))
            examples = self.examples(data.get("inci", name))
            if examples:
                self.say(reply.text("Есть, например, в: " + "; ".join(examples) + "."))
            elif not data.get("found"):
                self.say(reply.note("В средствах из нашей базы этого ингредиента нет."))
            if data.get("conflicts_with_profile"):
                self.say(reply.text("Обратите внимание: в вашем профиле он исключён."))
        if request.mode != "difference" and len(request.substances) == 1:
            advice = reply.faq(request.substances[0].label)
            if advice:
                self.say(*advice)
        self.state.substances = [s.key for s in request.substances][:6]

    def examples(self, inci: str) -> list[str]:
        """Несколько средств для лица с этим ингредиентом."""
        wanted = canon(inci)
        hits = (i for i in self.catalog.items.values()
                if i.category not in (None, "other") and not i.discontinued and i.area == "face"
                and not re.search(NOT_FACE_NAME, i.name.lower())
                and any(canon(name) == wanted for name in i.composition))
        return [item.full for item, _ in zip(hits, range(3))]

    def do_skin_advice(self, request):
        concerns = request.said.concerns or self.state.search.concerns
        skin_types = self.skin_now()
        if not skin_types and not concerns:
            return self.do_general(request)
        base = {k: v for k, v in {"skin_types": skin_types, "concerns": concerns}.items() if v}
        asked = request.substances[:3]
        if asked:
            for substance in asked:
                args = ({"group": substance.group} if substance.group == substance.key
                        else {"ingredient": substance.inci[0] if substance.inci else substance.label})
                data = self.tool("get_skin_advice", {**base, **args}).data
                if "unknown_ingredient" in data:
                    self.say(reply.text(f"«{substance.label}» нет среди ингредиентов базы, поэтому оценить не могу."))
                    continue
                for item in ([data["ingredient"]] if "ingredient" in data else data.get("group", [])):
                    level, verdict = {"good": ("ok", "Подходит."), "caution": ("irritation", "Можно с оговорками."),
                                      "avoid": ("evidence", "Не рекомендую."),
                                      "neutral": ("none", "Особых показаний и запретов нет.")}[item["status"]]
                    self.say(reply.block("verdict", level=level, text=verdict,
                                         title=f"{reply.sentence(item['name'])}: {', '.join(data['for'])}"))
                    if item["why"]:
                        self.say(reply.bullets("Почему", [reply.sentence(x) for x in item["why"]]))
            self.state.substances = [s.key for s in asked]
            return
        data = self.tool("get_skin_advice", base).data
        self.say(reply.text(reply.sentence(", ".join(data["for"])) + ": на что смотреть в составах."))
        for heading, key, limit in (("Что помогает", "good", 6), ("Дополнительно полезно", "also", 4),
                                    ("Лучше избегать", "avoid", 6), ("С осторожностью", "caution", 5)):
            if data.get(key):
                self.say(reply.bullets(heading, [reply.sentence(x) for x in data[key][:limit]]))
        if data.get("advice"):
            self.say(reply.text(" ".join(data["advice"])))
        self.say(reply.choices("", [("Составить уход", "составь уход"), ("Подобрать крем", "подбери крем")]))

    # ------------------------------------------------------------ подбор
    def constraints(self, request) -> Constraints:
        """Новый самостоятельный запрос начинается заново, уточнение меняет только названное."""
        said, state = request.said, self.state
        previous = state.search
        marked = bool(guard.REFINE.search(request.text) or guard.NEW_SKIN.search(request.text)
                      or guard.ADD.search(request.text) or SAME.search(request.text))
        # «крем без силиконов» — законченный запрос: прежние требования к нему не относятся
        complete = bool(said.categories) and bool(said.groups or said.avoid or said.unrecognized or said.required
                                                  or said.wanted or said.strict or said.concerns)
        refine = (request.mode == "refine" and (marked or not complete)) or (
            state.last_intent in ("recommend", "routine") and bool(guard.REFINE.search(request.text)))
        new = previous.model_copy(deep=True) if refine else Constraints()
        if request.refine is not None:  # так понял вопрос план; прямое «а теперь без…» он не отменяет
            refine = request.refine or (state.last_intent in ("recommend", "routine")
                                        and bool(guard.REFINE.search(request.text)))
        add = refine and bool(guard.ADD.search(request.text))
        if said.category or len(said.categories) > 1:
            new.category = said.category
            new.categories = said.categories[:6] if len(said.categories) > 1 else []
        if said.concerns:
            new.concerns = _uniq([*new.concerns, *said.concerns]) if add else said.concerns
        allowed = set(said.allow)
        if refine:  # «можно с маслами», «а с силиконами можно»
            allowed |= {g for g in said.required if g in new.avoid_groups}
            if re.search(r"можно (?:и )?с|не против", request.text):
                allowed |= {g for g in guard.groups_in(request.text) if g in new.avoid_groups}
        new.avoid_groups = [g for g in _uniq([*new.avoid_groups, *said.groups]) if g not in allowed]
        new.allow_groups = [g for g in _uniq([*new.allow_groups, *said.allow]) if g not in said.groups]
        new.avoid_ingredients = _uniq([*new.avoid_ingredients, *said.avoid, *said.unrecognized])
        new.strict = _uniq([*new.strict, *said.strict])
        wanted = _uniq([*said.wanted, *said.unknown_wanted])
        required = [g for g in said.required if g in COMPONENTS and g not in allowed]
        if wanted or required:
            if add:
                new.want = _uniq([*new.want, *wanted])
                new.want_groups = _uniq([*new.want_groups, *required])
            else:
                new.want, new.want_groups, new.any_of = wanted, required, said.any_of
        new.want_groups = [g for g in new.want_groups if g not in said.groups]
        new.want = [t for t in new.want if t not in said.avoid]
        if said.price:
            new.max_price = said.price
        if ANY_PRICE.search(request.text):
            new.max_price = None
        return new

    def plan(self, c: Constraints, category: str | None, limit: int, using: list[str]) -> dict:
        state = self.state
        avoid_groups = _uniq([*c.avoid_groups, *state.lasting_groups, *(["retinoid"] if state.pregnant else [])])
        strict = list(c.strict)
        avoid_ingredients = _uniq([*c.avoid_ingredients, *state.lasting_ingredients])
        if state.pregnant:
            strict = _uniq([*strict, "retinoid"])
        data = {"category": category, "skin_types": self.skin_now(), "concerns": c.concerns,
                "allow_groups": c.allow_groups, "must_have": c.want, "must_have_groups": c.want_groups,
                "any_of": c.any_of, "avoid_ingredients": avoid_ingredients, "avoid_groups": avoid_groups,
                "max_price": c.max_price, "limit": limit, "strict": strict, "using": using}
        return {k: v for k, v in data.items() if v not in (None, [], False)}

    def do_recommend(self, request):
        if request.unresolved or request.ask_which:
            if self.unresolved(request):
                return
        c = self.constraints(request)
        said = request.said
        constrained = (self.skin_now() or c.concerns or c.want or c.want_groups or c.avoid_groups
                       or c.avoid_ingredients or c.strict or c.max_price)
        if not c.category and len(said.categories) < 2 and not constrained:
            self.state.search = c
            return self.need("recommend", request, "Какое средство подобрать?", CATEGORY_CHOICES)
        if intent.CHEAPER.search(request.text) and not said.price and not self.has_prices():
            self.say(reply.text("Цены в базе не указаны, поэтому сравнить стоимость и выбрать подешевле я не могу."))
            if request.mode == "refine" and self.state.recommended_ids:
                return
        using = _uniq(code for s in intent.substances_in(" ".join(
            m.group() for m in guard.USAGE.finditer(request.text))) for code in ([s.group] if s.group else []))
        categories = c.categories or [c.category]
        text = request.text
        if self.state.last_intent == "routine" and not said.categories \
                and (request.paging or guard.wants_more(text)):
            self.say(reply.text("Для какого шага показать другие варианты?"), reply.choices("", [
                ("Очищение", "ещё варианты очищающих средств"), ("Сыворотка", "ещё варианты сыворотки"),
                ("Крем", "ещё варианты крема"), ("SPF", "ещё варианты spf")]))
            request.intent = "routine"  # разговор по-прежнему об уходе
            return
        other_brands, everything, more = self.paging(request)
        rest = bool(guard.REST.search(text))
        last = list(self.state.recommended_ids) if self.state.last_intent in ("recommend", "routine") else []
        shown: list[int] = []
        offers: list[tuple[str, str]] = []
        left = total = 0
        for category in categories[:3]:
            per = SHOWN_PER_KIND if len(categories) > 1 else SHOWN_BY_DEFAULT
            args = self.plan(c, category, SHOWN_MAX if everything or rest else per, using)
            key = self.condition_key(args)
            seen = _uniq([*self.state.shown.get(key, []), *(last if more else [])])
            if more and seen:
                args["exclude_ids"] = seen
            if other_brands and seen:
                args["exclude_brands"] = _uniq(self.catalog.items[i].brand for i in seen
                                               if i in self.catalog.items and self.catalog.items[i].brand)
            result = self.tool("search_products", args)
            cards = result.products
            if not cards:
                matched = result.data.get("matched_total", 0)
                if "exclude_ids" in args and matched:
                    what = "средств других брендов" if other_brands else "других вариантов"
                    self.say(reply.text(f"Больше {what} по этим условиям нет: {reply.PLURAL[category]}, которые "
                                        "проходят по всем требованиям, я уже показал. Условия не ослабляю."))
                    if other_brands:
                        offers.append(("Ещё варианты", "ещё варианты"))
                    offers.append(("Показать все подходящие", "покажи все подходящие средства"))
                else:
                    self.explain_empty(c, category, {k: v for k, v in args.items()
                                                     if k not in ("exclude_ids", "exclude_brands")}, result.data)
                continue
            ids = [p["id"] for p in cards]
            shown += ids
            self.state.remember_shown(key, ids)
            remaining = result.data.get("found_total", len(cards)) - len(cards)
            left += remaining
            total += result.data.get("matched_total", len(cards))
            self.say(reply.text(self.intro(c, category, args, more)))
            self.say({"type": "products", "items": [self.card_for(p, c, args) for p in cards]})
            self.footnotes(c, request, result.data)
        self.state.search = c
        self.state.substances = [s.key for s in request.substances if s.active][:6]
        if shown:
            self.state.recommended_ids = shown[:SHOWN_MAX]
            self.state.show(shown[:SHOWN_MAX])
            self.state.product_id = shown[0] if len(shown) == 1 else None
            if left:
                self.say(reply.note(f"Показал {len(shown)}; ещё подходящих по этим условиям: {left}."))
                offers = [("Ещё варианты", "ещё варианты"), ("Другие бренды", "другие бренды"),
                          (f"Показать все ({total})", "покажи все подходящие средства")]
            elif everything or more:
                self.say(reply.note("Это все подходящие средства из базы."))
            if not self.skin_now() and not c.concerns:
                self.say(reply.note("Напишите тип кожи, и я подберу точнее."))
        elif not more:
            self.state.product_id = None
        if offers:
            self.say(reply.choices("", offers))

    def paging(self, request) -> tuple[bool, bool, bool]:
        """(другие бренды, показать всё, следующие варианты): из плана или из слов вопроса."""
        text, asked = request.text, request.paging
        other_brands = asked == "other_brands" or bool(guard.OTHER_BRANDS.search(text))
        rest = bool(guard.REST.search(text))
        everything = (asked == "all" or bool(guard.SHOW_ALL.search(text))) and not rest
        more = not everything and (rest or other_brands or asked == "more" or bool(guard.MORE.search(text)))
        return other_brands, everything, more

    def condition_key(self, args: dict) -> str:
        """Один набор условий — одна история показанного."""
        same = {k: sorted(v) if isinstance(v, list) else v for k, v in args.items()
                if k not in ("limit", "exclude_ids", "exclude_brands")}
        return hashlib.sha1(json.dumps(same, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]

    # ------------------------------------------------------------ аналоги
    def do_find_alternatives(self, request):
        previous = self.state.analog
        again = request.mode == "refine" and previous is not None
        if again:
            source = previous.source
        else:
            if (request.unresolved or request.ask_which) and self.unresolved(request):
                return
            ids = [i for i in request.products if i in self.catalog.items]
            if not ids:
                return self.need("find_alternatives", request, "Для какого средства найти аналог? Напишите название.")
            source = ids[0]
        item = self.catalog.items.get(source)
        if item is None:
            return self.say(reply.text("Этого средства в базе больше нет. Напишите другое название."))
        if item.area != "face" or item.category in (None, "other"):
            why = ("это не средство для лица" if item.area != "face" else "его тип в базе не определён")
            return self.say(reply.text(f"Аналоги для «{item.full}» подобрать не могу: {why}."))
        text = request.text
        c = self.analog_constraints(request, previous.constraints if again else None)
        other_brands, everything, more = self.paging(request)
        rest = bool(guard.REST.search(text))
        more = again and more
        args = self.plan(c, item.category, SHOWN_MAX if everything or rest else SHOWN_BY_DEFAULT, [])
        key = f"a{source}:" + self.condition_key(args)
        seen = _uniq([*self.state.shown.get(key, []), *(self.state.recommended_ids if more else [])])
        if more and seen:
            args["exclude_ids"] = seen
        if other_brands:
            args["exclude_brands"] = _uniq(self.catalog.items[i].brand for i in [source, *seen]
                                           if i in self.catalog.items and self.catalog.items[i].brand)
        result = self.tool("find_alternatives", {**args, "source_id": source})
        self.state.analog = Analog(source=source, constraints=c)
        cards = result.products
        if not cards:
            if "exclude_ids" in args:
                self.say(reply.text(f"Больше аналогов «{item.full}» по этим условиям нет. Условия не ослабляю."),
                         reply.choices("", [("Показать все аналоги", "покажи все подходящие средства")]))
            else:
                limits = " по вашим условиям" if (self.skin_now() or args.get("avoid_groups")
                                                  or args.get("avoid_ingredients") or args.get("must_have")
                                                  or args.get("must_have_groups") or other_brands) else ""
                self.say(reply.text(f"Близких по составу аналогов «{item.full}»{limits} в базе нет. Далёкие по "
                                    "составу средства за аналоги не выдаю."))
                self.state.product_id = source
            return
        ids = [p["id"] for p in cards]
        self.state.remember_shown(key, ids)
        intro = f"{'Ещё аналоги' if more else 'Аналоги'} для «{item.full}» ({reply.PLURAL[item.category]}), "
        who = reply.skin_words(self.skin_now(), c.concerns)
        self.say(reply.text(intro + "от самого близкого по составу" + (f"; подбирал {who}" if who else "") + ":"),
                 {"type": "products", "items": [self.analog_card(p) for p in cards]},
                 reply.note("Сходство составов не означает такой же эффект или текстуру: концентраций в списке "
                            "ингредиентов нет."))
        self.footnotes(c, request, result.data)
        total = result.data["found_total"]
        if total > len(cards):
            self.say(reply.note(f"Показал {len(cards)}; ещё аналогов: {total - len(cards)}."),
                     reply.choices("", [("Ещё варианты", "ещё варианты"), ("Другие бренды", "другие бренды"),
                                        ("Показать все", "покажи все подходящие средства")]))
        self.state.recommended_ids = ids[:SHOWN_MAX]
        self.state.show(ids[:SHOWN_MAX])
        self.state.product_id = None
        self.state.substances = []

    def analog_constraints(self, request, previous: Constraints | None) -> Constraints:
        """Пожелания к аналогам; в уточнении добавляются к уже названным."""
        said = request.said
        c = previous.model_copy(deep=True) if previous else Constraints()
        allowed = set(said.allow)
        c.avoid_groups = [g for g in _uniq([*c.avoid_groups, *said.groups]) if g not in allowed]
        c.allow_groups = _uniq([*c.allow_groups, *said.allow])
        c.avoid_ingredients = _uniq([*c.avoid_ingredients, *said.avoid, *said.unrecognized])
        c.strict = _uniq([*c.strict, *said.strict])
        c.want = _uniq([*c.want, *said.wanted, *said.unknown_wanted])
        c.want_groups = _uniq([*c.want_groups, *(g for g in said.required if g in COMPONENTS and g not in allowed)])
        c.any_of = c.any_of or said.any_of
        c.concerns = said.concerns or c.concerns
        if said.price:
            c.max_price = said.price
        if ANY_PRICE.search(request.text):
            c.max_price = None
        return c

    def analog_card(self, found: dict) -> dict:
        match = found["similarity"]
        why = [f"Сходство состава {match['level']}: общих ингредиентов {match['common']} из {match['total']}"]
        if match["shared"]:
            why.append("Общие ключевые компоненты: " + ", ".join(match["shared"]))
        if match["functions"]:
            why.append("Те же функции: " + ", ".join(match["functions"]))
        differ = []
        if match["missing"]:
            differ.append("Нет компонентов оригинала: " + ", ".join(match["missing"]))
        if match["extra"]:
            differ.append("Дополнительно здесь: " + ", ".join(match["extra"]))
        differ += [reply.sentence(x) for x in match["notes"][:2]]
        differ += [reply.sentence(x) for x in (found.get("fit") or {}).get("minus", [])[:1]]
        card = reply.card(self.product(found["id"]), found.get("fit"), found.get("matched"))
        return {**card, "why": why, "consider": differ[:4]}

    def has_prices(self) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("SELECT EXISTS (SELECT 1 FROM products WHERE price IS NOT NULL)")
            found = cur.fetchone()[0]
        self.conn.commit()
        return found

    def intro(self, c: Constraints, category: str | None, args: dict, more: bool) -> str:
        words = [("Ещё " if more else "Подобрал ") + reply.PLURAL[category]]
        who = reply.skin_words(self.skin_now(), c.concerns)
        if who:
            words.append(who)
        without = [reply.WITHOUT.get(g, g) for g in args.get("avoid_groups", [])]
        if without:
            words.append("без " + _and(without))
        extra = [reply.STRICT[s] for s in c.strict]
        if extra:
            words.append(", ".join(extra))
        text = " ".join(words)
        wanted = [*c.want, *(group_label(g) for g in c.want_groups)]
        if wanted:
            text += "; в составе " + (" или " if c.any_of else " и ").join(wanted)
        if args.get("avoid_ingredients"):
            text += "; исключил " + ", ".join(args["avoid_ingredients"])
        return text + ":"

    def card_for(self, found: dict, c: Constraints, args: dict) -> dict:
        product = self.product(found["id"])
        why = []
        if not found.get("fit", {}).get("plus") and not found.get("matched"):
            excluded = [reply.WITHOUT.get(g, g) for g in args.get("avoid_groups", [])]
            why.append("По составу без " + _and(excluded) if excluded
                       else "Проходит по вашим условиям, противопоказаний в составе не найдено")
        return reply.card(product, found.get("fit"), found.get("matched"), why)

    def footnotes(self, c: Constraints, request, data: dict) -> None:
        if data.get("not_excluded"):
            self.say(reply.text("Названий " + ", ".join(data["not_excluded"]) + " в базе нет, поэтому исключить "
                                "их я не смог: проверьте составы этих средств."))
        if c.max_price is not None:
            self.say(reply.note("Средства без указанной цены в подбор с бюджетом не вошли."))
        elif intent.CHEAPER.search(request.text):
            self.say(reply.text("Цены в базе не указаны, поэтому выбрать подешевле я не могу."))
        if self.state.pregnant:
            self.say(reply.note("Ретиноиды исключил из-за беременности или кормления; остальной уход "
                                "согласуйте с врачом."))
        profile = self.profile
        if profile.avoid_groups or profile.avoid_ingredients:
            self.say(reply.note("Ограничения из вашего профиля учтены."))

    def explain_empty(self, c: Constraints, category: str | None, args: dict, data: dict) -> None:
        """Честно: чего нет и какое одно условие мешает. Само ничего не ослабляет."""
        kind = reply.PLURAL[category]
        unknown = [t for t in data.get("unknown_terms", []) if t not in data.get("not_excluded", [])]
        if unknown:
            self.say(reply.text(f"Компонента «{', '.join(unknown)}» нет в составах из нашей базы, поэтому подобрать "
                                "по нему нечего."))
            return
        if data.get("conflicts"):
            self.say(reply.text("Условия противоречат друг другу: " + "; ".join(data["conflicts"])
                                + ". Что для вас важнее?"))
            return
        if c.max_price is not None and not self.has_prices():
            self.say(reply.text("В базе пока нет цен, поэтому отобрать по бюджету не получится."),
                     reply.choices("", [("Подобрать без учёта цены", "цена не важна")]))
            return
        trials: list[tuple[str, dict]] = []
        for group in c.avoid_groups:
            trials.append((f"запрет на {reply.WITHOUT.get(group, group)}", {
                "avoid_groups": [g for g in args.get("avoid_groups", []) if g != group]}))
        for term in c.avoid_ingredients:
            trials.append((f"исключение «{term}»", {
                "avoid_ingredients": [t for t in args.get("avoid_ingredients", []) if t != term]}))
        for term in c.want:
            trials.append((f"обязательный компонент «{term}»", {"must_have": [t for t in c.want if t != term]}))
        for group in c.want_groups:
            trials.append((f"требование «{group_label(group)}» в составе", {
                "must_have_groups": [g for g in c.want_groups if g != group]}))
        if c.strict:
            trials.append(("требование «" + ", ".join(reply.STRICT[s] for s in c.strict) + "»", {"strict": []}))
        if c.max_price is not None:
            trials.append(("ограничение по цене", {"max_price": None}))
        if self.skin_now() or c.concerns:
            trials.append(("отбор по типу кожи и проблеме", {"skin_types": [], "concerns": []}))
        if category:
            trials.append(("тип средства", {"category": None}))
        helpful = []
        for name, change in trials:
            attempt = {k: v for k, v in {**args, **change, "limit": 1}.items() if v not in (None, [], False)}
            if self.tool("search_products", attempt).products:
                helpful.append(name)
        self.say(reply.text(f"Под все ваши условия сразу {kind} в базе не нашлись, а неподходящее я не подставляю."))
        if helpful:
            self.say(reply.bullets("Варианты появятся, если ослабить одно из условий", helpful[:4]),
                     reply.note("Напишите, какое условие снять."))
        else:
            self.say(reply.text("Даже при снятии одного условия подходящих нет: попробуйте упростить запрос."))

    # ------------------------------------------------------------ уход целиком
    def do_routine(self, request):
        if request.mode == "replace" and self.state.built:
            return self.replace_step(request)
        said = request.said
        concerns = said.concerns or (self.state.search.concerns
                                     if self.state.last_intent in ("routine", "recommend", "skin_advice") else [])
        if not self.skin_now() and not concerns:
            return self.need("routine", request, NEED_SKIN, SKIN_CHOICES)
        c = Constraints(concerns=concerns, avoid_groups=said.groups,
                        avoid_ingredients=[*said.avoid, *said.unrecognized], strict=said.strict,
                        allow_groups=said.allow, max_price=said.price)
        data = self.tool("build_routine", self.routine_args(c))
        found = data.data
        steps = []
        for slot in found["slots"]:
            for item in slot["steps"]:
                plus = ["защита от ультрафиолета"] if item["step"] == "SPF" else item.get("plus") or []
                optional = "можно пропустить" if item["step"] in ("Сыворотка", "Активный уход") else ""
                steps.append(Step(when=slot["when"], title=item["step"], category=item.get("category") or item["slot"],
                                  id=item["id"], why=(reply.sentence(plus[0]) if plus
                                                      else "" if item["id"] else optional)[:600],
                                  alternatives=item.get("alternatives", [])))
        built = Built(constraints=c, steps=steps)
        who = reply.skin_words(self.skin_now(), concerns)
        self.say(reply.text(f"Уход {who}:" if who else "Уход:"), self.routine_block(built))
        advice = []
        if found["active_id"]:
            codes = {x.code for x in analysis.actives(analysis.sections(self.product(found["active_id"])))}
            if "retinoid" in codes:
                advice.append("Вечерний актив с ретиноидом: начните с 2–3 вечеров в неделю, в остальные — только крем.")
            elif codes & {"aha", "bha", "pha"}:
                advice.append("Вечерний актив с кислотами: 2–3 раза в неделю, затем чаще, если кожа переносит.")
            else:
                advice.append("Вечерний актив можно использовать ежедневно, если кожа спокойна.")
        advice += found["advice"][:2]
        advice.append("Новые средства вводите по одному, с интервалом 1–2 недели.")
        self.say(reply.bullets("Частота и порядок", _uniq(advice)))
        if self.state.pregnant:
            self.say(reply.note("Ретиноиды исключил из-за беременности или кормления; уход согласуйте с врачом."))
        if any(s.id for s in steps):
            self.say(reply.note("Не нравится какое-то средство? Нажмите «Заменить» у шага или напишите, "
                                "например, «замени крем вечером»."))
        self.finish_routine(built)

    def routine_args(self, c: Constraints) -> dict:
        args = self.plan(c, None, ROUTINE_POOL, [])
        return {k: v for k, v in args.items() if k in (
            "skin_types", "concerns", "allow_groups", "avoid_ingredients", "avoid_groups", "max_price", "strict")}

    def routine_block(self, built: Built, changed: set[int] = frozenset()) -> dict:
        def step(s: Step) -> dict:
            known = s.id in self.catalog.items
            out = {"step": s.title, "id": s.id if known else None,
                   "name": self.name(s.id) if known else "подходящего в базе нет", "why": s.why}
            if known:
                morning = "утром" if s.when == "am" else "вечером"
                out["swap"] = f"замени {SWAP_CHOICES.get(s.category, 'средство')} {morning}"
                out["alternatives"] = s.alternatives
            if s.id in changed:
                out["changed"] = True
            return out

        slots = [{"title": title, "steps": [step(s) for s in built.steps if s.when == when]}
                 for when, title in (("am", "Утро"), ("pm", "Вечер"))]
        return reply.block("routine", slots=[s for s in slots if s["steps"]])

    def finish_routine(self, built: Built) -> None:
        used = _uniq(s.id for s in built.steps if s.id)
        self.state.built = built
        self.state.search = built.constraints.model_copy(deep=True)
        self.state.recommended_ids = used
        self.state.show(used)
        self.state.product_id = None

    def replace_step(self, request):
        """Меняет только названный шаг: остальные средства ухода остаются."""
        built = self.state.built.model_copy(deep=True)
        text, said = request.text, request.said
        kinds = [kind for kind, rx in STEP_NAMES if re.search(rx, text)]
        kinds = _uniq([*kinds, *request.steps])
        morning = bool(re.search(r"(?<![а-яё])(?:утр|дн[её]м|дневн)", text)) or request.time == "morning"
        evening = bool(re.search(r"(?<![а-яё])(?:вечер|на ночь|ночн)", text)) or request.time == "evening"
        targets = [s for s in built.steps if s.id and (
            s.id in request.products or s.category in kinds or "active" in kinds and s.title == "Активный уход")]
        if morning != evening:
            timed = [s for s in targets or ([] if kinds else built.steps) if s.when == ("am" if morning else "pm")]
            targets = timed if targets else []
        filled = [s for s in built.steps if s.id]
        options = [(f"{s.title} ({'утро' if s.when == 'am' else 'вечер'})",
                    f"замени {SWAP_CHOICES.get(s.category, 'средство')} {'утром' if s.when == 'am' else 'вечером'}")
                   for s in (targets or filled)]
        if not targets and kinds:
            self.say(reply.text("Такого шага с подобранным средством в этом уходе нет. Что заменить?"),
                     reply.choices("", _uniq(options)))
            return
        # один и тот же товар в двух шагах (очищение) меняется сразу; разные товары — спрашиваем, какой
        if not targets or len({s.id for s in targets}) > 1:
            self.say(reply.text("Какое средство заменить?"), reply.choices("", _uniq(options)))
            return
        old = targets[0].id
        c = built.constraints.model_copy(deep=True)
        c.avoid_groups = _uniq([*c.avoid_groups, *said.groups])
        c.avoid_ingredients = _uniq([*c.avoid_ingredients, *said.avoid, *said.unrecognized])
        c.strict = _uniq([*c.strict, *said.strict])
        if said.price:
            c.max_price = said.price
        step = targets[0]
        # утренние средства и крем — без отшелушивания и ретиноидов, как при составлении
        gentle = step.category != "cleanser" and step.category != "sunscreen" and (
            step.when == "am" or step.category == "moisturizer")
        args = {**self.routine_args(c), "category": step.category, "limit": 3,
                "exclude_ids": _uniq([*built.replaced, *(s.id for s in built.steps if s.id)])[-SHOWN_MAX * 3:]}
        if gentle:
            args["strict"] = _uniq([*args.get("strict", []), "retinoid", "exfoliant"])
        if self.state.pregnant:
            args["strict"] = _uniq([*args.get("strict", []), "retinoid"])
        if guard.OTHER_BRANDS.search(text):
            args["exclude_brands"] = [self.catalog.items[old].brand] if old in self.catalog.items else []
        result = self.tool("replace_step", args)
        title = f"«{self.name(old)}»" if old in self.catalog.items else "это средство"
        if not result.products:
            self.say(reply.text(f"Другого подходящего средства для замены {title} в базе нет, поэтому уход оставил "
                                "без изменений. Условия не ослабляю."))
            return
        found = result.products[0]
        plus = ["защита от ультрафиолета"] if step.category == "sunscreen" else found.get("fit", {}).get("plus") or []
        others = [self.name(p["id"]) for p in result.products[1:]]
        for s in targets:
            s.id, s.why = found["id"], reply.sentence(plus[0])[:600] if plus else ""
            s.alternatives = others
        built.replaced = _uniq([*built.replaced, old])[-200:]
        built.constraints = c
        where = " и ".join("утром" if s.when == "am" else "вечером" for s in targets)
        self.say(reply.text(f"Заменил {title} на «{self.name(found['id'])}» ({where}). Остальные шаги не менял."),
                 self.routine_block(built, changed={found["id"]}),
                 {"type": "products", "items": [self.card_for(found, c, args)]})
        self.finish_routine(built)

    def do_analyze_routine(self, request):
        items = self.routine_items(request.question)
        if len(items) < 1:
            return self.need("analyze_routine", request, "Перечислите, чем вы пользуетесь утром и вечером: "
                             "названия средств или активы.")
        self.state.routine = items[:12]
        slots = []
        for when, heading in (("am", "Утро"), ("pm", "Вечер"), (None, "Время не указано")):
            steps = [{"step": reply.sentence(reply.CATEGORY.get(i.category, "актив" if i.substance else "средство")),
                      "name": i.name or "название не указано", "why": "", "id": i.product_id}
                     for i in items if i.when == when]
            if steps:
                slots.append({"title": heading, "steps": steps})
        self.say(reply.text("Ваш нынешний уход:"), reply.block("routine", slots=slots))
        sides = []
        for item in items:
            if item.product_id:
                sides.append((item, compatibility.from_product(self.product(item.product_id))))
            elif item.substance and (substance := intent.substance_by_key(item.substance)):
                sides.append((item, self.side(substance)))
        problems, tips = [], []
        for n, (first, a) in enumerate(sides):
            for second, b in sides[n + 1:]:
                if first.when and second.when and first.when != second.when:
                    continue
                found = compatibility.check(a, b)
                if found["level"] in ("evidence", "irritation"):
                    softer = found["level"] == "irritation" and (a.rinse_off or b.rinse_off)
                    problems += [p + (" Одно из средств смывается, поэтому риск ниже." if softer else "")
                                 for p in found["points"][:1]]
                    tips += found["how"][:1]
        classes = [c for _, side in sides for c in side.classes]
        strong = [c for c in classes if c in ("retinoid", "tretinoin", "aha", "bha", "pha")]
        if len(strong) >= 3:
            problems.append("Много отшелушивающих и обновляющих активов сразу: риск повредить барьер.")
        if any(i.when == "am" and {"retinoid", "tretinoin"} & set(s.classes) for i, s in sides):
            problems.append("Ретиноид утром: его лучше перенести на вечер.")
        has_spf = any(i.category == "sunscreen" for i in items)
        if strong and not has_spf:
            problems.append("Не вижу солнцезащиты, а с такими активами она нужна.")
            tips.append("Добавьте утром SPF 30+.")
        if problems:
            self.say(reply.block("verdict", level="irritation", title="Есть что поправить",
                                 text="Ниже то, на что стоит обратить внимание."),
                     reply.bullets("Замечания", _uniq(problems)[:6]))
            if tips:
                self.say(reply.bullets("Как поправить", _uniq(tips)[:5]))
        else:
            self.say(reply.block("verdict", level="ok", title="Явных конфликтов не вижу",
                                 text="По названным средствам и активам сочетания выглядят нормально."))
        unclear = [i.name.removesuffix(UNCLEAR) for i in items if i.name.endswith(UNCLEAR)]
        if unclear:
            self.say(reply.note("Под название " + ", ".join(f"«{n}»" for n in unclear) + " подходит несколько "
                                "средств: напишите полное, и я проверю по составу."))
        if any(not i.product_id and not i.substance for i in items):
            self.say(reply.note("Если названия и состава нет, средство в проверке не участвует: пришлите "
                                "названия, и я проверю точнее."))

    def routine_items(self, question: str) -> list[RoutineItem]:
        items: list[RoutineItem] = []
        when = None
        # «утром X и вечером Y», «X утром и Y вечером» — это разные части; «утром и вечером X» — одна
        question = re.sub(rf"({TIME})\s+и\s+(?=(?:по )?{TIME})", r"\1 + ", question, flags=re.IGNORECASE)
        question = re.sub(rf"({TIME})\s+и\s+", r"\1; ", question, flags=re.IGNORECASE)
        question = re.sub(rf"\s+и\s+(?=(?:по )?{TIME})", "; ", question, flags=re.IGNORECASE)
        for part in re.split(r"[;\n]|\.(?!\d)|(?<![а-яё])а (?=утр|вечер|на ночь|по )|,(?= ?(?:а )?(?:утр|вечер|на ночь|по ))",
                             question):
            lowered = part.lower()
            morning = bool(re.search(r"утр", lowered))
            evening = bool(re.search(r"вечер|на ночь|перед сном", lowered))
            if morning or evening:
                when = None if morning and evening else "am" if morning else "pm"
            parsed = self.router.parse(part, self.picks)
            covered = set()
            for product_id in parsed.products:
                item = self.catalog.items[product_id]
                items.append(RoutineItem(name=item.full, product_id=product_id, category=item.category, when=when))
                covered.add(item.category)
            for match in parsed.unresolved:
                if match.status == "versions":  # один товар, составы близки: берём выпускаемую версию
                    item = self.catalog.items[match.ids[0]]
                    items.append(RoutineItem(name=item.full, product_id=item.id, category=item.category, when=when))
                    covered.add(item.category)
                    continue
                # средство не определено: чужой состав не подставляем, учитываем только то, что названо
                name = TYPE_PREFIX.sub("", clean_text(match.query).strip(" ,.!?"))
                kinds = {self.catalog.items[i].category for i in match.ids} if match.status == "many" else set()
                kind = kinds.pop() if len(kinds) == 1 else next(
                    (c for w, c in TYPE_WORDS.items() if c and w in name.lower().split()), None)
                actives = [x for x in intent.substances_in(name.lower()) if x.active or x.group]
                items.append(RoutineItem(name=name + (UNCLEAR if match.status == "many" else " (нет в базе)"),
                                         substance=actives[0].key if actives else None, category=kind, when=when))
                covered.add(kind)
            for piece in re.split(r",| и (?=[а-яa-z])| плюс |\+", parsed.text):
                actives = [s for s in intent.substances_in(piece) if s.active or s.group]
                categories = [c for c in guard.categories_in(piece) if c not in covered]
                kind = categories[0] if len(categories) == 1 else None
                for substance in actives:  # «гликолевым тоником» — одно средство, а не два
                    items.append(RoutineItem(name=substance.label, substance=substance.key, category=kind, when=when))
                if not actives:
                    items += [RoutineItem(category=c, name="", when=when) for c in categories]
        return list({(i.name, i.category, i.when): i for i in items}.values())

    # ------------------------------------------------------------ свободный вопрос
    def do_general(self, request):
        answer = reply.faq(request.question)
        if answer:
            self.say(*answer)
            return
        try:
            if self.model_down:
                raise llm.LLMError("модель уже не ответила в этом ходу")
            text = llm.complete(GENERAL, request.question[:800])
        except llm.LLMError as exc:
            log.warning("Свободный вопрос без модели: %s", exc)
            if request.said.skin or request.said.concerns:  # то, что можно сказать без модели
                self.say(reply.text("Подробно объяснить причину сейчас не могу, но вот что учитывать."))
                self.do_skin_advice(request)
            else:
                self.say(reply.text(NO_MODEL))
            return
        checked = self.checked(text)
        if checked:
            self.say(reply.text(checked))
        else:
            log.warning("Ответ модели отклонён проверкой: %.300s", text)
            self.say(reply.text(UNSURE))

    def checked(self, text: str) -> str | None:
        """Свободный ответ модели: только по-русски, без служебного и без названий брендов и товаров."""
        text = re.sub(r"[*#`_]+", "", text or "").strip()
        letters = re.findall(r"[a-zа-яё]", text.lower())
        if not text or not letters or sum(c >= "а" for c in letters) < 0.6 * len(letters):
            return None
        if re.search(r"[{}<>\[\]]|https?:|(?<![a-z])id(?![a-z])|json|tool|инструмент|база данных", text, re.I):
            return None
        low = text.lower()
        brands = {i.brand.lower().removeprefix("the ") for i in self.catalog.items.values() if len(i.brand) > 3}
        if any(b in low for b in brands) or self.catalog.mentions(text):
            return None
        if len(text) > 900:
            cut = text[:900]
            text = cut[: max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? ")) + 1] or cut
        return text


GENERAL = """Ты консультант по уходу за кожей лица. Ответь на вопрос по-русски, коротко: 2–5 предложений.
Не называй бренды и конкретные товары, не придумывай составы, цены, проценты и исследования.
Если не уверен, так и скажи. При болезнях, беременности и лекарствах советуй врача.
Если вопрос не об уходе за кожей, вежливо скажи, что помогаешь только с уходом за кожей."""


def seed_state(history: list[dict]) -> State:
    """Для клиентов без состояния: что показывали в прошлых ответах."""
    shown = [i for h in history if h.get("role") == "assistant" for i in h.get("products") or []]
    last = next((h.get("products") for h in reversed(history)
                 if h.get("role") == "assistant" and h.get("products")), [])
    state = State(recommended_ids=_uniq(shown)[-SHOWN_MAX:], listed_ids=list(last)[:20],
                  last_intent="recommend" if shown else None)
    if len(state.listed_ids) == 1:
        state.product_id = state.listed_ids[0]
    return state


def handle_chat(conn, question: str, history: list[dict] | None = None, skin_type: str | None = None,
                profile_id: str | None = None, state: dict | None = None,
                sensitive: bool = False) -> Iterator[dict]:
    started = time.perf_counter()
    memory = dialog.load(state) or seed_state(history or [])
    form = "+".join(x for x in (skin_type, "sensitive" if sensitive and skin_type != "sensitive" else None) if x) or None
    if form != memory.form_skin:  # выбор в форме изменён: он важнее прежнего
        memory.form_skin = form
        memory.skin_types = form.split("+") if form else []
    events: list[dict] = []
    try:
        turn = Turn(conn, memory, profile_id)
        turn.run(question)
        events = turn.out
    except (psycopg2.Error, DatabaseError):
        log.exception("Ошибка базы данных")
        conn.rollback()
        events = [{"type": "error", "message": DB_ERROR}]
    except Exception:  # клиенту не показываем внутренности, причина остаётся в журнале
        log.exception("Ошибка при обработке вопроса")
        conn.rollback()
        events = [{"type": "error", "message": FAILED}]
    yield from events
    yield {"type": "state", "state": memory.model_dump(mode="json", exclude_defaults=True),
           "context": dialog.chips(memory)}
    log.info("ответ за %.2f с", time.perf_counter() - started)
    yield {"type": "done"}
