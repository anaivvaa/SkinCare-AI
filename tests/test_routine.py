"""Расписание ухода: чистая функция, без базы."""
from datetime import date, timedelta

from app.routine import Item, Program, Rule, Step, build, moves, problems

START = date(2026, 11, 30)   # понедельник
RULES = [Rule("acid", "retinoid", "day", "block", "кислоты и ретиноид — в разные дни"),
         Rule("acid", "acid", "day", "block", "две кислоты в один день"),
         Rule("vit_c", "acid", "slot", "warn", "витамин C и кислоты лучше разнести")]
CLEANSER = Item(1, "cleanser", "Gel Cleanser", "base", "both", 1, 7)
CREAM = Item(2, "moisturizer", "Barrier Cream", "base", "both", 1, 7)
SPF = Item(3, "sunscreen", "Sun Fluid SPF 50", "base", "both", 1, 7)
SERUM = Item(4, "serum", "Niacinamide Serum", "base", "both", 1, 7)
RETINOL = Item(5, "serum", "Retinol Serum", "retinoid", "pm", 3, 2, strength=5)
AHA = Item(6, "toner", "Glycolic Toner", "acid", "pm", 3, 2, strength=4)
BHA = Item(7, "toner", "BHA Liquid", "acid", "pm", 3, 2, strength=4)


def days_of(steps, item_id):
    return sorted({s.day for s in steps if s.item == item_id and not s.paused})


def plan(items, days=28, **kw):
    return build(items, RULES, START, START + timedelta(days=days - 1), **kw)


def test_base_every_day_in_application_order():
    steps, _ = plan([SPF, CREAM, SERUM, CLEANSER], days=7)
    for n in range(7):
        day = START + timedelta(days=n)
        am = [s.item for s in sorted((s for s in steps if s.day == day and s.slot == "am"), key=lambda s: s.position)]
        pm = [s.item for s in sorted((s for s in steps if s.day == day and s.slot == "pm"), key=lambda s: s.position)]
        assert am == [1, 4, 2, 3]
        assert pm == [1, 4, 2]          # SPF только утром


def test_interval_and_weekly_limit():
    steps, _ = plan([RETINOL])
    used = days_of(steps, 5)
    assert used[0] == START
    assert all((b - a).days >= 3 for a, b in zip(used, used[1:]))
    assert all(sum(1 for d in used if 0 <= (day - d).days < 7) <= 2 for day in used)


def test_acid_and_retinoid_never_share_a_day_and_acids_never_meet():
    steps, notes = plan([RETINOL, AHA, BHA, CLEANSER])
    retinol, aha, bha = days_of(steps, 5), days_of(steps, 6), days_of(steps, 7)
    assert retinol and aha and bha
    assert not set(retinol) & set(aha) and not set(retinol) & set(bha) and not set(aha) & set(bha)
    assert any(n["code"] == "shifted" for day in notes.values() for n in day)


def test_history_counts_the_last_application():
    steps, _ = plan([RETINOL], days=7, history={5: [START - timedelta(days=1)]})
    assert days_of(steps, 5)[0] == START + timedelta(days=2)


def test_missed_application_moves_the_next_one():
    on_time, _ = plan([RETINOL], days=10, history={5: [START - timedelta(days=3)]})
    late, _ = plan([RETINOL], days=10, history={5: [START - timedelta(days=6)]})
    assert days_of(on_time, 5)[0] == START and days_of(late, 5)[0] == START
    assert moves([], [], {}) == []
    old = [Step(START + timedelta(days=1), "pm", 5)]
    assert moves(old, [Step(START, "pm", 5)], {5: RETINOL})[0]["after"] == [START]


def test_reaction_day_and_next_are_without_actives():
    rest = {START + timedelta(days=1), START + timedelta(days=2)}
    steps, notes = plan([RETINOL, CLEANSER], days=7, rest=rest)
    assert not set(days_of(steps, 5)) & rest
    assert days_of(steps, 1) == [START + timedelta(days=n) for n in range(7)]
    assert notes[START + timedelta(days=1)][0]["code"] == "rest"


def test_paused_item_is_shown_but_not_planned():
    paused = Item(5, "serum", "Retinol Serum", "retinoid", "pm", 3, 2, 5, START + timedelta(days=4))
    steps, _ = plan([paused], days=10)
    assert all(s.paused for s in steps if s.day <= START + timedelta(days=4))
    assert any(not s.paused for s in steps)


def test_program_sets_frequency_and_priority():
    program = Program("Введение ретинола", "retinoid",
                      ({"weeks": 1, "min_gap_days": 7, "max_per_week": 1}, {"weeks": 1, "min_gap_days": 2, "max_per_week": 4}),
                      START)
    steps, _ = plan([RETINOL], days=14, program=program)
    used = days_of(steps, 5)
    assert sum(d < START + timedelta(days=7) for d in used) == 1
    assert sum(d >= START + timedelta(days=7) for d in used) >= 3
    assert {s.reason for s in steps} == {"program"}


def test_program_pause_group():
    program = Program("Восстановление барьера", None, ({"weeks": 1, "pause": ["acid"]},), START)
    steps, notes = plan([AHA, CLEANSER], days=10, program=program)
    assert all(d >= START + timedelta(days=7) for d in days_of(steps, 6))
    assert any(n["code"] == "program_pause" for n in notes[START])


def test_pins_stay_and_daily_items_keep_the_other_slot():
    pins = [Step(START + timedelta(days=2), "pm", 6, source="manual"), Step(START, "am", 1, source="auto")]
    steps, _ = plan([AHA, RETINOL, CLEANSER], days=7, pins=pins)
    assert START + timedelta(days=2) in days_of(steps, 6)
    assert {s.slot for s in steps if s.item == 1 and s.day == START} == {"am", "pm"}
    assert START + timedelta(days=2) not in days_of(steps, 5)   # не в один день с кислотой


def test_same_input_same_plan():
    items = [RETINOL, AHA, BHA, CLEANSER, CREAM, SPF]
    a = plan(items, concerns=["acne"])
    b = plan(list(reversed(items)), concerns=["acne"])
    key = [(s.day, s.slot, s.item, s.position) for s in a[0]]
    assert key == [(s.day, s.slot, s.item, s.position) for s in b[0]]


def test_concern_raises_priority():
    steps, _ = plan([RETINOL, AHA], days=1, concerns=["pores"])
    assert days_of(steps, 6) == [START] and not days_of(steps, 5)


def test_problems_in_manual_day():
    vit_c = Item(8, "serum", "Vitamin C", "vit_c", "pm", 1, 7, 2)
    found = problems(START, [(RETINOL, "pm"), (AHA, "pm"), (vit_c, "pm")], RULES, {})
    assert "разные дни" in found[5] and 8 in found
    early = problems(START, [(RETINOL, "pm")], RULES, {5: [START - timedelta(days=1)]})
    assert early[5].startswith("Рано")
