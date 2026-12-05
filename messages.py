"""Обычные (не командные) сообщения. Шаг 3: фильтр → LLM-разбор → действие."""
import logging

log = logging.getLogger(__name__)


def handle(message: dict) -> None:
    # Разбор пропусков и сборов подключается в шаге 3 (llm_parse.py).
    pass
