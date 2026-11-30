"""Разбор слов клиента: что нужно в составе, что исключить, тип кожи, проблемы, тип средства.

Важное для клиента определяется здесь кодом, а не моделью: прямо названные исключения
(«без отдушек», «аллергия на X») не могут потеряться. Правила намеренно перестраховываются:
лишнее исключение лучше пропущенного.
"""
import re
from dataclasses import dataclass, field
from typing import get_args

from app import mentions
from app.groups import COMPONENTS as COMPONENTS_BY_CODE, components_in, pure_component
from app.search import Group, norm

GROUPS = get_args(Group)

# ---------------------------------------------------------------- словарь
GROUP_STEMS = {
    "fragrance": ("отдуш", "ароматизатор", "парфюм", "духи", "духов", "запах", "fragrance", "parfum"),
    "oil": ("масл", "масел"),
    "alcohol_denat": ("спирт", "алкогол", "alcohol"),
    "silicone": ("силикон", "silicone"),
    "sulfate": ("сульфат", "sulfate", "sulphate"),
    "acid": ("кислот", "acid"),
    "retinoid": ("ретиноид", "retinoid"),
}
_B = r"(?<![а-яёa-z])"  # начало слова
# как тип кожи звучит в свободной речи («жирные кислоты» и «жирные спирты» кожей не являются)
SKIN_WORDS = {
    "oily": _B + r"(?<!не )(?:жирн[а-яё]*(?![а-яё])(?!\s*(?:кислот|спирт))|себоре[а-яё]*|лосн[ия][а-яё]*)",
    "dry": _B + r"(?<!не )(?:сух(?!ое масл|ой шампун)[а-яё]*|суховат[а-яё]*)",
    "combination": _B + r"(?:комбинированн[а-яё]*|смешанн[а-яё]* (?:тип|кож))",
    "sensitive": _B + r"(?:чувствительн[а-яё]*|реактивн[а-яё]* кож|раздраж[а-яё]* кож|кож[а-яё]* раздраж)",
    "normal": _B + r"(?:нормальн[а-яё]* (?:тип|кож)|кож[а-яё]* нормальн)",
}
CONCERN_WORDS = {
    "acne": _B + r"(?:акне|acne|прыщ|высыпан|угрев|угр(?:и|ей|ям|ями|ях)(?![а-яё])|воспален)",
    "pores": _B + r"(?:поры(?![а-яё])|порами(?![а-яё])|порах(?![а-яё])|(?:расширенн|забит)[а-яё]* пор"
                  r"|от пор(?![а-яё])|черн[а-яё]* точ|комедон)",
    "pigmentation": _B + r"(?:пигмент|пост[\s-]?акне|осветл|веснушк|мелазм|темн[а-яё]* пятн|пятн|(?:ровн|выровн)[а-яё]* тон)",
    "aging": _B + r"(?:морщин|антивозраст|омолож|омолаж|возрастн|anti[\s-]?age|антиэйдж|упругост|старени)",
    "redness": _B + r"(?:покраснен|краснот|краснее|розацеа|купероз)",
    "dehydration": _B + r"(?:обезвож|стянут|шелуш)",
    "barrier": _B + r"(?:барьер|поврежд[её]нн[а-яё]* кож|восстанавлива|восстановить кож|пересуш)",
}
NON_COMEDOGENIC = re.compile(r"(?:без )?(?:не)?комедоген[а-яё]*(?: (?:компонент|ингредиент|веществ)[а-яё]*)?"
                             r"|не (?:забива[а-яё]*|закупорива[а-яё]*) пор[а-яё]*")
ALLOW_OIL = re.compile(r"можно с маслами|с маслами можно|не против масел|масла (?:мне )?не мешают"
                       r"|(?<![а-яё])со? (?:растительн[а-яё]+ )?маслами(?![а-яё])")
SUITS = re.compile(r"подойд|подход|подойти|годит|можно ли|^(?:а )?можно|вредн|полезн[а-яё]* ли|хорош[а-яё]* ли|нужен ли"
                   r"|помога[ею]т ли|стоит ли|нельзя ли|сушит ли|забива[а-яё]* ли")
CAN = re.compile(r"(?<![а-яё])можно(?![а-яё])[^.!]*\?")  # «а масла можно?»
NEW_SKIN = re.compile(r"^(?:а )?(?:для|при) ")  # «для сухой кожи» — тот же подбор для другой кожи
ADVICE = re.compile(r"как(?:ие|ими|ой) (?:[а-яё]+ )?(?:ингредиент|компонент|актив|веществ)"
                    r"|что (?:[а-яё]+ )?(?:нужно|нельзя|можно|подходит|подойд[её]т|помогает|избегать|искать|делать)"
                    r"(?![а-яё])|чего (?:[а-яё]+ )?избегать|как (?:[а-яё]+ )?ухаживать"
                    r"|чем (?:увлажн|ухаживать|лечить|бороться|убрать|мазать)|на что обращать внимание")
CATEGORY_STEMS = {
    "sunscreen": ("spf", "спф", "солнцезащит", "санскрин", "sunscreen"),
    "cleanser": ("умыван", "умывалк", "очищающ", "пенк", "мицелляр", "cleanser"),
    "mask": ("маск", "пилинг"), "toner": ("тоник", "тонер", "toner"),
    "serum": ("сыворот", "serum"), "moisturizer": ("крем", "moisturizer"),
}

NEGATION = re.compile(r"(?<![а-яё])(без|аллерги[а-яё]* на|не переношу|не переносит|непереносимость"
                      r"|не содерж[а-яё]*|исключи[а-яё]*|чтобы? не было|не должно быть|не хочу|не надо|не нужн[а-яё]*)\s+")
GENITIVE = re.compile(r"(?:ов|ев|ей|ина|ола|она|ена|ида|ата|анта)$")  # «без ..., парабенов»
ALLERGY = re.compile(r"(?<!нет )аллерги[а-яё]* на|не переношу|непереносимость")
STOP_AT = re.compile(r"(?:^|\s+)(?:без|с|со|но|зато|а|для|до|от|в|на|чтобы|плюс|не|пожалуйста"
                     r"|запомни[а-яё]*|учитыва[а-яё]*|всегда)(?:\s+|$)")
IDIOM = re.compile(r"^(разниц|проблем|понятия|ума|труда|лишн|особ|ограничен|дополнительн|исключ|учит)")
SAVE_NOW = re.compile(r"запомн|учитыва|всегда|впредь|аллерги|не переношу|непереносим")
SYMPTOMS = re.compile(r"от[её]к|сыпь|сыпи|ожог|крапивниц|анафилак|задыха")
REQUEST = re.compile(r"подбер|подбор|подобрат|посовет|порекоменд|рекоменду|найд|покаж|нуж[енаы]|хочу"
                     r"|ищу|есть ли|^есть |выбрать|что[- ]нибудь|средств[а-яё]* от ")
EXPLAIN = re.compile(r"что такое|что за |для чего|зачем|чем полез|расскажи(?:те)? (?:про|о|об) "
                     r"|как действует|что делает|свойства")
# «я пользуюсь ретинолом», «после кислот»: названное здесь клиент в товаре не ищет
USAGE = re.compile(r"(?<![а-яё])(?:пользуюсь|использую|мажусь|наношу|применяю|уже есть|купил[а-я]*|после|перед"
                   r"|вместе с)(?![а-яё]).*?(?=[.,;!?]|(?<![а-яё])(?:нуж|хоч|посовет|подбер|подобр|найд|ищу"
                   r"|порекоменд|покаж)|$)")
# слово перед «кислотами», которое не называет конкретную кислоту
GENERIC_ADJECTIVE = ("отшелуш", "эксфолиир", "разн", "люб", "как", "эт", "так", "мягк", "нежн", "деликатн",
                     "активн", "нужн", "хорош", "слаб", "сильн", "натуральн", "косметическ", "уходов",
                     "полезн", "нескольк", "други", "подобн")
REFINE = re.compile(r"^(?:а|и|ещё|еще|тоже|такой же|такую же|только|можно)(?![а-яё])|дешевле|подороже"
                    r"|(?:ещё|еще|другие) вариант|что-нибудь (?:ещё|еще)")


def wants_more(text: str) -> bool:
    return bool(MORE.search(text) or OTHER_BRANDS.search(text) or REST.search(text) or SHOW_ALL.search(text))
_KIND = (r"(?:вариант|средств|крем|сыворот|тоник|тонер|пенк|умывал|маск|санскрин|солнцезащит|spf|спф|бренд|марк"
         r"|подходящ|продукт)")
# «ещё варианты», «другой SPF»: показать то, чего клиент ещё не видел
MORE = re.compile(r"(?<![а-яё])(?:ещё|еще|друг(?:ие|ой|ое|ую|ая|их|ого)|остальн[а-яё]+) (?:[а-яё]+ )?" + _KIND
                  + r"|что-нибудь (?:ещё|еще|другое)|что (?:ещё|еще) (?:есть|посоветуешь|можешь|предложишь)"
                  r"|^(?:а )?(?:ещё|еще|другие|дальше|следующие)(?: варианты)?[\s?!.]*$"
                  r"|(?:покажи|давай|дай)(?:те)? (?:мне )?(?:ещё|еще|дальше|следующ|друг(?:ие|ой))")
REST = re.compile(r"(?<![а-яё])остальн[а-яё]+")
OTHER_BRANDS = re.compile(r"друг(?:ие|их|ой|ого|им|ими) (?:[а-яё]+ )?(?:бренд|марк|фирм|производител)"
                          r"|(?:бренд|марк|фирм)[а-яё]* (?:по)?друг|не (?:только )?эт(?:и|их|от|ого) бренд")
# «покажи все подходящие», но не «я перепробовала все кремы»
SHOW_ALL = re.compile(r"(?<![а-яё])(?:все|всё) (?:[а-яё]+ )?(?:подходящ|вариант)"
                      r"|(?:покажи|выведи|дай|показать|перечисли|посмотреть|увидеть|подбери)(?:те)? (?:мне )?(?:все|всё)"
                      r"(?![а-яё])(?! (?:ингредиент|компонент|состав))"
                      r"|^(?:а )?(?:все|всё) [а-яё]+[\s?!.]*$"
                      r"|(?:весь|полный) список")
# «найди аналог», «чем заменить», «что-то похожее»
ALTERNATIVE = re.compile(r"аналог|альтернатив|заменител|(?<![а-яёa-z])дюп|(?<![a-z])dupes?(?![a-z])|что-то вроде"
                         r"|похож(?:ее|ий|ую|ие|ая) (?:на |по (?:составу|действию)|средств|крем|сыворот|тоник|пенк)"
                         r"|(?:что|найди|подбери|есть)[а-яё]* (?:[а-яё]+ )?похож|чем (?:можно )?заменить"
                         r"|замену(?![а-яё])")
# замена шага в составленном уходе
SWAP = re.compile(r"(?<![а-яё])(?:замени|заменить|замена|поменяй|поменять|смени|сменить)[а-яё]*")
SWAP_ONE = re.compile(r"(?<![а-яё])(?:друг(?:ой|ую|ое|ая)|вместо)(?![а-яё])")
ADD = re.compile(r"(?<![а-яё])(?:ещё и|еще и|и ещё|и еще|также|тоже|плюс|а ещё|а еще)(?![а-яё])")
GROUP_QUESTION = re.compile(r"что такое|что за |что (?:входит|относится|считается)|для чего|зачем|чем полез"
                            r"|расскажи|как действу|что дела|какие (?:[а-яё]+ )?(?:бывают|есть|знаете)"
                            r"|какие (?:[а-яё]+ )?(?:вы )?знаете|какие (?:ингредиенты|компоненты|вещества)")
PRICE = re.compile(r"(?:до|не дороже|дешевле|в пределах|бюджет[а-яё]*|максимум)\s*(\d[\d ]*)(?!\s*(?:%|мл|\d))")


def _words(text: str) -> list[str]:
    return [w for w, _ in mentions.tokenize(text)]


def _matching(text: str, table: dict) -> list[str]:
    words = _words(text)
    return [key for key, stems in table.items() if any(w.startswith(s) for w in words for s in stems)]


def groups_in(text: str) -> list[str]:
    found, rest = components_in(text.lower())  # «гиалуроновая кислота» не должна стать «кислотами»
    base = _matching(rest, GROUP_STEMS)
    if "эфирн" in rest and ("масл" in rest or "масел" in rest):
        base = ["essential_oil"] + [g for g in base if g != "oil"]
    return list(dict.fromkeys([*(code for code, _ in found), *base]))


def pure_group(term: str) -> str | None:
    """«отдушки», «эфирные масла», «fragrance» -> группа. Название ингредиента -> None."""
    t = norm(term)
    if t in GROUPS:
        return t
    if code := pure_component(t):
        return code
    words = _words(t)
    if len(words) == 1 or (len(words) == 2 and words[0].startswith("эфирн")):
        found = groups_in(t)
        return found[0] if found else None
    return None


def categories_in(text: str) -> list[str]:
    # «после умывания», «сыворотка под крем»: это не то, что клиент ищет
    text = re.sub(r"(?<![а-яё])(?:после|перед|под|вместо|кроме|поверх) [а-яё]+", " ", text)
    hits = _matching(text, CATEGORY_STEMS)
    return ["sunscreen"] if "sunscreen" in hits else hits


def category_in(text: str) -> str | None:
    hits = categories_in(text)
    return hits[0] if len(hits) == 1 else None


# ---------------------------------------------------------------- что сказал клиент
@dataclass
class Said:
    text: str  # вопрос в нижнем регистре
    groups: list[str] = field(default_factory=list)  # исключённые группы
    avoid: list[str] = field(default_factory=list)  # исключённые ингредиенты
    unrecognized: list[str] = field(default_factory=list)  # исключить просят, но не распознано
    wanted: list[str] = field(default_factory=list)  # названные без отрицания
    unknown_wanted: list[str] = field(default_factory=list)  # «с X», где X не распознан
    skin: list[str] = field(default_factory=list)
    category: str | None = None
    price: float | None = None
    categories: list[str] = field(default_factory=list)
    required: list[str] = field(default_factory=list)  # группы, которые должны быть в составе
    any_of: bool = False
    usage: str = ""  # «пользуюсь ретинолом»
    concerns: list[str] = field(default_factory=list)  # проблемы кожи
    allow: list[str] = field(default_factory=list)  # разрешено вопреки типу кожи
    strict: list[str] = field(default_factory=list)  # признаки, которые клиент запретил («некомедогенный»)


def _lexicon(conn):
    with conn.cursor() as cur:
        lexicon = mentions.load_lexicon(cur)
    conn.commit()
    return lexicon


def _requirements(said: Said, rest: str, lexicon) -> None:
    """Что клиент требует видеть в составе: группы, названные ингредиенты, незнакомые названия."""
    said.usage = " ".join(m.group() for m in USAGE.finditer(rest))
    text = USAGE.sub(lambda m: " " * len(m.group()), rest)
    # «салициловой и гликолевой кислотами» -> два названия
    text = re.sub(r"([а-яё]+(?:ую|ой|ая|ою)) и ([а-яё]+(?:ую|ой|ая|ою)) (кислот[а-яё]*)", r"\1 \3 и \2 \3", text)
    text = re.sub(r"церамид[а-яё]*(?=\s+(?:np|ap|eop|ng|ns|as|\d)(?![a-z]))", "ceramide", text)
    # сначала группы, затем отдельные ингредиенты («салициловая кислота»), последними общие «кислоты»
    found, masked = components_in(text, skip=("acid",))
    starts = [position for _, position in found]
    said.required = [code for code, _ in found]
    hits = [m for m in mentions.find_mentions(masked, lexicon) if not pure_group(m.term)]
    said.wanted = list(dict.fromkeys(m.term for m in hits))
    starts += [m.start for m in hits]
    tokens = mentions.tokenize(masked)
    for m in hits:
        first = next(i for i, (_, start) in enumerate(tokens) if start == m.start)
        word, start = tokens[first + m.length - 1]
        masked = masked[:m.start] + " " * (start + len(word) - m.start) + masked[start + len(word):]
    for match in re.finditer(COMPONENTS_BY_CODE["acid"].words, masked):
        position = match.start()
        before = re.search(r"([а-яё]+(?:ой|ую|ая|ые|ыми|ими|ых|их|ою|ий|ый))\s+$", text[:position])
        if before and not before.group(1).startswith(GENERIC_ADJECTIVE):
            word = re.match(r"[а-яёa-z]+", text[position:]).group()
            said.unknown_wanted.append(f"{before.group(1)} {word}")
        else:
            said.required.append("acid")
        starts.append(position)
    said.required = list(dict.fromkeys(said.required))
    if not (said.wanted or said.required or said.unknown_wanted):
        for phrase in re.findall(r"(?<![а-яё])(?:с|со) ([а-яёa-z][а-яёa-z -]{3,40})", text):
            phrase = STOP_AT.split(phrase)[0].strip()
            if (phrase and not pure_group(phrase) and not re.search(r"кож|spf|спф|эффект", phrase)
                    and not any(re.search(rx, phrase) for rx in [*CONCERN_WORDS.values(), *SKIN_WORDS.values()])):
                said.unknown_wanted.append(phrase)
    said.any_of = any(
        any(s < m.start() for s in starts) and any(m.end() <= s <= m.end() + 8 for s in starts)
        for m in re.finditer(r"(?<![а-яё])(?:или|либо)(?![а-яё])", text))


def skin_in(text: str) -> list[str]:
    found = [code for code, rx in SKIN_WORDS.items() if re.search(rx, text)]
    if {"oily", "dry"} <= set(found) and re.search(r"щ[её]к|т[\s-]?зон|местами", text):
        found = ["combination", *(c for c in found if c not in ("oily", "dry", "combination"))]
    return found


def parse(conn, question: str, lexicon=None) -> Said:
    text = norm(question)
    said = Said(text)
    if NON_COMEDOGENIC.search(text):  # не исключаемое название, а требование к составу
        said.strict.append("comedogenic")
        text = NON_COMEDOGENIC.sub(lambda m: " " * len(m.group()), text)
    lexicon = lexicon or _lexicon(conn)
    spans = []
    for match in NEGATION.finditer(text):
        cue = match.group(1)
        if text[:match.start()].rstrip().endswith(("нет", "не")):
            continue  # «нет аллергии на ...»
        offset = match.end()
        tail = re.split(r"[.;!?\n]", text[offset:], maxsplit=1)[0]
        if cue.startswith("не ") and not cue.startswith("не перенос"):  # «не хочу крем с отдушками»
            prefix = re.match(r"(?:[а-яё]+ ){0,2}?со? (?=[а-яё])", tail)
            if prefix:
                offset, tail = offset + prefix.end(), tail[prefix.end():]
        pieces = re.split(r"(\s*,\s*|\s+и\s+|\s+или\s+)", tail)
        position = offset
        for i in range(0, len(pieces), 2):
            raw = pieces[i]
            separator = pieces[i - 1] if i else ""
            part = STOP_AT.split(raw)[0].strip()
            if not part:
                break
            found = mentions.find_mentions(part, lexicon)
            group = pure_group(part)
            genitive = len(_words(part)) == 1 and bool(GENITIVE.search(part))
            # после запятой продолжаем осторожно: «без отдушек, пантенол нужен» не исключение
            if i and "," in separator and not (group or genitive):
                break
            if group:
                said.groups.append(group)
            elif found and (not i or sum(m.length for m in found) == len(_words(part))):
                said.avoid += [m.term for m in found]
            elif groups_in(part) and (not i or len(_words(part)) <= 3):
                said.groups += groups_in(part)
            elif (cue.startswith(("без", "аллерги", "не перенос", "непереносим"))
                    and (genitive or not i and len(_words(part)) <= 4) and not IDIOM.match(part)):
                said.unrecognized.append(part)
            else:
                break
            spans.append((position, position + len(part)))
            if part != raw.strip():
                break
            position += len(raw) + (len(pieces[i + 1]) if i + 1 < len(pieces) else 0)
    rest = list(text)
    for start, end in spans:
        rest[start:end] = " " * (end - start)
    rest = "".join(rest)
    said.groups = list(dict.fromkeys(said.groups))
    said.avoid = list(dict.fromkeys(said.avoid))
    _requirements(said, rest, lexicon)
    said.skin = skin_in(rest)
    said.concerns = [c for c, rx in CONCERN_WORDS.items() if re.search(rx, rest)]
    if ALLOW_OIL.search(rest) and "?" not in rest:
        said.allow = ["oil"]
    said.categories = categories_in(rest)
    said.category = said.categories[0] if len(said.categories) == 1 else None
    price = PRICE.search(rest)
    if price:
        said.price = float(price.group(1).replace(" ", "")) or None
    return said


def _uniq(items) -> list:
    return list(dict.fromkeys(items))
