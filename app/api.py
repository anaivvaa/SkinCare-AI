"""Запуск:  py -m uvicorn app.api:app --reload      затем открыть http://127.0.0.1:8000"""
import json
import logging
import pathlib

import psycopg2
from fastapi import FastAPI, Path
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import care, future, lab
from app import profile as profiles
from app.chat import DB_ERROR, handle_chat
from app.db import get_connection
from app.search import norm

PROFILE_ID = r"^[A-Za-z0-9_-]{16,64}$"
UI_DIR = pathlib.Path(__file__).resolve().parent.parent / "ui"

# служебные сведения о запросах идут сюда, а не клиенту
log = logging.getLogger("skincare")
if not log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [skincare] %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)

app = FastAPI(title="SkinCare AI")
app.include_router(care.router)
app.include_router(lab.router)
app.include_router(future.router)
care.handle_db_errors(app)


class Message(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=20000)
    products: list[int] = Field(default_factory=list, max_length=20)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    history: list[Message] = Field(default_factory=list, max_length=20)
    skin_type: str | None = Field(default=None, pattern="^(oily|dry|combination|sensitive|normal)$")
    sensitive: bool = False
    profile_id: str | None = Field(default=None, pattern=PROFILE_ID)
    state: dict | None = None  # память диалога из прошлого ответа; новый диалог — без неё
    today: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")  # дата клиента


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/chat")
def chat(req: ChatRequest):
    def events():
        try:
            conn = get_connection()
        except psycopg2.Error:
            log.exception("Нет подключения к базе")
            for event in ({"type": "error", "message": DB_ERROR}, {"type": "done"}):
                yield json.dumps(event, ensure_ascii=False) + "\n"
            return
        try:
            if req.profile_id and care.TODAY_QUESTION.search(norm(req.question)):   # план из дневника
                for event in [*care.today_events(conn, req.profile_id, care.local_today(req.today)),
                              {"type": "state", "state": req.state or {}, "context": []}, {"type": "done"}]:
                    yield json.dumps(event, ensure_ascii=False, default=str) + "\n"
                return
            history = [m.model_dump() for m in req.history]
            for event in handle_chat(conn, req.question, history, req.skin_type, req.profile_id,
                                     req.state, req.sensitive):
                yield json.dumps(event, ensure_ascii=False, default=str) + "\n"
        finally:
            conn.close()

    return StreamingResponse(events(), media_type="application/x-ndjson")


# Входа по паролю нет: кто знает profile_id, тот видит профиль. Для локального проекта достаточно.
@app.get("/profile/{profile_id}")
def read_profile(profile_id: str = Path(pattern=PROFILE_ID)):
    conn = get_connection()
    try:
        return profiles.load(conn, profile_id)
    finally:
        conn.close()


@app.delete("/profile/{profile_id}")
def delete_profile(profile_id: str = Path(pattern=PROFILE_ID)):
    conn = get_connection()
    try:
        with conn:
            profiles.delete(conn, profile_id)
        return {"ok": True}
    finally:
        conn.close()


app.mount("/", StaticFiles(directory=UI_DIR, html=True), name="ui")
