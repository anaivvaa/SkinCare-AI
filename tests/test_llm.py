"""Обёртка над Ollama против поддельного HTTP-сервера на этом же компьютере."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import llm


class Fake(ThreadingHTTPServer):
    replies: list  # (код ответа, объект JSON или строка)
    sent: list


class Handler(BaseHTTPRequestHandler):
    def _reply(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write((body if isinstance(body, str) else json.dumps(body)).encode())

    def do_POST(self):
        self.server.sent.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self._reply(*self.server.replies.pop(0))

    def do_GET(self):
        self._reply(200, {"models": [{"name": "qwen3:1.7b"}, {"name": "other:latest"}]})

    def log_message(self, *args):
        pass


@pytest.fixture()
def server(monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "OLLAMA_MODEL",
                 "OLLAMA_NUM_CTX", "OLLAMA_KEEP_ALIVE", "OLLAMA_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    fake = Fake(("127.0.0.1", 0), Handler)
    fake.replies, fake.sent = [], []
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    monkeypatch.setenv("OLLAMA_URL", f"http://127.0.0.1:{fake.server_port}")
    yield fake
    fake.shutdown()
    fake.server_close()


def answer(content):
    return 200, {"message": {"role": "assistant", "content": content}, "done": True}


def test_request_and_schema(server, monkeypatch):
    server.replies = [answer("Готово"), answer('{"a": 1}')]
    assert llm.complete("system", "вопрос") == "Готово"
    schema = {"type": "object"}
    assert llm.complete("system", "вопрос", schema=schema, max_tokens=99) == '{"a": 1}'
    first, second = server.sent
    assert first["model"] == llm.DEFAULT_MODEL and first["think"] is False and first["stream"] is False
    assert first["options"]["num_ctx"] == 8192 and "format" not in first
    assert [m["role"] for m in first["messages"]] == ["system", "user"]
    assert second["format"] == schema and second["options"]["temperature"] == 0
    assert second["options"]["num_predict"] == 99


def test_model_is_taken_from_environment(server, monkeypatch):
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3:4b")
    server.replies = [answer("ок")]
    llm.complete("s", "u")
    assert server.sent[0]["model"] == "qwen3:4b"


@pytest.mark.parametrize("content", ["<think>мысли</think>\nОтвет", "<think>\n\n</think>Ответ"])
def test_thoughts_are_removed(server, content):
    server.replies = [answer(content)]
    assert llm.complete("s", "u") == "Ответ"


def test_unfinished_thoughts_give_empty_answer(server):
    server.replies = [answer("<think>очень долгие мысли")]
    assert llm.complete("s", "u") == ""


@pytest.mark.parametrize("reply,message", [
    ((404, {"error": "model 'qwen3:1.7b' not found"}), "ollama pull qwen3:1.7b"),
    ((500, {"error": "boom"}), "500: boom"),
    ((200, "не json"), "непонятного формата"),
    ((200, {"done": True}), "непонятного формата"),
])
def test_errors_are_readable(server, reply, message):
    server.replies = [reply]
    with pytest.raises(llm.LLMError, match=message):
        llm.complete("s", "u")


def test_check_reports_missing_model(server, monkeypatch):
    llm.check()
    monkeypatch.setenv("OLLAMA_MODEL", "other")
    llm.check()
    monkeypatch.setenv("OLLAMA_MODEL", "absent:1b")
    with pytest.raises(llm.LLMError, match="ollama pull absent:1b"):
        llm.check()


def test_ollama_not_running(monkeypatch):
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:9")
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(llm.LLMError, match="не запущена"):
        llm.complete("s", "u")
    with pytest.raises(llm.LLMError, match="не запущена"):
        llm.check()
