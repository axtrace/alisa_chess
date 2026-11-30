"""Отдельная функция HTTP API приложения, не точка входа продового навыка."""

from logging_config import setup_logging
from shared_chess.api import cloud_handler as handler  # noqa: F401

setup_logging()
