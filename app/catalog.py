"""Поиск конкретного товара по названию и его состав из PostgreSQL.

Понимает полное и сокращённое название, бренд (в том числе по-русски), часть названия,
любой регистр и небольшие опечатки. Состав берётся только из БД, в порядке этикетки.
"""
import difflib
import re
from dataclasses import dataclass, field

from app.search import product_key
from app.text import canon, clean_text

BRANDS_RU = (
    (r"пурит[оа]|пьюрит[оа]", "purito"), (r"[цс]ер[ао]в[еэи]", "cerave"), (r"косрх|коср[кх]с|козрикс", "cosrx"),
    (r"(?:зе )?[оа]рд[иы]нар[иы]", "ordinary"), (r"ля[ -]?рош(?:[ -]?позе?)?", "la roche posay"),
    (r"биодерм[а-яё]*", "bioderma"), (r"инки(?:[ -]?лист)?", "inkey list"),
    (r"бьюти оф (?:дж|ч)осон[а-яё]*", "beauty of joseon"), (r"гик (?:энд|и) горджес", "geek gorgeous"),
    (r"кодали", "caudalie"), (r"скинс[ьъ]?ютикалс", "skinceuticals"),
)
# русские слова внутри названия («крем пурито с бамбуком»): учитываются только рядом с брендом/латиницей
WORDS_RU = (
    (r"бамбук?[а-яё]*", "bamboo"), (r"пантенол[а-яё]*", "panthenol"), (r"муцин[а-яё]*|улитк[а-яё]*", "snail"),
    (r"ниацинамид[а-яё]*", "niacinamide"), (r"центелл[а-яё]*", "centella"), (r"ретинол[а-яё]*", "retinol"),
    (r"крем(?:а|у|ом|е|ы|ов)?", "cream"), (r"сыворотк[а-яё]*", "serum"), (r"тоник[а-яё]*|тонер[а-яё]*", "toner"),
    (r"пенк[а-яё]*|умывалк[а-яё]*", "cleanser"), (r"санскрин[а-яё]*", "sunscreen"), (r"маск[а-яё]*", "mask"),
)
# слова, которые сами по себе товар не определяют
GENERIC = frozenset(
    "cream creme serum cleanser toner gel lotion moisturizer moisturiser moisturizing moisturising sunscreen spf "
    "face facial skin the for and with of acid acids solution mask essence fluid oil foam wash water version old "
    "new eu inci vitamin hyaluronic retinol niacinamide ceramide ceramides peptide peptides panthenol squalane "
    "salicylic glycolic lactic aha bha pha zinc centella la a c e b".split())
# из общих слов эти всё же подсказывают похожее средство
ACTIVE_WORDS = frozenset("hyaluronic retinol niacinamide ceramide ceramides peptide peptides panthenol squalane "
                         "salicylic glycolic lactic zinc centella".split())
CONFUSABLE = frozenset(("retinol", "retinal", "retinoid"))  # похожи на вид, но это разные вещества
# слово типа средства в запросе -> категория: товар другого типа не подходит
TYPE_WORDS = {"cream": "moisturizer", "creme": "moisturizer", "serum": "serum", "cleanser": "cleanser",
              "toner": "toner", "sunscreen": "sunscreen", "mask": "mask",
              "gel": None, "lotion": None, "essence": None}  # None: слово должно быть в названии

TOKEN = re.compile(r"[a-zà-ÿ]+|[а-яё]+|\d+(?:[.,]\d+)?")
ASK_COMPOSITION = re.compile(r"состав|разбер|разбор")
PICKING = re.compile(r"подбер|подбор|подобрат|посовет|порекоменд")
BREAK = re.compile(r"[,;?!\n()«»\"]|\.(?!\d)")


def _tokens(text: str) -> list[str]:
    return [t.replace(",", ".") for t in TOKEN.findall(clean_text(text).lower())]


def full_name(brand: str, name: str) -> str:
    """Бренд не повторяется, если уже есть в названии («Inkey list» + «The Inkey List …»)."""
    def bare(value: str) -> str:
        return re.sub(r"^the ", "", value.lower())
    return name if brand and bare(name).startswith(bare(brand) + " ") else f"{brand} {name}".strip()


@dataclass(frozen=True)
class Item:
    id: int
    brand: str
    name: str
    category: str | None
    composition: tuple[str, ...]  # нормализованный состав: чтобы различать версии
    area: str = "face"
    gone: bool = False  # подтверждённо снято с производства

    @property
    def full(self) -> str:
        return full_name(self.brand, self.name)

    @property
    def discontinued(self) -> bool:
        return self.gone or "discontinued" in self.name.lower()


@dataclass
class Match:
    status: str                     # one | versions | many | none
    ids: list[int]
    query: str = ""                 # что именно искали
    span: tuple[int, int] = (0, 0)  # где это в вопросе
    brand: str | None = None        # назван только бренд (и, может быть, тип средства)


def ingredient_key(name: str) -> str:
    key = re.sub(r", ?", ",", canon(name))
    return "water" if re.fullmatch(r"(?:aqua|water|eau)(?:[ /](?:aqua|water|eau))*", key) else key


@dataclass
class Catalog:
    items: dict[int, Item] = field(default_factory=dict)

    @classmethod
    def load(cls, conn) -> "Catalog":
        with conn.cursor() as cur:
            cur.execute("""SELECT p.id, COALESCE(b.name, ''), p.name, p.category,
                                  COALESCE(array_agg(i.inci_name ORDER BY pi.position)
                                           FILTER (WHERE i.id IS NOT NULL), '{}'),
                                  p.area, p.discontinued
                           FROM products p LEFT JOIN brands b ON b.id = p.brand_id
                           LEFT JOIN product_ingredients pi ON pi.product_id = p.id
                           LEFT JOIN ingredients i ON i.id = pi.ingredient_id
                           GROUP BY p.id, b.name ORDER BY p.id""")
            items = {r[0]: Item(r[0], r[1], r[2], r[3], tuple(ingredient_key(n) for n in r[4]), r[5], r[6])
                     for r in cur.fetchall()}
        conn.commit()
        return cls(items)

    # ------------------------------------------------------------ сопоставление
    @staticmethod
    def _similar(query: str, token: str) -> float:
        if query == token:
            return 1.0
        if query in CONFUSABLE and token in CONFUSABLE:
            return 0.0
        if min(len(query), len(token)) < 4:
            return 0.0
        if token.startswith(query):
            return 0.9
        ratio = difflib.SequenceMatcher(None, query, token).ratio()
        return ratio * 0.95 if ratio >= 0.8 else 0.0

    def _score(self, item: Item, words: list[str]) -> tuple[float, float, int, bool]:
        """(доля совпавшего в запросе, доля совпавшего в названии, значимых слов, назван бренд)."""
        brand = [t for t in _tokens(item.brand) if t != "the"]
        name = [t for t in _tokens(item.name) if t not in ("the", "and", *brand)]
        got = total = 0.0
        distinct, by_brand, used = 0, False, set()
        for word in words:
            weight = 0.4 if word in GENERIC - ACTIVE_WORDS else 1.0
            best, where = max(((self._similar(word, t), t) for t in [*brand, *name]), default=(0.0, ""))
            total += weight
            got += weight * best
            if best:
                used.add(where)
                distinct += word not in GENERIC
                by_brand |= where in brand and word not in GENERIC
        return (got / total if total else 0.0,
                sum(t in used for t in name) / len(name) if name else 0.0, distinct, by_brand)

    def find(self, text: str, category: str | None = None) -> Match:
        """Товар по названию. category («пенка», «сыворотка») сужает широкий запрос."""
        words = [w for w in _tokens(text) if w not in ("the", "and")]
        scored = [(self._score(i, words), i) for i in self.items.values()]
        good = [(s, i) for s, i in scored if s[0] >= 0.74 and s[2]]
        if category and any(i.category == category for _, i in good):
            good = [(s, i) for s, i in good if i.category == category]
        kind = next((w for w in reversed(words) if w in TYPE_WORDS), None)
        if kind:
            good = [(s, i) for s, i in good if s[1] >= 0.99 or self._is_kind(i, kind)]
        if not good:
            return Match("none", self._near(words, scored), text)
        brand = self._brand_only(words)
        if kind and any(_tokens(i.name)[-1:] == [kind] for _, i in good):  # «…cream», а не «cream mist»
            good = [(s, i) for s, i in good if "mist" not in _tokens(i.name) or "mist" in words]
        top = max(s[0] for s, _ in good)
        pool = [(s, i) for s, i in good if s[0] >= top - 0.04]
        precision = max(s[1] for s, _ in pool)
        # названо целиком — берём его; названа только часть — подходят все товары с этими словами
        best = [i for s, i in pool if precision < 0.99 or s[1] >= 0.99]
        keys = {product_key(i.brand, i.name) for i in best}
        if brand and precision < 1:  # «крем пурито»: подходит любой крем бренда
            best = [i for _, i in good]
            keys = {product_key(i.brand, i.name) for i in best}
        if len(keys) > 1:
            best.sort(key=lambda i: (i.discontinued, -self._score(i, words)[1], i.id))
            return Match("many", self._distinct(best)[:6], text, brand=brand)
        ids = self.versions(best[0].id)
        return Match("one" if len(ids) == 1 else "versions", ids, text)

    def _has(self, item: Item, word: str) -> bool:
        return any(self._similar(word, t) for t in _tokens(item.name))

    def _is_kind(self, item: Item, word: str) -> bool:
        category = TYPE_WORDS[word]
        if category is None:
            return self._has(item, word)
        # «Foam Cream Cleanser» — не крем: слово в названии считается только без своей категории
        return item.category == category or (item.category in (None, "other") and self._has(item, word))

    def _near(self, words: list[str], scored: list) -> list[int]:
        """Похожие названия для «не найдено»: общим должно быть содержательное слово, а не бренд или цифры."""
        brands = {t for i in self.items.values() for t in _tokens(i.brand)}
        named = {b for b in brands if any(self._similar(w, b) for w in words)}
        keys = [w for w in words if len(w) >= 4 and w.isalpha() and w not in GENERIC - ACTIVE_WORDS
                and not any(self._similar(w, b) for b in brands)]
        near = []
        for (score, precision, _, _), item in scored:
            name = [t for t in _tokens(item.name) if t not in _tokens(item.brand)]
            shared = sum(any(difflib.SequenceMatcher(None, w, t).ratio() >= 0.75 for t in name) for w in keys)
            same_brand = bool(named & set(_tokens(item.brand)))
            same_kind = any(item.category == TYPE_WORDS.get(w) for w in words)
            if (shared and (same_brand or not named)) or (same_brand and same_kind):
                near.append(((-shared, item.discontinued, -score, -precision, item.id), item))
        return self._distinct([item for _, item in sorted(near, key=lambda x: x[0])])[:3]

    def _brand_only(self, words: list[str]) -> str | None:
        rest = [w for w in words if w not in GENERIC - ACTIVE_WORDS]
        for name in sorted({i.brand for i in self.items.values()}):
            tokens = [t for t in _tokens(name) if t != "the"]
            if rest and all(any(self._similar(w, t) for t in tokens) for w in rest):
                return name
        return None

    def versions(self, product_id: int) -> list[int]:
        """Все записи того же товара с РАЗНЫМИ составами: сначала выпускаемые."""
        item = self.items[product_id]
        key = product_key(item.brand, item.name)
        same = sorted((i for i in self.items.values() if product_key(i.brand, i.name) == key),
                      key=lambda i: (i.discontinued, i.id))
        unique: dict = {}
        for i in same:
            unique.setdefault(i.composition, i.id)
        return list(unique.values())

    def _distinct(self, items: list[Item]) -> list[int]:
        unique: dict = {}
        for i in items:
            unique.setdefault(product_key(i.brand, i.name), i.id)
        return list(unique.values())

    # ------------------------------------------------------------ названия в тексте
    def _is_ingredient(self, words: list[str]) -> bool:
        start = " ".join(words) + " "
        return any((key + " ").startswith(start) for item in self.items.values() for key in item.composition)

    def mentions(self, question: str) -> list[Match]:
        """Названия товаров внутри вопроса."""
        text = clean_text(question).lower().replace("ё", "е")
        found: list[tuple[int, int, str, bool]] = []  # (начало, конец, латиницей, это «сильное» слово)
        taken: list[tuple[int, int]] = []
        for rx, brand in BRANDS_RU:
            for m in re.finditer(r"(?<![а-я])(?:" + rx + r")(?![а-я])", text):
                found.append((m.start(), m.end(), brand, True))
                taken.append(m.span())
        for m in TOKEN.finditer(text):
            if any(a <= m.start() < b for a, b in taken):
                continue
            word = m.group()
            if not re.match(r"[а-я]", word):
                if word not in ("vs", "or"):
                    found.append((m.start(), m.end(), word, not word[0].isdigit()))
                continue
            for rx, latin in WORDS_RU:
                if re.fullmatch(rx, word):
                    found.append((m.start(), m.end(), latin, False))
        found.sort()
        runs: list[list[tuple[int, int, str, bool]]] = []
        for token in found:
            gap = text[runs[-1][-1][1]:token[0]] if runs else None
            if gap is not None and not BREAK.search(gap) and not re.search(r"[а-яa-z]", gap):
                runs[-1].append(token)
            else:
                runs.append([token])
        out = []
        brands = {t for i in self.items.values() for t in _tokens(i.brand) if t not in GENERIC}
        for run in runs:
            strong = [t for t in run if t[3]]
            if not strong:
                continue
            # русские слова по краям без латинского соседа названием не считаются («крем» перед брендом считается)
            words = " ".join(t[2] for t in run)
            tokens = _tokens(words)
            named_brand = any(self._similar(w, b) for w in tokens for b in brands if w not in GENERIC)
            distinct = [w for w in tokens if w not in GENERIC and not w[0].isdigit()]
            # «состав bamboo panthenol», «barrier cream»: хватит и одного приметного слова,
            # если это не название ингредиента, а такой товар в базе есть
            asks = ASK_COMPOSITION.search(text) or any(w in TYPE_WORDS for w in tokens) and not PICKING.search(text)
            loose = bool(asks) and len(tokens) >= 2 and not self._is_ingredient(tokens)
            if not distinct or not (named_brand or len(distinct) >= 2 or len(tokens) >= 3 or loose):
                continue
            # «есть ли в этом креме centella asiatica»: латиницей назван ингредиент, а не товар
            latin = _tokens(" ".join(t[2] for t in strong))
            if not named_brand and run[0][3] is False and len(latin) >= 2 and self._is_ingredient(latin):
                continue
            category = next((c for c, w in (("cleanser", "cleanser"), ("serum", "serum"), ("toner", "toner"),
                                            ("sunscreen", "sunscreen"), ("mask", "mask")) if w in tokens), None)
            match = self.find(words, category)
            if match.status == "none" and not (named_brand or len(tokens) >= 3):
                continue
            match.span = (run[0][0], run[-1][1])
            match.query = question[match.span[0]:match.span[1]]
            out.append(match)
        return out


def details(conn, product_id: int) -> dict | None:
    """Карточка и ПОЛНЫЙ состав в порядке этикетки, включая неразмеченные ингредиенты."""
    with conn.cursor() as cur:
        cur.execute("""SELECT p.id, COALESCE(b.name, ''), p.name, p.category, p.source_url, p.price,
                              p.currency, p.spf, p.inci_status
                       FROM products p LEFT JOIN brands b ON b.id = p.brand_id WHERE p.id = %s""", (product_id,))
        row = cur.fetchone()
        if row is None:
            conn.commit()
            return None
        product = dict(zip(("id", "brand", "name", "category", "link", "price", "currency", "spf", "status"), row))
        cur.execute("""SELECT pi.position, i.inci_name, pi.display_name
                       FROM product_ingredients pi JOIN ingredients i ON i.id = pi.ingredient_id
                       WHERE pi.product_id = %s ORDER BY pi.position""", (product_id,))
        product["composition"] = cur.fetchall()
    conn.commit()
    if product["price"] is not None:
        product["price"] = float(product["price"])
    product["full"] = full_name(product["brand"], product["name"])
    product["inci"] = [clean_text(shown or inci).strip().strip("*†‡ ")
                       for _, inci, shown in product["composition"]]
    return product
