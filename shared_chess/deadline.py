"""Один бюджет на весь запрос, включая повторы транзакций."""

import time
from contextlib import contextmanager
from contextvars import ContextVar

# Сначала защищаем запись ответа, затем оставляем время на UCI и короткий поиск.
COMMIT_RESERVE = 0.35
UCI_OVERHEAD = 0.10
MIN_SEARCH = 0.05

_deadline = ContextVar('chess_deadline', default=None)


def remaining(default=3.0, *, reserve=0.0):
    end = _deadline.get()
    seconds = default if end is None else min(default, end - time.monotonic() - reserve)
    if seconds <= 0.02:
        raise TimeoutError('Request deadline reached')
    return seconds


@contextmanager
def budget(seconds):
    end = time.monotonic() + seconds
    current = _deadline.get()
    token = _deadline.set(min(current, end) if current is not None else end)
    try:
        yield
    finally:
        _deadline.reset(token)
