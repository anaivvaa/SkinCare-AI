-- 001: основная схема. Все поля, по которым подбирают уход, хранятся явно.

CREATE TABLE data_sources (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    url         TEXT,
    imported_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE brands (
    id        BIGSERIAL PRIMARY KEY,
    name      TEXT NOT NULL,
    name_norm TEXT NOT NULL UNIQUE          -- lower + trim, для дедупликации
);

-- Справочник ингредиентов (CosIng и т.п.)
CREATE TABLE ingredients (
    id          BIGSERIAL PRIMARY KEY,
    inci_name   TEXT NOT NULL,
    name_norm   TEXT NOT NULL UNIQUE,       -- lower + trim + схлопнутые пробелы
    description TEXT,
    functions   TEXT[] NOT NULL DEFAULT '{}',   -- функции из CosIng: HUMECTANT, EMOLLIENT...
    source_id   BIGINT REFERENCES data_sources(id)
);

-- Русские и прочие названия: «ниацинамид» -> NIACINAMIDE.
-- Благодаря этому не нужен LLM-перевод запроса.
CREATE TABLE ingredient_aliases (
    alias_norm    TEXT PRIMARY KEY,
    ingredient_id BIGINT NOT NULL REFERENCES ingredients(id) ON DELETE CASCADE
);

-- Разметка ингредиентов: делается один раз, на запросах LLM не вызывается.
CREATE TABLE ingredient_tags (
    ingredient_id BIGINT PRIMARY KEY REFERENCES ingredients(id) ON DELETE CASCADE,
    groups        TEXT[] NOT NULL DEFAULT '{}'
        CHECK (groups <@ ARRAY['oil','essential_oil','fragrance','alcohol_denat',
                               'acid','retinoid','silicone','sulfate']),
    comedogenic   SMALLINT CHECK (comedogenic BETWEEN 0 AND 5),
    irritation    SMALLINT CHECK (irritation  BETWEEN 0 AND 5),
    is_active     BOOLEAN NOT NULL DEFAULT false,   -- ключевой актив (ниацинамид, пантенол...)
    reviewed      BOOLEAN NOT NULL DEFAULT false    -- проверено человеком
);

CREATE TABLE products (
    id             BIGSERIAL PRIMARY KEY,
    brand_id       BIGINT REFERENCES brands(id),
    name           TEXT NOT NULL,
    category       TEXT CHECK (category IN
                     ('cleanser','toner','serum','moisturizer','sunscreen','mask','other')),
    description    TEXT,
    source_url     TEXT NOT NULL UNIQUE,
    source_type    TEXT NOT NULL DEFAULT 'unknown',
    inci_status    TEXT NOT NULL DEFAULT 'unverified'
                     CHECK (inci_status IN ('unverified','verified')),
    verified_at    TIMESTAMPTZ,
    price          NUMERIC(10,2),
    currency       TEXT,
    in_stock       BOOLEAN,
    spf            SMALLINT,
    -- Вычисляется функцией refresh_product_facts(), руками не заполнять:
    groups         TEXT[] NOT NULL DEFAULT '{}',    -- объединение групп всех ингредиентов
    actives        TEXT[] NOT NULL DEFAULT '{}',    -- активы в порядке INCI
    max_comedogenic SMALLINT NOT NULL DEFAULT 0,
    max_irritation  SMALLINT NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX products_category_idx ON products (category);
CREATE INDEX products_groups_idx   ON products USING GIN (groups);

CREATE TABLE product_ingredients (
    product_id    BIGINT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    position      INTEGER NOT NULL,
    ingredient_id BIGINT NOT NULL REFERENCES ingredients(id),
    display_name  TEXT,                           -- как написано на странице
    PRIMARY KEY (product_id, position)
);
CREATE INDEX product_ingredients_ing_idx ON product_ingredients (ingredient_id);

-- Пересчёт фактов о товаре из размеченных ингредиентов. Вызывать после импорта
-- товара и после изменения ingredient_tags.
CREATE FUNCTION refresh_product_facts(p_id BIGINT) RETURNS void
LANGUAGE sql AS $$
    UPDATE products p SET
        groups = COALESCE((
            SELECT array_agg(DISTINCT g)
            FROM product_ingredients pi
            JOIN ingredient_tags t ON t.ingredient_id = pi.ingredient_id
            CROSS JOIN LATERAL unnest(t.groups) AS g
            WHERE pi.product_id = p.id), '{}'),
        actives = COALESCE((
            SELECT array_agg(i.inci_name ORDER BY pi.position)
            FROM product_ingredients pi
            JOIN ingredient_tags t ON t.ingredient_id = pi.ingredient_id AND t.is_active
            JOIN ingredients i     ON i.id = pi.ingredient_id
            WHERE pi.product_id = p.id), '{}'),
        max_comedogenic = COALESCE((
            SELECT max(t.comedogenic)
            FROM product_ingredients pi
            JOIN ingredient_tags t ON t.ingredient_id = pi.ingredient_id
            WHERE pi.product_id = p.id), 0),
        max_irritation = COALESCE((
            SELECT max(t.irritation)
            FROM product_ingredients pi
            JOIN ingredient_tags t ON t.ingredient_id = pi.ingredient_id
            WHERE pi.product_id = p.id), 0)
    WHERE p.id = p_id;
$$;

CREATE FUNCTION refresh_all_product_facts() RETURNS void
LANGUAGE sql AS $$
    SELECT refresh_product_facts(id) FROM products;
$$;
