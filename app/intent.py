"""Разбор вопроса кодом: названия средств, ингредиенты, ссылки на обсуждавшееся — и правила намерений.

Свободную речь понимает модель (app/planner.py): она строит план операций. Отсюда ей достаются
проверенные факты о вопросе. Правила этого файла — только для коротких однозначных команд
и как запасной вариант, когда модель выключена, недоступна или вернула негодный план.
Новые формулировки сюда добавлять не нужно.
"""
import re
from dataclasses import dataclass, field

from app import guard, mentions
from app.catalog import Catalog, Match
from app.dialog import State
from app.search import norm

INTENTS = ("find_product", "composition", "contains", "ingredient_info", "compatibility", "compare",
           "recommend", "find_alternatives", "routine", "analyze_routine", "suitability", "usage", "skin_advice",
           "profile_show", "profile_save", "reset", "safety", "greeting", "thanks", "off_face", "general")


# ---------------------------------------------------------------- вещества, названные в вопросе
@dataclass(frozen=True)
class Substance:
    key: str
    label: str
    inci: tuple[str, ...] = ()
    group: str | None = None      # группа для поиска по составу
    active: bool = True           # о сочетаемости имеет смысл говорить


_L = r"(?<![a-zа-яё])"
_ACID = r"(?:[\s-]*(?:кислот[а-яё]*|acid))?"
SUBSTANCE_WORDS: tuple[tuple[str, Substance], ...] = tuple((_L + "(?:" + rx + ")(?![a-zа-яё])", s) for rx, s in (
    (r"третиноин[а-яё]*|ретинов[а-яё]+ кислот[а-яё]*|tretinoin", Substance("tretinoin", "третиноин", ("Tretinoin",), "retinoid")),
    (r"адапален[а-яё]*|дифферин[а-яё]*|adapalene", Substance("adapalene", "адапален", ("Adapalene",), "retinoid")),
    (r"ретинал[ьяюе][а-яё]*|ретинальдегид[а-яё]*|retinal(?:dehyde)?", Substance("retinal", "ретиналь", ("Retinal",), "retinoid")),
    (r"ретинол[а-яё]*|retinol", Substance("retinol", "ретинол", ("Retinol",), "retinoid")),
    (r"ретиноид[а-яё]*|retinoids?", Substance("retinoid", "ретиноиды", ("Retinol",), "retinoid")),
    (r"бензоил[\s-]*пероксид[а-яё]*|перекис[а-яё]* бензоил[а-яё]*|пероксид[а-яё]* бензоил[а-яё]*|базирон[а-яё]*"
     r"|benzoyl peroxide|bpo|бпо", Substance("bpo", "бензоилпероксид", ("Benzoyl Peroxide",))),
    (r"гиалурон[а-яё]*" + _ACID + r"|hyaluron[a-z]*" + _ACID,
     Substance("hyaluronic", "гиалуроновая кислота", ("Sodium Hyaluronate",), "hyaluronic")),
    (r"витамин[а-яё]* ?[cс]|vitamin c|аскорбинов[а-яё]*" + _ACID + r"|ascorbic acid",
     Substance("vitamin_c", "витамин C", ("Ascorbic Acid",), "vitamin_c")),
    (r"ниацинамид[а-яё]*|никотинамид[а-яё]*|niacinamide|витамин[а-яё]* ?[bв]3",
     Substance("niacinamide", "ниацинамид", ("Niacinamide",))),
    (r"салицилов[а-яё]*" + _ACID + r"|salicylic" + _ACID, Substance("salicylic", "салициловая кислота", ("Salicylic Acid",), "bha")),
    (r"гликолев[а-яё]*" + _ACID + r"|glycolic" + _ACID, Substance("glycolic", "гликолевая кислота", ("Glycolic Acid",), "aha")),
    (r"молочн[а-яё]* кислот[а-яё]*|lactic acid", Substance("lactic", "молочная кислота", ("Lactic Acid",), "aha")),
    (r"миндальн[а-яё]* кислот[а-яё]*|mandelic acid", Substance("mandelic", "миндальная кислота", ("Mandelic Acid",), "aha")),
    (r"азелаинов[а-яё]*" + _ACID + r"|azelaic" + _ACID, Substance("azelaic", "азелаиновая кислота", ("Azelaic Acid",))),
    (r"(?:aha|аха)" + _ACID, Substance("aha", "AHA-кислоты", ("Glycolic Acid",), "aha")),
    (r"(?:bha|бха)" + _ACID, Substance("bha", "BHA-кислоты", ("Salicylic Acid",), "bha")),
    (r"(?:pha|пха)" + _ACID, Substance("pha", "PHA-кислоты", ("Gluconolactone",), "pha")),
    (r"(?:медн[а-яё]+ )?пептид[а-яё]*|peptides?", Substance("peptide", "пептиды", ("Palmitoyl Tripeptide-1",), "peptide")),
    (r"церамид[а-яё]*|ceramides?", Substance("ceramide", "церамиды", ("Ceramide NP",), "ceramide", False)),
    (r"пантенол[а-яё]*|panthenol", Substance("panthenol", "пантенол", ("Panthenol",), None, False)),
    (r"центелл[а-яё]*|centella|цик[аиуой]{1,2}|cica", Substance("centella", "центелла", ("Centella Asiatica Extract",), "centella", False)),
    (r"сквалан[а-яё]*|squalane", Substance("squalane", "сквалан", ("Squalane",), None, False)),
    (r"цинк[а-яё]*|zinc", Substance("zinc", "цинк", ("Zinc PCA",))),
    (r"антиоксидант[а-яё]*|antioxidants?", Substance("antioxidant", "антиоксиданты", ("Tocopherol",), "antioxidant", False)),
    (r"отшелушивающ[а-яё]+ (?:кислот[а-яё]*|средств[а-яё]*)|кислот(?:ами|ах|ам|ой|ою|ы|а|у|е)?|кислотн(?!ост)[а-яё]+|пилинг[а-яё]*|acids?",
     Substance("acid", "кислоты", ("Glycolic Acid", "Salicylic Acid"), "acid")),
))
# группы, которые обычно исключают: о них спрашивают «есть ли в составе»
BASE_LABELS = {"fragrance": "отдушки", "essential_oil": "эфирные масла", "oil": "масла",
               "alcohol_denat": "спирт", "silicone": "силиконы", "sulfate": "сульфаты"}


def substances_in(text: str, lexicon=None) -> list[Substance]:
    """Вещества и группы в порядке упоминания."""
    found: list[tuple[int, Substance]] = []
    masked = text
    for rx, substance in SUBSTANCE_WORDS:
        def blank(m, substance=substance):
            found.append((m.start(), substance))
            return " " * len(m.group())
        masked = re.sub(rx, blank, masked)
    if lexicon:  # раньше групп: «кокосовое масло» — это одно вещество, а не ещё и все масла
        tokens = mentions.tokenize(masked)
        starts = [start for _, start in tokens]
        for m in mentions.find_mentions(masked, lexicon):
            if not guard.pure_group(m.term):
                found.append((m.start, Substance("name:" + m.term, m.term, (m.term,))))
                word, start = tokens[starts.index(m.start) + m.length - 1]
                masked = _blank(masked, [(m.start, start + len(word))])
    for code in guard.groups_in(masked):
        if code in BASE_LABELS:
            stem = guard.GROUP_STEMS.get(code, ("эфирн",))[0]
            found.append((max(masked.find(stem), 0), Substance(code, BASE_LABELS[code], (), code, False)))
    unique: dict[str, Substance] = {}
    for _, substance in sorted(found, key=lambda x: x[0]):
        unique.setdefault(substance.key, substance)
    return list(unique.values())


def substance_by_key(key: str) -> Substance | None:
    if key.startswith("name:"):
        return Substance(key, key[5:], (key[5:],))
    return next((s for _, s in SUBSTANCE_WORDS if s.key == key), None)


# ---------------------------------------------------------------- ссылки на уже обсуждавшееся
_END = r"(?:ый|ий|ой|ая|ья|ое|ье|ую|ью|ого|ьего|ому|ьему|ым|ьим|ом|ьем|ые|ьи|ых|ьих|ыми|ьими|ей)"
ORDINALS = tuple((re.compile(_L + "(?:" + rx + r")(?![а-яё])(?!\s+(?:очеред|время|раз(?![а-яё])|недел|дн|шаг|этап))"), n)
                 for rx, n in ((r"перв" + _END + r"|1-?(?:й|я|е|ю|му|м)", 0),
                               (r"втор" + _END + r"|2-?(?:й|я|е|ю|му|м)", 1),
                               (r"трет" + _END + r"|3-?(?:й|я|е|ю|му|м)", 2),
                               (r"четв[её]рт" + _END + r"|4-?(?:й|я|е|ю|му|м)", 3),
                               (r"пят" + _END + r"|5-?(?:й|я|е|ю|му|м)", 4),
                               (r"последн(?:ий|яя|ее|юю|его|ей|ему|ем|им)", -1)))
BOTH = re.compile(_L + r"(?:оба|обе|обоих|обеих|обоими|между (?:ними|собой)|эти(?:х|ми)? (?:два|две|двух|средств|крем|сыворот)"
                       r"|их(?![а-яё])|они(?![а-яё])|ними(?![а-яё])|из (?:них|этих)|друг с другом)")
THIS = re.compile(_L + r"(?:эт(?:от|а|у|ой|ом|им|ого|ому)(?![а-яё])|эт[ои](?=\s+(?:крем|сыворот|средств|тоник|тонер|пенк|маск|гел))"
                       r"|(?:его|него|ним|нему|н[её]м|не[ейё]|е[её]|ней|нею|ему|он|она|оно)(?![а-яё])"
                       r"|(?:тот|того|тому) же|данн(?:ый|ом|ого|ое|ая))")
NOUNS = (("cleanser", "пенк|умывалк|гел[ья] для умыв|очищающ"), ("serum", "сыворот"), ("toner", "тоник|тонер"),
         ("moisturizer", "крем"), ("sunscreen", "санскрин|солнцезащит|spf|спф"), ("mask", "маск"))


@dataclass
class Request:
    intent: str = "general"
    mode: str | None = None
    text: str = ""                                          # вопрос в нижнем регистре без названий товаров
    question: str = ""
    products: list[int] = field(default_factory=list)       # о каких товарах речь, по порядку
    unresolved: list[Match] = field(default_factory=list)   # названы, но неясно какой / нет в базе
    substances: list[Substance] = field(default_factory=list)
    said: guard.Said = None
    explicit: bool = False                                  # товар назван или на него сослались словами
    ask_which: list[int] = field(default_factory=list)      # «этот крем», а их показано несколько
    missing: str | None = None                              # «этот тоник», а тоник не обсуждали
    # параметры из плана модели; у правил они определяются по словам вопроса
    sections: list[str] = field(default_factory=list)       # что интересует в составе
    paging: str | None = None                               # more | other_brands | all
    refine: bool | None = None                              # уточняет прошлый подбор
    steps: list[str] = field(default_factory=list)          # какие шаги ухода менять
    time: str | None = None                                 # morning | evening


# ---------------------------------------------------------------- формулировки
GREETING = re.compile(r"^(?:привет|здравствуй[а-яё]*|добр(?:ый|ого|ое) [а-яё]+|хай|hello|hi)[!.\s]*$")
THANKS = re.compile(r"^(?:спасибо|благодарю|супер|отлично|класс|ок(?:ей)?|понятно|ясно)(?: большое| тебе| вам)?[!.\s]*$")
RESET = re.compile(r"^(?:давай(?:те)? )?(?:начн[её]м (?:вс[её] )?(?:заново|сначала)|нач(?:ать|ни) заново|новый (?:диалог|разговор|чат)"
                   r"|забудь (?:вс[её]|это|наш разговор)|сброс(?:ь|ить)?(?: диалог| разговор)?)[!.\s]*$")
PROFILE_SHOW = re.compile(r"мой профиль|что (?:ты |вы )?(?:обо мне|про меня) (?:помни|зна)|что (?:ты |вы )?помни(?:шь|те) обо мне")
COMPOSITION = re.compile(r"(?<![а-яё])состав(?!ь|и(?![а-яё])|ить|им|лю|ля|ит)|из чего|(?:что|чего) (?:там |в н[её]м |в ней )?(?:входит|внутри)"
                         r"|(?<![a-z])inci(?![a-z])|ингредиент[а-яё]* (?:у|в|этого|этой|крема|сыворотки|средства)(?![а-яё])|список ингредиентов"
                         r"|разбер|разбор|проанализир|анализ(?:ируй)? |(?<![а-яё])актив(?:ы|ов|ные (?:компонент|ингредиент|веществ))"
                         r"|что в (?:н[её]м|ней)(?![а-яё])|какие (?:тут|здесь|в н[её]м|в ней) ")
SHOW_COMPOSITION = re.compile(r"(?:покаж[а-яё]*|дай|напиши|выведи|пришли) (?:мне )?(?:вс[её] |полн[а-яё]+ )?состав"
                              r"|состав (?:этого|его|е[её])(?![а-яё])")
ANALYSIS = re.compile(r"разбер|разбор|проанализир|анализ|оцени|что скажешь|насколько хорош|разъясни|объясни")
ACTIVES = re.compile(r"(?<![а-яё])актив")
OVERVIEW = re.compile(r"что в (?:составе|н[её]м|ней)|из чего|(?:что|чего) (?:там |в н[её]м |в ней )?(?:входит|внутри)")
CONTAINS = re.compile(r"(?<![а-яё])(?:есть(?: ли)?|содерж[а-яё]*|имеется|присутству[а-яё]*|а нет ли|нет ли)(?![а-яё])")
COMPARE = re.compile(r"сравн|отлича|разниц|что (?:из них )?(?:лучше|выбрать|взять)|как(?:ой|ая|ое|ую) (?:из (?:них|этих|двух) )?(?:лучше|выбрать|взять)"
                     r"|лучше (?:взять|выбрать)|(?<![a-z])vs(?![a-z])|versus")
COMPAT = re.compile(r"сочета|совмести|совмещ|вместе|одновременно|наслаив|смешив|мешать|миксов|в один (?:день|вечер|уход)|конфликт")
WITH_CAN = re.compile(r"(?<![а-яё])можно(?![а-яё]).{0,80}?(?<![а-яё])(?:с|со)(?![а-яё])|(?<![а-яё])(?:с|со)(?![а-яё]) .{0,60}?(?<![а-яё])можно(?![а-яё])"
                      r"|(?<![а-яё])дружит")
A_WITH = re.compile(r"^(?:а|и) (?:если )?(?:вместе )?(?:с|со) ")
USING = re.compile(r"(?<![а-яё])(?:пользуюсь|использую|мажусь|наношу|применяю|мой уход|моя рутина|у меня в уходе|сейчас в уходе)")
CHECK_ROUTINE = re.compile(r"правильно|нормально|так (?:можно|пойд[её]т|норм)|что (?:не так|изменить|поменять|добавить|убрать|скажешь)|проверь|оцени|разбери"
                           r"|мой уход|моя рутина|подскажи|всё ли|все ли|\?")
USAGE_Q = re.compile(r"как (?:(?:им|ей|этим|е[го]о|его|е[её]) )?(?:(?:правильно )?(?:пользова|использова|наносить|применять|вводить))"
                     r"|когда (?:лучше )?(?:наносить|использовать|применять)|сколько раз|как часто|утром или (?:вечером|на ночь)"
                     r"|в каком порядке|порядок нанесени|что (?:сначала|раньше)|можно (?:ли )?(?:[а-яё ]{0,25})?(?:утром|вечером|на ночь|каждый день|ежедневно)"
                     r"|(?:утром|вечером|на ночь|каждый день|ежедневно) (?:[а-яё ]{0,15})?можно")
ROUTINE_BUILD = re.compile(r"(?<![а-яё])(?:уход(?:а|у|ом|е)?(?![а-яё])|рутин|набор|комплект|комплекс|схем[ауы] ухода)|составь|утр(?:о|ом) и (?:на )?вечер")
PICK = re.compile(guard.REQUEST.pattern + r"|подскажи(?:те)? (?:крем|сыворот|тоник|пенк|маск|средств)|составь|есть что")
# «а он не высушит?», «не забьёт поры?» — вопрос о том, подойдёт ли средство
EFFECT = re.compile(r"(?:вы|пере)?суш(?:ит|ат)|заб[ьи][её]?т|забива[ею]т|раздраж(?:ит|ат|ает)|жирнит|щип(?:ет|лет)")
FILLERS = frozenset("а и ну найди найдите покажи покажите есть ли у вас в базе средство крем сыворотку сыворотка "
                    "тоник пенку пенка маску маска что про расскажи расскажите о об это этот эта эту такое за "
                    "пожалуйста знаешь знаете мне нужен нужна нужно ищу".split())
# «для чего нужен ниацинамид» — вопрос о веществе, а не «нужен крем»
PURPOSE_Q = re.compile(r"(?:для чего|зачем)(?: [а-яё]+)? нуж[а-яё]+")
UNKNOWN_Q = re.compile(r"(?:что такое|что за|для чего нуж[а-яё]+) .+ в (?:косметике|составе)|что за (?:ингредиент|компонент)")
CLAIMS = re.compile(r"вылеч|излеч|исцел|гарантир")
WHY = re.compile(r"(?<![а-яё])(?:почему|отчего|из-за чего)(?![а-яё])")
ASKS_ITEMS = re.compile(r"подбер|подбор|подобрат|посовет|порекоменд|найд|средств|составь")
# шаги ухода, которые не совпадают с названием типа средства
STEP_WORDS = re.compile(r"очищени|умывани|(?<![а-яё])актив|(?<![а-яё])шаг")
CHEAPER = re.compile(r"дешевле|подешевле|бюджетн|недорог")
BARE_REF = re.compile(r"^(?:а|и|ну а)? ?(?:что насч[её]т |как насч[её]т |у |про )?(?:перв[а-яё]+|втор[а-яё]+|трет[а-яё]+|последн[а-яё]+)"
                      r"(?: (?:вариант[а-яё]*|средств[а-яё]*|крем[а-яё]*|сыворотк[а-яё]*))?[\s?!.]*$")
OFF_FACE = re.compile(r"волос|шампун|кож[а-яё]* головы|дезодорант|антиперспирант|для тела|для рук|для ног|для губ|ногт")
FACE = re.compile(r"лиц[оа]")
PREGNANT = re.compile(r"беремен|кормл[а-яё]+ грудью|грудн[а-яё]+ вскармливан|лактаци")
# снять ограничение (а «теперь можно с маслами» в подборе — это уточнение запроса)
LIFT = re.compile(r"(?:убер|убрат|сними|снять|удали|отмени|очисти)[а-яё]* (?:[а-яё]+ )?(?:ограничени|запрет|исключени|аллерги)"
                  r"|(?:ограничени|запрет|исключени)[а-яё]* (?:на .{3,40} )?(?:убер|сними|отмени)|можно снова|снова можно"
                  r"|больше не (?:нужно )?(?:исключ|учит)|не нужно (?:больше )?(?:исключ|учит)|уберите это ограничение")
NOT_PREGNANT = re.compile(r"не беремен|уже не кормлю|роди(?:ла|лся)")


def _blank(question: str, spans: list[tuple[int, int]]) -> str:
    chars = list(question)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    return "".join(chars)


class Router:
    def __init__(self, conn, catalog: Catalog, state: State):
        self.conn, self.catalog, self.state = conn, catalog, state
        with conn.cursor() as cur:
            self.lexicon = mentions.load_lexicon(cur)
        conn.commit()

    # ------------------------------------------------------------ разбор вопроса
    def parse(self, question: str, picks: dict[str, int] | None = None) -> Request:
        picks = picks or {}
        matches = self.catalog.mentions(question)
        clean = question
        if matches:  # «Panthenol Cream» в названии — это не просьба о пантеноле и не тип средства
            clean = _blank(question.lower(), [m.span for m in matches])
        request = Request(question=question, text=norm(clean))
        request.said = guard.parse(self.conn, clean, self.lexicon)
        request.substances = substances_in(request.text, self.lexicon)
        for match in matches:
            if match.query.lower() in picks:
                request.products.append(picks[match.query.lower()])
            elif match.status == "one":
                request.products.append(match.ids[0])
            else:
                request.unresolved.append(match)
        request.explicit = bool(matches)
        if matches:  # название заменяем меткой, чтобы формулировки вокруг него читались
            marked = question.lower()
            for m in reversed(matches):
                marked = marked[:m.span[0]] + " ¤ " + marked[m.span[1]:]
            request.text = norm(marked)
        self._references(request, len(matches))
        return request

    def _references(self, request: Request, named: int) -> None:
        """«этот крем», «первый вариант», «второе», «оба», «его»."""
        text, state = request.text, self.state
        listed = [i for i in state.listed_ids if i in self.catalog.items]
        focus = state.product_id if state.product_id in self.catalog.items else None
        found: list[int] = []
        ordinals = sorted((m.start(), n) for rx, n in ORDINALS for m in rx.finditer(text))
        for _, n in ordinals:
            if listed and n < len(listed):
                found.append(listed[n])
        if not found and BOTH.search(text) and len(listed) >= 2 and not named:
            found = listed[:3]
        if not found and THIS.search(text):
            noun = next((code for code, rx in NOUNS
                         if re.search(r"(?:эт[а-яё]*|тот же|та же) (?:[а-яё]+ )?(?:" + rx + ")", text)), None)
            if noun and (not focus or self.catalog.items[focus].category != noun):
                same = [i for i in listed if self.catalog.items[i].category == noun]
                if len(same) == 1:
                    found = same
                elif same:
                    request.ask_which = same
                elif focus and not named and self.catalog.items[focus].category in (
                        (None, "sunscreen", "mask") if noun == "moisturizer" else (None,)):
                    found = [focus]  # «кремом» называют и санскрин, и маску
                elif not named:
                    request.missing = noun
            elif focus:
                found = [focus]
            elif len(listed) == 1:
                found = listed
            elif listed and noun:
                request.ask_which = listed[:5]
        if found or request.ask_which or request.missing:
            request.explicit = True
        request.products = list(dict.fromkeys([*found, *request.products]))

    # ------------------------------------------------------------ намерение по правилам
    def rules(self, r: Request) -> Request:
        text, said, state = r.text, r.said, self.state
        listed, focus = state.listed_ids, state.product_id
        named = bool(r.products or r.unresolved or r.ask_which)
        subs = r.substances
        actives = [s for s in subs if s.active]
        pick = bool(PICK.search(PURPOSE_Q.sub(" ", text)))
        asks_category = bool(said.categories) and not r.explicit
        short = len(text.split()) <= 7

        def done(intent: str, mode: str | None = None) -> Request:
            r.intent, r.mode = intent, mode
            if intent in ("composition", "contains", "suitability", "usage", "compatibility", "find_alternatives") \
                    and not (r.products or r.unresolved or r.ask_which or r.missing) and focus:
                # речь о текущем товаре, даже если он не назван («а с ретинолом можно?»)
                pair_only = intent == "compatibility" and len(actives) >= 2 and not THIS.search(text)
                general = intent == "usage" and subs
                if not pair_only and not general:
                    r.products = [focus]
            return r

        if GREETING.match(text):
            return done("greeting")
        if THANKS.match(text):
            return done("thanks")
        if RESET.match(text):
            return done("reset")
        if guard.SYMPTOMS.search(text):
            return done("safety")
        if PROFILE_SHOW.search(text):
            return done("profile_show")
        if OFF_FACE.search(text) and not FACE.search(text) and not named:
            return done("off_face")
        if CLAIMS.search(text):  # обещаний лечения не подтверждаем и подбор вместо ответа не подсовываем
            return done("general")
        if UNKNOWN_Q.search(text) and not subs and not named:
            return done("ingredient_info")

        # раньше сочетаемости: «можно снова предлагать с отдушками, уберите ограничение» — это про профиль
        removing = bool(LIFT.search(text))
        saving = guard.SAVE_NOW.search(text) and (said.groups or said.avoid or said.unrecognized or said.skin)
        if "?" not in text and not pick and not asks_category and not named:
            if removing:  # что снять, названо без отрицания: «запрет на силиконы», «снова можно с отдушками»
                groups = said.groups or guard.groups_in(text)
                terms = said.avoid or said.wanted
                if groups or terms:
                    said.groups, said.avoid = groups, terms
                    return done("profile_save", "remove")
            elif saving:
                return done("profile_save", "add")

        # «а у второго?» — то же самое про другое средство
        if r.explicit and BARE_REF.match(text) and r.products:
            again = state.last_intent
            if again == "compatibility" and state.substances:
                r.substances = [s for k in state.substances if (s := substance_by_key(k))]
                return done("compatibility")
            if again in ("composition", "suitability", "usage", "contains"):
                if again == "contains":
                    r.substances = [s for k in state.substances if (s := substance_by_key(k))]
                return done(again, "inci" if again == "composition" else None)
            return done("find_product")

        # «а для сухой?» после сравнения или оценки — то же самое под другую кожу
        if (said.skin or said.concerns) and short and not named and not said.categories and not pick and not subs:
            if state.last_intent == "compare" and len(state.compare_ids) >= 2:
                r.products = list(state.compare_ids)
                return done("compare")
            if state.last_intent == "suitability" and focus:
                return done("suitability")

        # аналог названного или обсуждаемого средства. «Чем заменить крем» в уходе — замена шага
        if guard.ALTERNATIVE.search(text):
            step = state.built and not named and (guard.SWAP.search(text) or state.last_intent == "routine"
                                                  and not re.search(r"аналог|альтернатив|похож|дюп", text))
            about = named or r.missing or not subs and (focus or listed or re.search(r"аналог|дюп", text))
            if about and not step:
                if not named and not r.missing and not focus and len(listed) > 1:
                    r.ask_which = listed[:5]
                return done("find_alternatives")

        compat_words = bool(COMPAT.search(text))
        wants_pick = pick and asks_category and not compat_words and not SHOW_COMPOSITION.search(text)

        if COMPARE.search(text):
            if len(r.products) >= 2 or r.unresolved or (named and focus and focus not in r.products):
                if len(r.products) == 1 and not r.unresolved and focus and focus not in r.products:
                    r.products = [focus, *r.products]
                return done("compare")
            if len(subs) >= 2:
                return done("ingredient_info", "difference")
            if len(listed) >= 2 and not subs and not asks_category or BOTH.search(text) and len(listed) >= 2:
                r.products = r.products if len(r.products) >= 2 else listed[:3]
                return done("compare")
            if re.search(r"сравни", text):
                return done("compare")

        if COMPOSITION.search(text) and not wants_pick and not (asks_category and (said.required or said.wanted)):
            group_talk = subs and not named and re.search(r"что (?:такое|входит в|относится)", text)
            about_person = (said.skin or said.concerns) and not named and not focus
            if not group_talk and not about_person and (named or focus or not subs):
                mode = ("analysis" if ANALYSIS.search(text) else "actives" if ACTIVES.search(text)
                        else "overview" if OVERVIEW.search(text) else "inci")
                return done("composition", mode)

        if CONTAINS.search(text) and subs and (r.explicit or focus and not asks_category and not pick):
            if not compat_words:
                return done("contains")

        using = bool(USING.search(text))
        many = len(r.products) + len(r.unresolved) + len([s for s in subs if s.active or s.group]) >= 2
        if using and not pick and (many or re.search(r"мой уход|моя рутина", text)) \
                and (CHECK_ROUTINE.search(text) or not compat_words):
            return done("analyze_routine")
        if re.search(r"(?:проверь|оцени|разбери|проанализируй) (?:мой|мою) (?:уход|рутину)", text):
            return done("analyze_routine")

        # «теперь можно с маслами» снимает условие подбора, это не вопрос о сочетании
        lifting = bool(set(said.allow) & set(state.search.avoid_groups)) and short and not named
        oil_talk = lifting or said.allow and state.last_intent == "recommend"
        if not wants_pick and not oil_talk:
            with_can = bool(WITH_CAN.search(text)) and (named or bool(actives) or bool(subs))
            again = A_WITH.match(text) and state.last_intent == "compatibility" and subs
            if compat_words or again or with_can and not (asks_category and not r.explicit):
                return done("compatibility")

        if USAGE_Q.search(text) and not pick:
            return done("usage")

        if guard.SUITS.search(text) and not pick and (r.explicit or focus and short and not subs):
            if not asks_category or r.explicit:
                return done("suitability")

        if EFFECT.search(text) and (r.explicit or focus and short) and not pick and not asks_category and not subs:
            return done("suitability")

        built = state.built
        in_routine = built and (not named or not r.unresolved
                                and {*r.products, *r.ask_which} <= {s.id for s in built.steps})
        # «поменяй тип кожи на жирную» — тот же уход для другой кожи, а не замена средства
        if in_routine and said.skin and guard.SWAP.search(text) and not (said.categories or STEP_WORDS.search(text)):
            return done("routine")
        if in_routine and not subs and (said.categories or STEP_WORDS.search(text) or not said.skin) and (
                guard.SWAP.search(text) and not re.search(r"что (?:мне )?(?:замени|поменя|смени)", text)
                or state.last_intent == "routine" and guard.SWAP_ONE.search(text)
                and (said.categories or STEP_WORDS.search(text))):
            return done("routine", "replace")

        if ROUTINE_BUILD.search(text) and not (len(said.categories) == 1) and not said.required and not named:
            if pick or said.skin or said.concerns or re.search(r"составь|уход", text) and short:
                if not re.search(r"что такое|почему|зачем", text):
                    return done("routine")

        # «что нужно жирной коже?» — вопрос о потребностях, а не просьба подобрать товар
        if (said.skin or said.concerns) and not named and not said.categories and guard.ADVICE.search(text) \
                and not ASKS_ITEMS.search(text):
            return done("skin_advice")

        explain = guard.EXPLAIN.search(text) or guard.GROUP_QUESTION.search(text)
        if explain and subs and not named and not pick and not said.categories and not said.skin:
            return done("ingredient_info")

        if (said.skin or said.concerns or state.skin_types) and not pick and not asks_category and not named:
            if guard.ADVICE.search(text):
                return done("skin_advice")
            if subs and (guard.SUITS.search(text) or guard.CAN.search(text)):
                return done("skin_advice")

        # уточнение к аналогам: «ещё», «другие бренды», «а без отдушек?»
        analog = state.analog
        if state.last_intent == "find_alternatives" and analog and not named and not (explain and not pick) \
                and (not said.categories or analog.source in self.catalog.items
                     and set(said.categories) == {self.catalog.items[analog.source].category}) \
                and (guard.wants_more(text) or short and (said.groups or said.avoid or said.required or said.wanted
                     or said.allow or said.price or said.strict or said.skin or CHEAPER.search(text))):
            return done("find_alternatives", "refine")

        refine = lifting or state.last_intent in ("recommend", "routine") and not named and (
            guard.REFINE.search(text) or guard.NEW_SKIN.search(text) or guard.wants_more(text) or short and (
                said.categories or said.skin or said.concerns or said.groups or said.avoid or said.required
                or said.wanted or said.allow or said.price or said.strict or CHEAPER.search(text)))
        # «ещё варианты» после вопроса о составе — всё равно продолжение подбора
        refine = refine or bool(state.shown) and not named and not subs and guard.wants_more(text)
        constrained = said.groups or said.avoid or said.unrecognized or said.required or said.wanted \
            or said.unknown_wanted or said.skin or said.concerns or said.price or said.strict
        if not named:
            if refine and not (explain and not pick):
                return done("recommend", "refine")
            if pick and (said.categories or constrained or re.search(r"средств|что-нибудь|что нибудь", text)
                         and "расскаж" not in text):
                return done("recommend")
            if said.categories and (constrained or short) and not explain \
                    and not re.search(r"(?<![а-яё])(?:как|почему|зачем|когда|сколько|нужен ли)(?![а-яё])", text):
                return done("recommend")
            if A_WITH.match(text) and subs and focus:
                return done("compatibility")

        if named:
            return done("find_product")
        if (said.skin or said.concerns) and not subs and short and not WHY.search(text):
            return done("skin_advice")
        if subs and short and not re.search(r"почему|зачем|когда|сколько|как(?![а-яё])", text):
            return done("ingredient_info")
        return done("general")

    def route(self, question: str, picks: dict[str, int] | None = None) -> Request:
        """Разбор только правилами."""
        return self.rules(self.parse(question, picks))


# ---------------------------------------------------------------- ответ на уточняющий вопрос
def choice(question: str, options: list[int], labels: dict[int, str]) -> int | None:
    """Какой вариант выбрал клиент: «2», «второй», «первую версию» или название."""
    text = norm(question).strip(" .!?")
    if re.fullmatch(r"(?:версия |вариант |номер |№ ?)?\d{1,2}", text):
        n = int(re.search(r"\d+", text).group()) - 1
        return options[n] if 0 <= n < len(options) else None
    short = len(text.split()) <= 4
    if short:
        for rx, n in ORDINALS:
            if rx.search(text):
                return options[n] if -len(options) <= n < len(options) else None
    exact = [i for i in options if norm(labels.get(i, "")) == text]
    if exact:
        return exact[0]
    words = [w for w in re.findall(r"[a-z0-9]+", text) if len(w) > 2]
    if words and short:
        hits = [i for i in options if all(w in norm(labels.get(i, "")) for w in words)]
        if len(hits) == 1:
            return hits[0]
    return None
