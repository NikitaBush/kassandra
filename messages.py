"""Обычные (не командные) текстовые сообщения.

Личка: номер телефона текстом (onboarding). Группа: шаг 3 — фильтр → LLM-разбор → действие.
"""
import logging

import onboarding

log = logging.getLogger(__name__)


def handle(message: dict) -> None:
    if message["chat"].get("type") == "private":
        onboarding.handle_phone_text(message)
        return
    # Разбор пропусков и сборов в группе подключается в шаге 3 (llm_parse.py).
