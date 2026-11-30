-- 004: векторный поиск пока не используется (эмбеддинги никто не считал), поэтому таблицу убираем.
-- Поиск по справочнику сделан полнотекстовым (app/tools.py, search_knowledge).
-- Если в таблице вдруг есть данные, она остаётся на месте.
DO $$
DECLARE has_rows boolean;
BEGIN
    IF to_regclass('public.knowledge_chunks') IS NOT NULL THEN
        EXECUTE 'SELECT EXISTS (SELECT 1 FROM public.knowledge_chunks)' INTO has_rows;
        IF NOT has_rows THEN
            DROP TABLE public.knowledge_chunks;
        END IF;
    END IF;
END $$;
