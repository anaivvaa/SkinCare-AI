"""Одноразовая база для тестов и проверочного набора. Рабочую базу не трогает."""
import os

from app import migrate
from app.db import get_connection


def reset(name: str) -> None:
    """Переключает DB_NAME на `name`, создаёт базу при необходимости и пересоздаёт схему."""
    if not name.endswith(("_test", "_eval")):
        raise ValueError(f"Схема будет стёрта, поэтому имя базы должно оканчиваться на _test или _eval: {name}")
    admin = get_connection("postgres")
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
        if cur.fetchone() is None:
            cur.execute(f'CREATE DATABASE "{name}"')
    admin.close()
    os.environ["DB_NAME"] = name
    conn = get_connection()
    with conn, conn.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    conn.close()
    migrate.run()
