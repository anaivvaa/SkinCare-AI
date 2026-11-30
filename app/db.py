import os

import psycopg2
from dotenv import load_dotenv

load_dotenv()


def get_connection(dbname: str | None = None):
    """dbname: другая база на том же сервере (миграция старой БД, тесты). По умолчанию DB_NAME."""
    # `with get_connection() as conn` в psycopg2 делает commit/rollback, но не закрывает соединение.
    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        dbname=dbname or os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
    )
