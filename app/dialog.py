"""Память одного диалога: что обсуждаем и какие условия действуют.

Состояние хранит страница и присылает с каждым вопросом, сервер его только проверяет.
«Новый диалог» — это отсутствие состояния. Модель сюда напрямую не пишет: только через проверенный план.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import skin
from app.search import Category, Component, Concern, Group, SkinType, Strict

BASE_SKIN = ("oily", "dry", "combination", "normal")


class Part(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Constraints(Part):
    """Условия подбора: действуют, пока клиент уточняет тот же запрос."""
    category: Category | None = None
    categories: list[Category] = Field(default_factory=list, max_length=6)  # «крем и сыворотку»
    concerns: list[Concern] = Field(default_factory=list, max_length=10)
    avoid_groups: list[Group] = Field(default_factory=list, max_length=30)
    avoid_ingredients: list[str] = Field(default_factory=list, max_length=20)
    strict: list[Strict] = Field(default_factory=list, max_length=5)
    allow_groups: list[Group] = Field(default_factory=list, max_length=10)
    want: list[str] = Field(default_factory=list, max_length=10)
    want_groups: list[Component] = Field(default_factory=list, max_length=10)
    any_of: bool = False
    max_price: float | None = Field(None, gt=0)


class RoutineItem(Part):
    """Средство или актив из нынешнего ухода клиента."""
    name: str = Field(max_length=300)
    product_id: int | None = None
    substance: str | None = Field(None, max_length=60)
    category: str | None = Field(None, max_length=20)
    when: Literal["am", "pm"] | None = None


class Step(Part):
    """Шаг составленного ухода: его можно заменить, не пересоздавая остальные."""
    when: Literal["am", "pm"]
    title: str = Field(max_length=40)
    category: Category
    id: int | None = None
    why: str = Field("", max_length=600)
    alternatives: list[str] = Field(default_factory=list, max_length=2)  # что ещё подходит на этот шаг


class Built(Part):
    """Уход, который составил бот."""
    constraints: Constraints = Field(default_factory=Constraints)
    steps: list[Step] = Field(default_factory=list, max_length=10)
    replaced: list[int] = Field(default_factory=list, max_length=200)  # что уже заменяли: не возвращать


class Analog(Part):
    """Для какого средства ищем аналоги и с какими пожеланиями."""
    source: int
    constraints: Constraints = Field(default_factory=Constraints)


HISTORY_SETS, HISTORY_IDS = 12, 500


class Pending(Part):
    """Ждём ответ клиента: выбор товара или недостающие данные."""
    kind: Literal["choice", "need"]
    question: str = Field(max_length=2000)            # исходный вопрос
    intent: str = Field(max_length=40)
    mention: str = Field("", max_length=300)          # что именно уточняем
    options: list[int] = Field(default_factory=list, max_length=12)
    picks: dict[str, int] = Field(default_factory=dict)  # уже выбранное в этом вопросе
    plan: dict | None = None                           # оставшиеся операции: после ответа модель не нужна


class State(Part):
    product_id: int | None = None                      # средство, о котором идёт речь
    listed_ids: list[int] = Field(default_factory=list, max_length=60)       # «первый», «второе»
    recommended_ids: list[int] = Field(default_factory=list, max_length=60)  # последняя выдача
    shown: dict[str, list[int]] = Field(default_factory=dict)  # всё показанное по каждому набору условий
    built: Built | None = None
    analog: Analog | None = None
    compare_ids: list[int] = Field(default_factory=list, max_length=5)
    substances: list[str] = Field(default_factory=list, max_length=6)        # о каких веществах говорили
    skin_types: list[SkinType] = Field(default_factory=list, max_length=3)
    form_skin: str | None = Field(None, max_length=20)  # что было выбрано в форме
    pregnant: bool = False
    lasting_groups: list[Group] = Field(default_factory=list, max_length=30)  # «у меня аллергия на…»
    lasting_ingredients: list[str] = Field(default_factory=list, max_length=20)
    search: Constraints = Field(default_factory=Constraints)
    routine: list[RoutineItem] = Field(default_factory=list, max_length=12)
    last_intent: str | None = Field(None, max_length=40)
    pending: Pending | None = None
    recent: list[str] = Field(default_factory=list, max_length=3)  # прошлые вопросы: контекст для модели

    def set_skin(self, said: list[str]) -> None:
        """Новый тип кожи заменяет прежний; чувствительность сочетается с любым типом."""
        base = [s for s in said if s in BASE_SKIN]
        sensitive = "sensitive" in said or "sensitive" in self.skin_types and not base
        base = base[-1:] or [s for s in self.skin_types if s in BASE_SKIN]
        if "sensitive" in self.skin_types and "sensitive" not in said:
            sensitive = True
        self.skin_types = [*base, *(["sensitive"] if sensitive else [])]

    def show(self, ids: list[int]) -> None:
        self.listed_ids = list(ids)[:60]

    def remember_shown(self, key: str, ids: list[int]) -> None:
        old = self.shown.pop(key, [])  # свежий набор условий — в конец: вытесняются самые давние
        self.shown[key] = list(dict.fromkeys([*old, *ids]))[-HISTORY_IDS:]
        for stale in list(self.shown)[:-HISTORY_SETS]:
            del self.shown[stale]


def load(raw) -> State | None:
    """Испорченное или чужое состояние просто отбрасываем."""
    if not raw:
        return None
    try:
        return State.model_validate(raw)
    except ValidationError:
        return None


def chips(state: State) -> list[str]:
    """Что учитывается сейчас — коротко и по-человечески, для строки над полем ввода."""
    out = [skin.SKIN[s].label for s in state.skin_types]
    out += [skin.CONCERNS[c].label for c in state.search.concerns]
    if state.pregnant:
        out.append("беременность")
    return out
