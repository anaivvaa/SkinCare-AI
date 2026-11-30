-- 003: один алиас может указывать на несколько INCI-вариантов («вода» -> AQUA, WATER).
ALTER TABLE ingredient_aliases DROP CONSTRAINT ingredient_aliases_pkey;
ALTER TABLE ingredient_aliases ADD PRIMARY KEY (alias_norm, ingredient_id);
