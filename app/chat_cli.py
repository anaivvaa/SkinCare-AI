"""Чат в терминале (без браузера):  py -m app.chat_cli
Команда /new начинает новый диалог. Служебные сообщения: py -m app.chat_cli --debug"""
import logging
import sys

from app import reply
from app.chat import handle_chat
from app.db import get_connection


def main() -> None:
    logging.basicConfig(level=logging.INFO if "--debug" in sys.argv else logging.ERROR,
                        format="[%(name)s] %(message)s")
    conn = get_connection()
    state = None
    print("Консультант по уходу. Пустая строка — выход, /new — новый диалог.\n")
    while True:
        try:
            question = input("Вы: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not question:
            break
        if question == "/new":
            state = None
            print("Новый диалог.\n")
            continue
        events = list(handle_chat(conn, question, state=state, profile_id="cli-profile-local"))
        state = next((e["state"] for e in events if e["type"] == "state"), state)
        print("\n" + reply.to_text(events) + "\n")
    conn.close()


if __name__ == "__main__":
    main()
