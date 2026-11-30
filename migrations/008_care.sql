-- 008: профиль кожи, косметичка, дневник ухода, правила расписания и программы.
-- Таблицы каталога (products, ingredients) не меняются.

ALTER TABLE user_profiles
    ADD COLUMN concerns    TEXT[]   NOT NULL DEFAULT '{}'
        CHECK (concerns <@ ARRAY['acne','pores','pigmentation','aging','redness','dehydration','barrier']),
    ADD COLUMN sensitivity SMALLINT CHECK (sensitivity BETWEEN 1 AND 3),
    ADD COLUMN onboarded   BOOLEAN  NOT NULL DEFAULT false;

-- Частота и время по умолчанию для группы актива. Пользователь меняет их у себя в косметичке.
CREATE TABLE active_group_rules (
    active_group TEXT PRIMARY KEY CHECK (active_group IN ('retinoid','acid','exfoliant','vit_c','mask','base')),
    label        TEXT     NOT NULL,
    strength     SMALLINT NOT NULL,                 -- чем больше, тем сильнее актив
    min_gap_days SMALLINT NOT NULL CHECK (min_gap_days BETWEEN 1 AND 14),
    max_per_week SMALLINT NOT NULL CHECK (max_per_week BETWEEN 1 AND 7),
    slot         TEXT     NOT NULL CHECK (slot IN ('am','pm','both'))
);
INSERT INTO active_group_rules VALUES
    ('retinoid',  'ретиноид',          5, 3, 2, 'pm'),
    ('acid',      'кислоты',           4, 3, 2, 'pm'),
    ('exfoliant', 'скраб или энзимы',  3, 7, 1, 'pm'),
    ('vit_c',     'витамин C',         2, 1, 7, 'am'),
    ('mask',      'маска',             1, 3, 2, 'pm'),
    ('base',      'базовый уход',      0, 1, 7, 'both');

-- Какие группы нельзя (block) или нежелательно (warn) ставить в один слот или в один день.
CREATE TABLE compat_rules (
    group_a  TEXT NOT NULL REFERENCES active_group_rules(active_group),
    group_b  TEXT NOT NULL REFERENCES active_group_rules(active_group),
    scope    TEXT NOT NULL CHECK (scope IN ('slot','day')),
    severity TEXT NOT NULL CHECK (severity IN ('block','warn')),
    message  TEXT NOT NULL,
    PRIMARY KEY (group_a, group_b)
);
INSERT INTO compat_rules VALUES
    ('acid',      'retinoid',  'day',  'block', 'кислоты и ретиноид — в разные дни'),
    ('acid',      'acid',      'day',  'block', 'две кислоты в один день — слишком сильное отшелушивание'),
    ('retinoid',  'retinoid',  'day',  'block', 'два ретиноида в один день не нужны'),
    ('exfoliant', 'acid',      'day',  'block', 'скраб и кислоты — в разные дни'),
    ('exfoliant', 'retinoid',  'day',  'block', 'скраб и ретиноид — в разные дни'),
    ('exfoliant', 'exfoliant', 'day',  'block', 'два отшелушивания в один день'),
    ('vit_c',     'acid',      'slot', 'warn',  'витамин C и кислоты лучше разнести на утро и вечер'),
    ('vit_c',     'retinoid',  'slot', 'warn',  'витамин C — утром, ретиноид — вечером'),
    ('mask',      'acid',      'day',  'warn',  'маска и кислоты в один день — лишняя нагрузка'),
    ('mask',      'retinoid',  'day',  'warn',  'маска и ретиноид в один день — лишняя нагрузка'),
    ('mask',      'exfoliant', 'day',  'warn',  'маска и скраб в один день — лишняя нагрузка');

CREATE TABLE bag_items (
    id            BIGSERIAL PRIMARY KEY,
    profile_id    TEXT     NOT NULL REFERENCES user_profiles(profile_id) ON DELETE CASCADE,
    product_id    BIGINT   NOT NULL REFERENCES products(id),
    color         TEXT     NOT NULL DEFAULT 'blue'
        CHECK (color IN ('blue','lilac','peach','mint','lemon','pink','aqua')),
    shape         TEXT     NOT NULL CHECK (shape IN ('tube','bottle','dropper','jar','wide','pump')),
    active_group  TEXT     NOT NULL REFERENCES active_group_rules(active_group),
    slot          TEXT     NOT NULL CHECK (slot IN ('am','pm','both')),
    min_gap_days  SMALLINT NOT NULL CHECK (min_gap_days BETWEEN 1 AND 14),
    max_per_week  SMALLINT NOT NULL CHECK (max_per_week BETWEEN 1 AND 7),
    opened_at     DATE,
    pao_months    SMALLINT CHECK (pao_months BETWEEN 1 AND 60),
    remaining_pct SMALLINT NOT NULL DEFAULT 100 CHECK (remaining_pct BETWEEN 0 AND 100),
    note          TEXT     NOT NULL DEFAULT '' CHECK (length(note) <= 500),
    status        TEXT     NOT NULL DEFAULT 'active' CHECK (status IN ('active','archived')),
    paused_until  DATE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX bag_items_once ON bag_items (profile_id, product_id) WHERE status = 'active';

-- План по дням. Прошлые дни не пересчитываются: это история. done_at — отметка «нанесено».
CREATE TABLE schedule_steps (
    id            BIGSERIAL PRIMARY KEY,
    profile_id    TEXT     NOT NULL REFERENCES user_profiles(profile_id) ON DELETE CASCADE,
    bag_item_id   BIGINT   NOT NULL REFERENCES bag_items(id) ON DELETE CASCADE,
    local_date    DATE     NOT NULL,
    slot          TEXT     NOT NULL CHECK (slot IN ('am','pm')),
    position      SMALLINT NOT NULL,
    source        TEXT     NOT NULL DEFAULT 'auto' CHECK (source IN ('auto','manual','program')),
    reason_code   TEXT     NOT NULL,
    reason_params JSONB    NOT NULL DEFAULT '{}',
    done_at       TIMESTAMPTZ,
    UNIQUE (profile_id, local_date, slot, bag_item_id)
);
CREATE INDEX schedule_steps_day ON schedule_steps (profile_id, local_date);

-- До какого дня план построен, пояснения к дням и отклонённое предложение перестройки.
CREATE TABLE care_plans (
    profile_id  TEXT  PRIMARY KEY REFERENCES user_profiles(profile_id) ON DELETE CASCADE,
    built_until DATE,
    notes       JSONB NOT NULL DEFAULT '{}',
    dismissed   TEXT
);

CREATE TABLE skin_logs (
    profile_id TEXT     NOT NULL REFERENCES user_profiles(profile_id) ON DELETE CASCADE,
    local_date DATE     NOT NULL,
    states     TEXT[]   NOT NULL
        CHECK (states <@ ARRAY['normal','oily','breakout','dry','redness','burning','peeling']),
    severity   SMALLINT CHECK (severity BETWEEN 1 AND 3),
    note       TEXT     NOT NULL DEFAULT '' CHECK (length(note) <= 500),
    PRIMARY KEY (profile_id, local_date)
);

-- Программы: частота актива по неделям или пауза групп. phases: [{"weeks", "min_gap_days", "max_per_week"} | {"weeks", "pause": [...]}]
CREATE TABLE programs (
    id           TEXT PRIMARY KEY,
    name         TEXT     NOT NULL,
    summary      TEXT     NOT NULL,
    active_group TEXT     REFERENCES active_group_rules(active_group),
    phases       JSONB    NOT NULL
);
INSERT INTO programs VALUES
    ('retinol_intro', 'Введение ретинола', '8 недель · от 2 раз в неделю до через день', 'retinoid',
     '[{"weeks": 3, "min_gap_days": 3, "max_per_week": 2}, {"weeks": 3, "min_gap_days": 3, "max_per_week": 3},
       {"weeks": 2, "min_gap_days": 2, "max_per_week": 4}]'),
    ('barrier_repair', 'Восстановление барьера', '4 недели · без кислот, ретиноидов и скрабов', NULL,
     '[{"weeks": 4, "pause": ["acid", "retinoid", "exfoliant"]}]'),
    ('acid_course', 'Курс кислот от постакне', '6 недель · кислоты по графику', 'acid',
     '[{"weeks": 2, "min_gap_days": 4, "max_per_week": 1}, {"weeks": 4, "min_gap_days": 3, "max_per_week": 2}]');

CREATE TABLE user_programs (
    id         BIGSERIAL PRIMARY KEY,
    profile_id TEXT NOT NULL REFERENCES user_profiles(profile_id) ON DELETE CASCADE,
    program_id TEXT NOT NULL REFERENCES programs(id),
    started_on DATE NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','done','stopped'))
);
CREATE UNIQUE INDEX user_programs_one ON user_programs (profile_id) WHERE status = 'active';
