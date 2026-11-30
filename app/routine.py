"""Расписание ухода по дням: детерминированные правила, без языковой модели.

Одни и те же входные данные дают один и тот же план. Правила (частота групп, совместимость)
приходят из базы (таблицы active_group_rules и compat_rules), здесь только алгоритм:
  1. базовые средства — каждый день в своём слоте;
  2. активы по приоритету: программа -> цель профиля -> сила актива;
  3. актив ставится, если прошло min_gap дней и за 7 дней не больше max_per_week применений,
     и в этот день нет запрещённого сочетания; иначе он ждёт следующего дня;
  4. день отмеченной реакции и следующий за ним — без активов;
  5. внутри утра и вечера — порядок нанесения: очищение, маска, тоник, сыворотка, крем, SPF.
К каждому решению пишется причина: из неё строится подсказка в карточке дня.
"""
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

ORDER = {"cleanser": 1, "mask": 2, "toner": 3, "serum": 4, "other": 5, "moisturizer": 6, "sunscreen": 7}
_TEXTURE = ((r"water|tonic|toner|essence|liquid|mist|drops", 1), (r"gel|fluid|serum|booster|ampoule", 2),
            (r"lotion|emulsion|milk", 3), (r"balm|butter|rich|ointment", 5), (r"cream", 4))
# какие группы активов работают на цель профиля
CONCERN_GROUPS = {"acne": ("acid", "retinoid"), "pores": ("acid",), "pigmentation": ("vit_c", "acid"),
                  "aging": ("retinoid", "vit_c")}
ALARM = ("redness", "burning", "peeling")   # симптомы, после которых день и следующий — без активов
STAGES = ("cleanser", "toner", "moisturizer", "sunscreen")
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def texture(name: str) -> int:
    """От жидкого к плотному: внутри одного шага первым наносится более жидкое."""
    low = name.lower()
    return next((rank for rx, rank in _TEXTURE if re.search(rx, low)), 3)


@dataclass(frozen=True)
class Item:
    id: int
    category: str | None
    name: str
    group: str            # retinoid | acid | exfoliant | vit_c | mask | base
    slot: str             # am | pm | both
    min_gap: int          # минимум дней между применениями (1 — можно каждый день)
    max_per_week: int     # не больше применений за любые 7 дней подряд
    strength: int = 0
    paused_until: date | None = None
    extra: tuple[str, ...] = ()   # остальные значимые активы (средство с ретинолом и кислотой — оба)

    @property
    def groups(self) -> tuple[str, ...]:
        return (self.group, *(g for g in self.extra if g != self.group))

    @property
    def stage(self) -> str | None:
        """Этап, который в одном слоте дважды не нужен: два умывания, два крема, два SPF."""
        return self.category if self.category in STAGES and self.group == "base" else None

    @property
    def daily(self) -> bool:
        return self.min_gap <= 1 and self.max_per_week >= 7

    @property
    def active(self) -> bool:
        return self.group != "base"

    def paused(self, day: date) -> bool:
        return self.paused_until is not None and day <= self.paused_until

    def slots(self) -> tuple[str, ...]:
        if self.category == "sunscreen":
            return ("am",)
        return ("am", "pm") if self.slot == "both" else (self.slot,)


@dataclass(frozen=True)
class Rule:
    a: str
    b: str
    scope: str     # slot | day
    severity: str  # block | warn
    message: str

    def between(self, x: str, y: str) -> bool:
        return {x, y} == {self.a, self.b} and (self.a != self.b or x == y)

    def hits(self, a: "Item", b: "Item") -> bool:
        """Правило касается пары средств, если касается любой пары их активов."""
        return any(self.between(x, y) for x in a.groups for y in b.groups if x != "base" and y != "base")


@dataclass(frozen=True)
class Program:
    name: str
    group: str | None
    phases: tuple
    started: date

    @property
    def end(self) -> date:
        return self.started + timedelta(weeks=sum(p["weeks"] for p in self.phases)) - timedelta(days=1)

    def phase(self, day: date) -> tuple[int, dict] | None:
        """(номер недели с 1, фаза) или None вне программы."""
        if not self.started <= day <= self.end:
            return None
        week = (day - self.started).days // 7
        passed = 0
        for phase in self.phases:
            if week < passed + phase["weeks"]:
                return week + 1, phase
            passed += phase["weeks"]
        return None


@dataclass
class Step:
    day: date
    slot: str
    item: int
    position: int = 0
    reason: str = "daily"
    params: dict = field(default_factory=dict)
    source: str = "auto"
    paused: bool = False


def _priority(item: Item, program: Program | None, concerns) -> tuple:
    wanted = {g for c in concerns for g in CONCERN_GROUPS.get(c, ())}
    return (not (program and program.group == item.group), item.group not in wanted, -item.strength, item.id)


def blocking(rules: list[Rule], item: Item, slots: tuple, placed: list[tuple[Item, tuple]]) -> tuple[Item, Rule] | None:
    for other, other_slots in placed:
        if other.id == item.id:
            continue
        for rule in rules:
            if rule.severity == "block" and rule.hits(item, other) \
                    and (rule.scope == "day" or set(slots) & set(other_slots)):
                return other, rule
    return None


def build(items: list[Item], rules: list[Rule], start: date, end: date,
          history: dict[int, list[date]] | None = None, rest: set[date] = frozenset(),
          program: Program | None = None, pins: list[Step] = (), concerns=()) -> tuple[list[Step], dict]:
    """План на дни start..end. history: даты применений до start. pins: шаги, которые уже стоят
    (перенесены вручную или отмечены): их алгоритм не двигает. Возвращает (шаги, пояснения по дням)."""
    uses = {i.id: sorted(d for d in (history or {}).get(i.id, []) if d < start) for i in items}
    by_id = {i.id: i for i in items}
    pinned: dict[date, list[Step]] = {}
    for pin in pins:
        if start <= pin.day <= end and pin.item in by_id:
            pinned.setdefault(pin.day, []).append(pin)
    ahead = {i.id: sorted({p.day for p in pins if p.item == i.id}) for i in items}
    order = sorted(items, key=lambda i: _priority(i, program, concerns))
    steps: list[Step] = []
    notes: dict[date, list[dict]] = {}
    day = start
    while day <= end:
        today: list[Step] = []
        placed: list[tuple[Item, tuple]] = []   # активы этого дня
        for pin in sorted(pinned.get(day, []), key=lambda p: (p.slot, p.item)):
            today.append(pin)
            if day not in uses[pin.item]:
                uses[pin.item].append(day)
            if by_id[pin.item].active:
                placed.append((by_id[pin.item], (pin.slot,)))
        stage = program.phase(day) if program else None
        paused_groups = set(stage[1].get("pause", ())) if stage else set()
        resting = day in rest
        if resting:
            notes.setdefault(day, []).append({"code": "rest"})
        for item in order:
            taken = {s.slot for s in today if s.item == item.id}
            if taken:   # отмечено или перенесено в один слот: в другом слоте этого дня — как обычно
                if item.daily and not item.paused(day):
                    today += [Step(day, slot, item.id) for slot in item.slots() if slot not in taken]
                continue
            if item.active and resting:
                continue
            if paused_groups & set(item.groups):
                notes.setdefault(day, []).append({"code": "program_pause", "program": program.name, "item": item.id})
                continue
            gap, per_week, reason, params = item.min_gap, item.max_per_week, "daily", {}
            if stage and program.group == item.group and "max_per_week" in stage[1]:
                gap, per_week = stage[1]["min_gap_days"], stage[1]["max_per_week"]
                reason, params = "program", {"program": program.name, "week": stage[0], "per_week": per_week}
            elif not item.daily:
                reason = "active"
            past = uses[item.id]
            last = past[-1] if past else None
            if last is not None and (day - last).days < gap:
                continue
            if sum(1 for d in past if (day - d).days < 7) >= per_week:
                continue
            following = next((d for d in ahead[item.id] if d > day), None)
            if following is not None and (following - day).days < gap:
                continue
            slots = item.slots()
            if item.stage:   # этап уже занят другим средством: второе такое же не ставим
                twins = [s for s in today if by_id[s.item].stage == item.stage and s.slot in slots]
                if twins:
                    taken = {s.slot for s in twins}
                    notes.setdefault(day, []).append({"code": "duplicate", "item": item.id, "other": twins[0].item})
                    slots = tuple(x for x in slots if x not in taken)
                    if not slots:
                        continue
            if item.active:
                hit = blocking(rules, item, slots, placed)
                if hit:
                    notes.setdefault(day, []).append({"code": "shifted", "item": item.id, "other": hit[0].id,
                                                      "message": hit[1].message})
                    continue
            if reason == "active":
                params = {"gap": gap, "per_week": per_week, "after": last.isoformat() if last else None}
            paused = item.paused(day)
            if paused:
                reason, params = "paused", {"until": item.paused_until.isoformat()}
            today += [Step(day, slot, item.id, reason=reason, params=params,
                           source="program" if reason == "program" else "auto", paused=paused) for slot in slots]
            past.append(day)
            if item.active and not paused:
                placed.append((item, slots))
        for slot in ("am", "pm"):
            ordered = sorted((s for s in today if s.slot == slot),
                             key=lambda s: (ORDER.get(by_id[s.item].category or "other", 5),
                                            texture(by_id[s.item].name), s.item))
            for n, step in enumerate(ordered, 1):
                step.position = n
            steps += ordered
        day += timedelta(days=1)
    return steps, notes


def problems(day: date, entries: list[tuple[Item, str]], rules: list[Rule],
             uses: dict[int, list[date]]) -> dict[int, str]:
    """Что не так в дне, собранном вручную: запрещённые и нежелательные сочетания, слишком рано."""
    out: dict[int, str] = {}
    actives = [(i, s) for i, s in entries if i.active and not i.paused(day)]
    for n, (item, slot) in enumerate(actives):
        for other, other_slot in actives[n + 1:]:
            if other.id == item.id:
                continue
            for rule in rules:
                if rule.hits(item, other) and (rule.scope == "day" or slot == other_slot):
                    text = rule.message[:1].upper() + rule.message[1:] + "."
                    out.setdefault(item.id, text)
                    out.setdefault(other.id, text)
    stages: dict[tuple[str, str], Item] = {}
    for item, slot in entries:
        if item.stage and not item.paused(day):
            first = stages.setdefault((item.stage, slot), item)
            if first.id != item.id and item.id not in out:
                out[item.id] = f"Повтор этапа: {first.name} уже стоит в этом слоте."
    for item, _ in actives:
        before = [d for d in uses.get(item.id, []) if d < day]
        if before and (day - before[-1]).days < item.min_gap and item.id not in out:
            out[item.id] = (f"Рано: с прошлого раза прошло {(day - before[-1]).days} дн., "
                            f"а нужно не меньше {item.min_gap}.")
    return out


def moves(old: list[Step], new: list[Step], items: dict[int, Item]) -> list[dict]:
    """Что поменялось в расписании активов: для превью перестройки."""
    out = []
    for item_id in sorted({s.item for s in [*old, *new]}):
        item = items.get(item_id)
        if item is None or item.daily:
            continue
        before = sorted({s.day for s in old if s.item == item_id})
        after = sorted({s.day for s in new if s.item == item_id})
        if before != after:
            out.append({"item": item_id, "before": before, "after": after})
    return out


def short_date(day: date) -> str:
    return f"{WEEKDAYS[day.weekday()]} {day.day}"
