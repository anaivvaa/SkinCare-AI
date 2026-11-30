"""Тесты всегда идут в отдельной базе: рабочая (DB_NAME из .env) не затрагивается."""
import os

from dotenv import load_dotenv

load_dotenv()
os.environ["DB_NAME"] = os.environ.get("TEST_DB_NAME", "skincare_test")
