"""Тонкая обёртка над локальной Ollama: бесплатно, без ключей, всё на вашем компьютере.
Только здесь знаем, куда и как ходить за моделью. Модель меняется в .env без правки кода.

Настройки в .env (все необязательны):
    OLLAMA_URL=http://localhost:11434
    OLLAMA_MODEL=qwen3:1.7b      любая модель Ollama
    OLLAMA_NUM_CTX=8192          окно контекста; всё, что не влезло, Ollama молча отрезает
    OLLAMA_KEEP_ALIVE=30m        сколько держать модель в памяти между вопросами
    OLLAMA_TIMEOUT=120           секунд ожидания ответа
"""
import os
import re

import requests
from dotenv import load_dotenv

load_dotenv()

DEFAULT_URL = "http://localhost:11434"
DEFAULT_MODEL = "qwen3:1.7b"
MAX_TOKENS = 450


class LLMError(RuntimeError):
    """Модель недоступна или настроена неверно."""


def model_name() -> str:
    return os.environ.get("OLLAMA_MODEL") or DEFAULT_MODEL


def base_url() -> str:
    return (os.environ.get("OLLAMA_URL") or DEFAULT_URL).rstrip("/")


THINK = re.compile(r"<think>.*?(?:</think>|$)", re.S)


def _http_error(response) -> LLMError:
    try:
        detail = str(response.json().get("error", ""))
    except (ValueError, AttributeError):
        detail = response.text[:200]
    model = model_name()
    if response.status_code == 404:
        return LLMError(f"Модель {model} не скачана. Выполните: ollama pull {model}")
    return LLMError(f"Ollama вернула ошибку {response.status_code}: {detail}")


NOT_RUNNING = "Ollama не запущена. Запустите приложение Ollama и повторите."


def check() -> None:
    """Запущена ли Ollama и скачана ли модель. Бросает LLMError с понятным текстом."""
    try:
        response = requests.get(base_url() + "/api/tags", timeout=5)
        response.raise_for_status()
        names = {m["name"] for m in response.json()["models"]}
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise LLMError(NOT_RUNNING) from exc
    model = model_name()
    if model not in names and f"{model}:latest" not in names:
        raise LLMError(f"Модель {model} не скачана. Выполните: ollama pull {model}")


def complete(system: str, user: str, schema: dict | None = None, max_tokens: int = MAX_TOKENS) -> str:
    """Один ответ модели целиком. schema: Ollama обязана вернуть JSON такой формы."""
    payload = {
        "model": model_name(),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "stream": False,
        "think": False,  # qwen3: не тратить время на «размышления»
        "keep_alive": os.environ.get("OLLAMA_KEEP_ALIVE") or "30m",
        "options": {"temperature": 0 if schema else 0.2, "num_predict": max_tokens,
                    "num_ctx": int(os.environ.get("OLLAMA_NUM_CTX") or 8192)},
    }
    if schema:
        payload["format"] = schema
    timeout = int(os.environ.get("OLLAMA_TIMEOUT") or 120)
    try:
        response = requests.post(base_url() + "/api/chat", json=payload, timeout=(3, timeout))
    except requests.ReadTimeout as exc:
        raise LLMError(f"Модель не ответила за {timeout} с. Увеличьте OLLAMA_TIMEOUT "
                       "или возьмите модель меньше.") from exc
    except requests.ConnectionError as exc:
        raise LLMError(NOT_RUNNING) from exc
    except requests.RequestException as exc:
        raise LLMError(f"Не удалось обратиться к Ollama: {exc}") from exc
    if response.status_code != 200:
        raise _http_error(response)
    try:
        data = response.json()
        content = data["message"]["content"]
    except (ValueError, KeyError, TypeError) as exc:
        raise LLMError("Ollama вернула ответ непонятного формата.") from exc
    return THINK.sub("", content or "").strip()
