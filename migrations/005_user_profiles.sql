-- 005: профиль пользователя. profile_id выдаёт клиент (случайный UUID в браузере), входа по паролю нет.
CREATE TABLE user_profiles (
    profile_id        TEXT PRIMARY KEY,
    skin_types        TEXT[] NOT NULL DEFAULT '{}'
        CHECK (skin_types <@ ARRAY['oily','dry','combination','sensitive','normal']),
    avoid_ingredients TEXT[] NOT NULL DEFAULT '{}',
    avoid_groups      TEXT[] NOT NULL DEFAULT '{}'
        CHECK (avoid_groups <@ ARRAY['oil','essential_oil','fragrance','alcohol_denat',
                                     'acid','retinoid','silicone','sulfate']),
    max_price         NUMERIC(10,2) CHECK (max_price > 0),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
