"""Поиск названий ингредиентов в тексте по словарю из БД (русские названия + INCI).

Нужен страховке (app/guard.py): что клиент назвал сам и не упомянула ли модель в ответе
то, чего нет в данных. Совпадение по началу слова: «ниацинамидом», «пантенола» находятся.
"""
import re
from dataclasses import dataclass

TOKEN = re.compile(r"[a-zа-яё0-9]+")


@dataclass
class Mention:
    term: str
    ids: set[int]
    start: int
    length: int = 1


def tokenize(text: str) -> list[tuple[str, int]]:
    return [(m.group(), m.start()) for m in TOKEN.finditer(text.lower())]


def word_match(token: str, word: str) -> bool:
    if token == word:
        return True
    return len(word) >= 4 and token.startswith(word[: max(4, len(word) - 2)])


def load_lexicon(cur, only_active: bool = False) -> list[tuple[str, list[str], int]]:
    """(фраза, слова фразы, id ингредиента)."""
    if only_active:
        cur.execute("""SELECT a.alias_norm, a.ingredient_id FROM ingredient_aliases a
                       JOIN ingredient_tags t ON t.ingredient_id = a.ingredient_id AND t.is_active
                       UNION
                       SELECT i.name_norm, i.id FROM ingredients i
                       JOIN ingredient_tags t ON t.ingredient_id = i.id AND t.is_active""")
    else:
        cur.execute("""SELECT alias_norm, ingredient_id FROM ingredient_aliases
                       UNION SELECT name_norm, id FROM ingredients""")
    out = []
    for phrase, ing_id in cur.fetchall():
        words = [t for t, _ in tokenize(phrase)]
        if words:
            out.append((phrase, words, ing_id))
    return out


def find_mentions(text: str, lexicon: list[tuple[str, list[str], int]]) -> list[Mention]:
    tokens = tokenize(text)
    heads = {t[:4] for t, _ in tokens}  # быстрый отсев фраз, которых в тексте точно нет
    hits: dict[tuple[int, str], Mention] = {}
    for phrase, words, ing_id in lexicon:
        if words[0][:4] not in heads:
            continue
        n = len(words)
        for i in range(len(tokens) - n + 1):
            if all(word_match(tokens[i + k][0], words[k]) for k in range(n)):
                key = (i, phrase)
                if key in hits:
                    hits[key].ids.add(ing_id)
                else:
                    hits[key] = Mention(phrase, {ing_id}, tokens[i][1], n)
    # длинные фразы вытесняют короткие на тех же словах
    chosen: list[Mention] = []
    covered: set[int] = set()
    for (i, _), m in sorted(hits.items(), key=lambda kv: (-kv[1].length, kv[0][0])):
        span = set(range(i, i + m.length))
        if span & covered:
            continue
        covered |= span
        chosen.append(m)
    return sorted(chosen, key=lambda m: m.start)
