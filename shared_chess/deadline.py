"""Один бюджет на весь запрос, включая повторы транзакций."""

import time
from contextlib import contextmanager
from contextvars import ContextVar

# Сначала защищаем запись ответа, затем оставляем время на UCI и короткий поиск.
COMMIT_RESERVE = 0.35
UCI_OVERHEAD = 0.10
MIN_SEARCH = 0.05

_deadline = ContextVar('chess_deadline', default=None)
_ydb_retry = ContextVar('chess_ydb_retry', default=False)


def can_retry_ydb():
    return _ydb_retry.get()


def seconds_left():
    end = _deadline.get()
    return max(0.0, end - time.monotonic()) if end is not None else None


def take_ydb_retry():
    """Один повтор на весь голосовой запрос, включая импорт и обе транзакции хода."""
    if not can_retry_ydb() or (seconds_left() or 0) < COMMIT_RESERVE:
        return False
    _ydb_retry.set(False)
    return True


def remaining(default=3.0, *, reserve=0.0):
    end = _deadline.get()
    seconds = default if end is None else min(default, end - time.monotonic() - reserve)
    if seconds <= 0.02:
        raise TimeoutError('Request deadline reached')
    return seconds


@contextmanager
def budget(seconds, *, retry_ydb=False):
    end = time.monotonic() + seconds
    current = _deadline.get()
    token = _deadline.set(min(current, end) if current is not None else end)
    retry_token = _ydb_retry.set(retry_ydb) if current is None else None
    try:
        yield
    finally:
        if retry_token is not None:
            _ydb_retry.reset(retry_token)
        _deadline.reset(token)
