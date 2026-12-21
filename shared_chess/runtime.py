"""Ленивая конфигурация: сбой YDB никогда не переключает партии на SQLite."""

import os
from functools import lru_cache

from metrics import measure_duration


def _load_voice_modules():
    # Драйвер уже ищет узлы YDB в фоне. Не запускаем сам движок до хода.
    from importlib import import_module

    with measure_duration('skill.voice.import_ms'):
        import_module('shared_chess.alice')
        import_module('shared_chess.dialog')


@lru_cache(maxsize=1)
def services():
    backend = os.environ.get('CHESS_STORAGE', 'ydb')
    if backend == 'sqlite':
        from shared_chess.repository import SQLiteRepository

        repository = SQLiteRepository(os.environ.get('CHESS_SQLITE_PATH', 'prototype-data/chess.sqlite'))
    elif backend == 'ydb':
        from shared_chess.ydb_repository import YdbRepository

        voice = os.environ.get('SHARED_GAMES_ENABLED', '').lower() == 'true'
        with measure_duration('skill.ydb.init_ms'):
            repository = YdbRepository(
                os.environ['YDB_ENDPOINT'],
                os.environ['YDB_DATABASE'],
                os.environ.get('YDB_TABLE_PREFIX', 'chess_'),
                while_connecting=_load_voice_modules if voice else None,
            )
    else:
        raise ValueError('CHESS_STORAGE must be ydb or sqlite')
    from shared_chess.auth import DeviceAuth
    from shared_chess.service import GameService

    return repository, GameService(repository), DeviceAuth(repository)
