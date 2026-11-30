"""Из чего состоит ответ: блоки для страницы, формулировки и справочные тексты.

Ответы о товарах и составах пишет код по данным из базы: небольшая локальная модель
путает составы, поэтому фактов о средствах она не формулирует.
"""
import re

from app import analysis, skin

CATEGORY = {"cleanser": "очищающее средство", "toner": "тоник", "serum": "сыворотка", "moisturizer": "крем",
            "sunscreen": "солнцезащитное средство", "mask": "маска или пилинг", "other": "средство"}
PLURAL = {"cleanser": "очищающие средства", "toner": "тоники", "serum": "сыворотки", "moisturizer": "кремы",
          "sunscreen": "солнцезащитные средства", "mask": "маски и пилинги", "other": "средства", None: "средства"}
SKIN_FOR = {"oily": "жирной", "dry": "сухой", "combination": "комбинированной", "normal": "нормальной",
            "sensitive": "чувствительной"}
CONCERN_FOR = {"acne": "при акне", "pores": "для кожи с расширенными порами", "pigmentation": "против пигментации",
               "aging": "против возрастных изменений", "redness": "при покраснениях",
               "dehydration": "при обезвоженности", "barrier": "для восстановления барьера"}
WITHOUT = {"oil": "масел", "essential_oil": "эфирных масел", "fragrance": "отдушек",
           "alcohol_denat": "денатурированного спирта", "silicone": "силиконов", "sulfate": "сульфатов",
           "acid": "кислот-эксфолиантов", "retinoid": "ретиноидов", "aha": "AHA-кислот", "bha": "BHA-кислот",
           "pha": "PHA-кислот", "vitamins": "витаминов", "antioxidant": "антиоксидантов", "vitamin_c": "витамина C",
           "vitamin_e": "витамина E", "peptide": "пептидов", "ceramide": "церамидов",
           "hyaluronic": "гиалуроновой кислоты", "centella": "центеллы"}
STRICT = {"comedogenic": "без компонентов из списков комедогенных", "exfoliant": "без отшелушивающих кислот",
          "retinoid": "без ретиноидов"}


# ---------------------------------------------------------------- блоки
def block(kind: str, **fields) -> dict:
    return {"type": "block", "block": {"kind": kind, **fields}}


def text(value: str) -> dict:
    return block("text", text=value)


def note(value: str) -> dict:
    return block("note", text=value)


def title(value: str, sub: str = "") -> dict:
    return block("title", text=value, sub=sub)


def bullets(heading: str, items: list[str]) -> dict:
    return block("list", title=heading, items=items)


def choices(heading: str, options: list[tuple[str, str]]) -> dict:
    """options: (надпись на кнопке, что отправить)."""
    return block("choices", title=heading, options=[{"label": a, "send": b} for a, b in options])


def sentence(value: str) -> str:
    return value[:1].upper() + value[1:]


# ---------------------------------------------------------------- карточка средства
def usage(category: str | None, codes: set[str]) -> str:
    base = {"cleanser": "Утром и вечером, затем смыть водой.",
            "toner": "После умывания, перед сывороткой и кремом.",
            "serum": "После умывания (и тоника), перед кремом.",
            "moisturizer": "После сыворотки; утром поверх наносите SPF.",
            "sunscreen": "Утром последним слоем; на улице обновляйте каждые 2 часа.",
            "mask": "1–2 раза в неделю, по инструкции на упаковке."}.get(category, "")
    if category == "cleanser":  # смывается: правила для несмываемых активов не нужны
        return base
    if "retinoid" in codes:
        return (base + " Ретиноид — вечером, начиная с 2–3 раз в неделю; утром SPF 30+.").strip()
    if codes & {"aha", "bha", "pha"}:
        return (base + " С кислотами начните с 2–3 раз в неделю и не наносите в один вечер с ретиноидом.").strip()
    return base


def card(product: dict, fit: dict | None = None, matched: dict | None = None, extra_why: list[str] = ()) -> dict:
    """Что показываем о средстве: название, почему подходит, ключевые ингредиенты, что учесть, как применять."""
    found = analysis.sections(product)
    key = [c.name for k in ("actives", "uv", "hydrating", "repair", "soothing") for c in found[k] if not c.trace]
    key = list(dict.fromkeys(key))[:6]
    why = [f"Есть {label}: " + ", ".join(names) for label, names in (matched or {}).items()]
    why += [sentence(x) for x in (fit or {}).get("plus", [])[:3 - min(len(why), 2)]]
    why += list(extra_why)
    consider = [sentence(x) for x in (fit or {}).get("minus", [])[:2]]
    irritants = [c.name for c in found["irritants"]]
    if irritants and not any(n in " ".join(consider) for n in irritants):
        consider.append("Возможные раздражители: " + ", ".join(irritants[:3]))
    codes = {c.code for c in analysis.actives(found)}
    price = product.get("price")
    return {"id": product["id"], "brand": product["brand"], "name": product["name"], "full": product["full"],
            "category": product["category"], "label": CATEGORY.get(product["category"], "средство"),
            "why": why[:3], "key": key, "consider": consider[:3], "usage": usage(product["category"], codes),
            "price": None if price is None else f"{price:g} {product.get('currency') or ''}".strip(),
            "link": product.get("link")}


# ---------------------------------------------------------------- справочные ответы
FAQ: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (r"вылеч|излеч|исцел|гарантир", "Чего уход не обещает",
     ("Не могу этого обещать: косметика не лечит заболевания кожи и не даёт гарантий.",
      "При выраженном, болезненном или долго не проходящем акне обратитесь к дерматологу.",
      "Могу подобрать средства с компонентами, которые помогают при высыпаниях.")),
    (r"(?:беремен|кормл|грудн|лактац)", "Беременность и кормление",
     ("Ретиноиды (ретинол, ретиналь, третиноин, адапален) в это время обычно не рекомендуют.",
      "Остальные активы, особенно салициловую кислоту в высоких дозах, согласуйте с врачом.",
      "Обычная основа ухода: мягкое очищение, увлажнение и SPF.")),
    (r"(?:порядок|последовательност|в каком порядке|что (?:сначала|раньше)|слои)", "Порядок нанесения",
     ("Утром: очищение, тоник по желанию, сыворотка, крем, SPF.",
      "Вечером: очищение (макияж и SPF смываются тщательно), тоник, сыворотка или актив, крем.",
      "Общее правило: от жидких текстур к плотным, SPF всегда последним.")),
    (r"(?:шелуш|сух|стянут)[а-яё]*.*(?:зим|мороз|холод|отоплен)|(?:зим|мороз|холод|отоплен)[а-яё]*.*(?:шелуш|сух|стянут)",
     "Почему зимой кожа сохнет",
     ("Холодный воздух и отопление снижают влажность: кожа быстрее теряет воду, а барьер ослабевает.",
      "Помогают умывание тёплой, не горячей водой, увлажняющее средство на влажную кожу и крем с церамидами.",
      "Кислоты и ретиноиды на это время стоит использовать реже, SPF оставить.",
      "Если есть зуд, трещины или шелушение не проходит, покажитесь дерматологу.")),
    (r"(?:барьер|перешелуш|переотшелуш|пережгл|жж[её]т|щиплет|раздраж[её]нн)", "Если кожа раздражена",
     ("Признаки повреждённого барьера: жжение, стянутость, покраснение, шелушение.",
      "На время уберите кислоты, ретиноиды и скрабы; оставьте мягкое очищение, крем с церамидами или "
      "успокаивающими компонентами и SPF.",
      "Активы возвращайте по одному, когда кожа успокоится. Если не проходит, покажитесь дерматологу.")),
    (r"обезвож.*сух|сух.*обезвож|отлича.*(?:обезвож|сух)", "Обезвоженная и сухая кожа",
     ("Сухая — это тип кожи: ей постоянно не хватает липидов.",
      "Обезвоженность — состояние: не хватает воды; бывает и у жирной кожи.",
      "Обезвоженной помогают увлажняющие компоненты и бережное очищение, сухой — ещё и плотный крем с липидами.")),
    (r"(?<![a-zа-яё])(?:spf|спф)|санскрин|солнцезащит", "Солнцезащита",
     ("Используйте SPF 30 и выше каждое утро, особенно при ретиноидах и кислотах.",
      "Наносите щедро, последним слоем; на улице обновляйте каждые 2 часа.")),
    (r"ретино|третиноин|адапален|ретинал", "Как вводить ретиноид",
     ("Наносите вечером на сухую кожу, небольшое количество (с горошину на всё лицо).",
      "Начните с 2–3 вечеров в неделю и увеличивайте по переносимости; сверху увлажняющий крем.",
      "Утром обязателен SPF. При беременности не используют.")),
    (r"кислот|пилинг|отшелуш|aha|bha|pha|салицил|гликол|молочн|миндальн", "Кислоты в уходе",
     ("Начните с 2–3 раз в неделю, лучше вечером, на сухую кожу.",
      "Не сочетайте несколько кислотных средств и ретиноид в один вечер.",
      "Утром SPF. Жжение и шелушение — повод сделать паузу.")),
    (r"витамин[а-яё]* ?[cс](?![а-яё])|аскорбин|vitamin c", "Витамин C",
     ("Удобно наносить утром после очищения, затем крем и SPF.",
      "Если щиплет, начните через день; потемневшую сыворотку лучше заменить.")),
    (r"ниацинамид|никотинамид", "Ниацинамид",
     ("Можно утром и вечером, обычно хорошо сочетается с другими активами.",
      "Если кожа краснеет, выберите средство с меньшим количеством или используйте реже.")),
)


def faq(question: str) -> list[dict] | None:
    for pattern, heading, lines in FAQ:
        if re.search(pattern, question.lower()):
            return [bullets(heading, list(lines))]
    return None


def skin_words(skin_types: list[str], concerns: list[str]) -> str:
    """«для жирной чувствительной кожи, при акне»."""
    parts = []
    if skin_types:
        parts.append("для " + " ".join(SKIN_FOR[s] for s in skin_types) + " кожи")
    parts += [CONCERN_FOR[c] for c in concerns]
    return ", ".join(parts)


def labels(rules: skin.Rules) -> str:
    return ", ".join(rules.labels)


# ---------------------------------------------------------------- тот же ответ простым текстом
def to_text(events: list[dict]) -> str:
    """Для терминала, истории и тестов."""
    out: list[str] = []
    for event in events:
        if event["type"] == "error":
            out.append(event["message"])
        elif event["type"] == "products":
            for n, p in enumerate(event["items"], 1):
                lines = [f"{n}. {p['full']} ({p['label']})"]
                lines += [f"   + {x}" for x in p["why"]]
                if p["key"]:
                    lines.append("   Ключевые ингредиенты: " + ", ".join(p["key"]))
                lines += [f"   ! {x}" for x in p["consider"]]
                if p["usage"]:
                    lines.append("   Как применять: " + p["usage"])
                if p["price"]:
                    lines.append("   Цена: " + p["price"])
                out.append("\n".join(lines))
        elif event["type"] == "block":
            b = event["block"]
            if b["kind"] in ("text", "note"):
                out.append(b["text"])
            elif b["kind"] == "title":
                out.append(b["text"] + (f" — {b['sub']}" if b["sub"] else ""))
            elif b["kind"] == "list":
                out.append("\n".join([b["title"] + ":", *(f"• {x}" for x in b["items"])]))
            elif b["kind"] == "composition":
                out.append(f"Полный состав ({len(b['ingredients'])}): " + ", ".join(b["ingredients"]))
            elif b["kind"] == "verdict":
                out.append(f"{b['title']}\n{b['text']}")
            elif b["kind"] == "table":
                lines = [" | ".join(["", *b["columns"]])]
                lines += [" | ".join([label, *cells]) for label, cells in b["rows"]]
                out.append("\n".join(lines))
            elif b["kind"] == "routine":
                for slot in b["slots"]:
                    lines = [slot["title"] + ":"]
                    for n, s in enumerate(slot["steps"], 1):
                        lines.append(f"{n}. {s['step']}: {s['name']}" + (f" — {s['why']}" if s.get("why") else ""))
                    out.append("\n".join(lines))
            elif b["kind"] == "choices":
                out.append("\n".join([b["title"], *(f"{n}) {o['label']}" for n, o in enumerate(b["options"], 1))]))
    return "\n\n".join(x for x in out if x.strip())
