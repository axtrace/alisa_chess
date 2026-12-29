"""Ленивая конфигурация: сбой YDB никогда не переключает партии на SQLite."""

import logging
import os
import sys
from contextlib import nullcontext
from functools import lru_cache
from importlib import import_module

from metrics import measure_duration

logger = logging.getLogger(__name__)


def _voice_ydb():
    return (
        os.environ.get('SHARED_GAMES_ENABLED', '').lower() == 'true'
        and os.environ.get('CHESS_STORAGE') == 'ydb'
        and os.environ.get('SHARED_ALICE_AUTH') == 'dialogs_iam'
        and os.environ.get('VOICE_CLOSED_PILOT') != '1'
    )


def _pilot_engine_enabled():
    prefix = 'prod_chess_' if 'VOICE_YDB_PERCENT' in os.environ else 'test_chess_'
    return _voice_ydb() and os.environ.get('YDB_TABLE_PREFIX') == prefix


def prepare_voice_move(snapshot, request):
    if not snapshot or not _pilot_engine_enabled():
        return nullcontext()
    from shared_chess.openings import needs_stockfish, pilot_stockfish

    return pilot_stockfish.prepare(lambda: needs_stockfish(snapshot, request))


def preload_pilot_modules():
    """Только тестовый навык. Драйвер и движок здесь не запускаем."""
    if not _voice_ydb() or 'VOICE_YDB_PERCENT' in os.environ:
        return
    try:
        archive = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ydb-sdk.zip')
        if os.path.isfile(archive) and archive not in sys.path:
            sys.path.insert(0, archive)
        # Временный замер в режиме ленивого импорта прода.
        if os.environ.get('SHARED_DIALOGS_FUNCTION_ID') == 'd4e8q2rnrsp61kcn3n2c':
            return
        # Импорт диалога совмещаем с подключением драйвера в services().
        sdk = import_module('ydb')
        if archive in sys.path:
            # В облаке кеш из обычного __pycache__ уже заменялся после сборки.
            modules = [m for name, m in sys.modules.copy().items() if name == 'ydb' or name.startswith('ydb.')]
            cached = sum(
                path.startswith(archive + os.sep) and path.endswith('.pyc')
                for module in modules
                if (path := getattr(module, '__file__', None))
            )
            return {'modules': len(modules), 'bytecode': cached, 'loader': type(sdk.__loader__).__name__}
    except Exception as error:
        # Обычный путь повторит импорт после проверки доступа.
        logger.warning('Ошибка предзагрузки модулей навыка: %s', type(error).__name__)


@lru_cache(maxsize=1)
def _load_voice_modules():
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

    # В production-ydb сюда попадают только допущенные обработчиком игроки.
    if _pilot_engine_enabled():
        from shared_chess.openings import opening_or_stockfish

        return repository, GameService(repository, engine=opening_or_stockfish), DeviceAuth(repository)
    return repository, GameService(repository), DeviceAuth(repository)
