-- 009: все значимые активы средства, источник частоты, дата удаления из косметички, контрольные точки.

ALTER TABLE bag_items
    ADD COLUMN extra_groups     TEXT[],   -- остальные значимые активы (основной — в active_group); NULL — ещё не вычислено
    ADD COLUMN frequency_source TEXT NOT NULL DEFAULT 'default'
        CHECK (frequency_source IN ('default', 'manufacturer', 'user')),
    ADD COLUMN archived_at      TIMESTAMPTZ;

-- Skin Future: когда оценивать результат изменения ухода (по справочнику, без обещаний результата)
CREATE TABLE journey_checkpoints (
    id          BIGSERIAL PRIMARY KEY,
    profile_id  TEXT NOT NULL REFERENCES user_profiles(profile_id) ON DELETE CASCADE,
    local_date  DATE NOT NULL,
    title       TEXT NOT NULL CHECK (length(title) <= 200),
    evidence_id TEXT,
    started_on  DATE NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX journey_checkpoints_profile ON journey_checkpoints (profile_id, local_date);
