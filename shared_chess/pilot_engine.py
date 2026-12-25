"""Один ленивый процесс UCI для голосового навыка с YDB."""

import atexit
import logging
import time
from concurrent.futures import Future
from contextlib import contextmanager
from threading import Event, Lock, Thread

import chess.engine

from metrics import emit_histogram, measure_stockfish
from shared_chess.deadline import COMMIT_RESERVE, MIN_SEARCH, UCI_OVERHEAD, remaining

logger = logging.getLogger(__name__)
START_RESERVE = COMMIT_RESERVE + UCI_OVERHEAD + MIN_SEARCH


def _launch(timeout, spawned=None):
    # В python-chess 1.11.2 поток UCI наследует daemon от вызывающего потока.
    # Иначе Python ждёт его завершения до atexit, а тот ждёт команды quit.
    ready = Future()
    startup = measure_stockfish('startup')

    class StartingEngine(chess.engine.SimpleEngine):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # python-chess создал transport, но ещё не вызвал protocol.initialize().
            if spawned is not None:
                spawned.set()

    def start():
        try:
            # Измеряем сам запуск, не ожидание чтения партии в основном потоке.
            with startup:
                engine = StartingEngine.popen_uci('./stockfish', timeout=timeout)
            ready.set_result(engine)
        except BaseException as error:
            ready.set_exception(error)

    Thread(target=start, name='stockfish-start', daemon=True).start()
    return ready


def _discard_late_start(ready, stopped):
    # Таймаут ожидания запуска не отменяет создание системного процесса.
    if ready.exception() is not None:
        stopped.set_result(None)
        return
    engine = ready.result()
    engine.returncode.add_done_callback(lambda _: stopped.set_result(None))
    engine.close()


class PilotEngine:
    def __init__(self):
        self._lock = Lock()
        self._engine = None
        self._stopping = None
        self._starting = None

    def _begin_start(self, spawned=None):
        timeout = remaining(1.5, reserve=START_RESERVE)
        emit_histogram('skill.stockfish.startup_budget_ms', timeout * 1000)
        expires = time.monotonic() + timeout
        self._starting = (_launch(timeout, spawned), expires)
        return self._starting

    def _discard_start(self):
        if self._starting is None:
            return
        ready, _ = self._starting
        self._starting = None
        self._stopping = stopped = Future()
        ready.add_done_callback(lambda future: _discard_late_start(future, stopped))

    @contextmanager
    def prepare(self, needed):
        """Запустить только UCI. Поиск разрешён лишь после резервирования в YDB."""
        started = None
        spawned = Event()
        if self._lock.acquire(blocking=False):
            try:
                if self._stopping is not None and self._stopping.done():
                    self._wait_for_exit()
                if self._engine is None and self._starting is None and self._stopping is None and needed():
                    started = self._begin_start(spawned)
            except Exception as error:
                # Подсказка не должна мешать возврату уже сохранённого ответа.
                logger.warning('Не удалось начать подготовку UCI: %s', type(error).__name__)
            finally:
                self._lock.release()
        try:
            if started is not None:
                # Не совмещаем fork с созданием каналов gRPC. Загрузку сети
                # и согласование UCI продолжаем параллельно с YDB.
                ready, expires = started
                ready.add_done_callback(lambda _: spawned.set())
                if not spawned.wait(timeout=expires - time.monotonic()):
                    raise TimeoutError('Stockfish process creation timed out')
            yield
        finally:
            # Дубль, устаревшая позиция, ответ из книги или ошибка YDB.
            if started is not None:
                with self._lock:
                    if self._starting is started:
                        self._discard_start()

    def _stop(self, *, graceful):
        engine = self._engine
        if engine is None:
            return
        self._engine = None
        self._stopping = engine.returncode
        if graceful and not engine.returncode.done():
            try:
                engine.timeout = UCI_OVERHEAD
                engine.quit()
            except Exception as error:
                logger.warning('Ошибка завершения UCI: %s', type(error).__name__)
        # close закрывает transport и останавливает ещё работающий процесс.
        engine.close()

    def close(self):
        with self._lock:
            self._discard_start()
            self._stop(graceful=True)
            self._wait_for_exit()

    def _wait_for_exit(self):
        if self._stopping is not None:
            # При таймауте сохраняем Future: второй процесс запускать ещё нельзя.
            self._stopping.result(timeout=UCI_OVERHEAD)
            self._stopping = None

    def _acquire(self):
        if self._engine is not None:
            if not self._engine.returncode.done():
                self._engine.timeout = remaining(UCI_OVERHEAD, reserve=START_RESERVE)
                try:
                    self._engine.ping()
                    return self._engine
                except Exception as error:
                    logger.warning('Нет ответа UCI: %s', type(error).__name__)
            self._stop(graceful=False)

        self._wait_for_exit()
        ready, expires = self._starting or self._begin_start()
        try:
            # Не выдаём ещё 1,5 с после YDB. Готовый процесс ждать не нужно.
            timeout = 0 if ready.done() else remaining(expires - time.monotonic(), reserve=START_RESERVE)
            self._engine = ready.result(timeout=timeout)
        except BaseException:
            self._discard_start()
            raise
        self._starting = None
        return self._engine

    def __call__(self, board, level):
        from game import Game

        # concurrency=1; при неожиданном пересечении не отменяем чужой поиск.
        if not self._lock.acquire(blocking=False):
            raise RuntimeError('Stockfish busy')
        try:
            settings = Game()
            settings.set_skill_level(level)
            engine = self._acquire()
            engine.timeout = UCI_OVERHEAD
            seconds = min(settings.time_level, remaining(1.0, reserve=COMMIT_RESERVE + UCI_OVERHEAD))
            try:
                with measure_stockfish('play'):
                    # Новый game на каждый поиск заставляет python-chess отправить
                    # ucinewgame даже при одинаковых позициях двух игроков.
                    result = engine.play(
                        board.copy(stack=True),
                        chess.engine.Limit(time=seconds),
                        game=object(),
                        options={'Skill Level': settings.skill_level},
                    )
                if not result.move or result.move not in board.legal_moves:
                    raise RuntimeError('Invalid Stockfish move')
                return result.move
            except BaseException:
                # После начала поиска не повторяем ход и не расходуем резерв записи.
                self._stop(graceful=False)
                raise
        finally:
            self._lock.release()


pilot_stockfish = PilotEngine()
atexit.register(pilot_stockfish.close)
