"""Переносит справочные данные об ингредиентах (CosIng) из старой БД в новую.

Старая БД (по умолчанию skincare_ai) только читается. Эмбеддинги не переносятся:
в новой схеме другая размерность (bge-m3), их пересчитаем позже.

Запуск:  python -m ingest.migrate_old_knowledge
Другая старая БД: OLD_DB_NAME=имя python -m ingest.migrate_old_knowledge
"""
import os
import re

from app.db import get_connection
from app.search import norm

SOURCE_NAME = "CosIng (cosingchecker.com)"
GLUED = re.compile(r"\.\s+[A-Za-z]")  # «NIACINAMIDE. GLUCONOLACTONE» — два ингредиента в одном


def parse_content(content: str) -> tuple[list[str], str | None]:
    """Из текста знания (формат старого import_knowledge.py) -> (функции, описание)."""
    functions: list[str] = []
    m = re.search(r"(?im)^Cosmetic functions:\s*(.+)$", content or "")
    if m:
        functions = list(dict.fromkeys(
            f.strip().upper() for f in m.group(1).split(",") if f.strip()))
    description = None
    m = re.search(r"Chemical description:\s*(.*?)(?:\n\nCosmetic functions do not establish|\Z)",
                  content or "", re.S)
    if m and m.group(1).strip():
        description = m.group(1).strip()
    return functions, description


def is_glued(name: str) -> bool:
    return bool(GLUED.search(name)) and "F.I.L" not in name


def migrate(old_conn, new_conn) -> dict:
    with old_conn.cursor() as cur:
        cur.execute("""SELECT i.inci_name, kc.content
                       FROM ingredients i JOIN knowledge_chunks kc ON kc.ingredient_id = i.id
                       ORDER BY i.id""")
        rows = cur.fetchall()

    stats = {"read": len(rows), "saved": 0, "skipped_glued": [], "skipped_empty": 0}
    with new_conn, new_conn.cursor() as cur:
        cur.execute("""INSERT INTO data_sources (name, url) VALUES (%s, %s)
                       ON CONFLICT (name) DO UPDATE SET imported_at = now() RETURNING id""",
                    (SOURCE_NAME, "https://cosingchecker.com"))
        source_id = cur.fetchone()[0]
        for name, content in rows:
            name = (name or "").strip()
            functions, description = parse_content(content)
            if not name or not (functions or description):
                stats["skipped_empty"] += 1
                continue
            if is_glued(name):
                stats["skipped_glued"].append(name)
                continue
            cur.execute(
                """INSERT INTO ingredients (inci_name, name_norm, description, functions, source_id)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (name_norm) DO UPDATE SET
                       description = COALESCE(EXCLUDED.description, ingredients.description),
                       functions   = EXCLUDED.functions,
                       source_id   = EXCLUDED.source_id""",
                (name, norm(name), description, functions, source_id))
            stats["saved"] += 1
    return stats


def main() -> None:
    old = get_connection(os.environ.get("OLD_DB_NAME", "skincare_ai"))
    new = get_connection()
    try:
        s = migrate(old, new)
    finally:
        old.close()
        new.close()
    print(f"Прочитано из старой БД: {s['read']}")
    print(f"Перенесено:             {s['saved']}")
    print(f"Без данных:             {s['skipped_empty']}")
    print(f"Пропущено (склеенные):  {len(s['skipped_glued'])}")
    for name in s["skipped_glued"][:10]:
        print("   ", name)


if __name__ == "__main__":
    main()
