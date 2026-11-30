-- 007: зона применения, происхождение типа, снятые с производства и дубликаты. Данные не удаляются.
ALTER TABLE products
    ADD COLUMN IF NOT EXISTS area TEXT NOT NULL DEFAULT 'face'
        CHECK (area IN ('face','body','hair','eyes','lips','spot')),
    ADD COLUMN IF NOT EXISTS category_source TEXT,          -- manual|name|description|composition|ollama
    ADD COLUMN IF NOT EXISTS needs_review BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS discontinued BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS duplicate_of BIGINT REFERENCES products(id) ON DELETE SET NULL;
ALTER TABLE ingredients ADD COLUMN IF NOT EXISTS functions_source TEXT;
UPDATE products SET discontinued = true WHERE name ~* 'discontinued';
