"""Один ленивый процесс UCI для тестового голосового навыка."""

import atexit
import logging
from concurrent.futures import Future
from threading import Lock, Thread

import chess.engine

from game import Game
from metrics import emit_histogram, measure_stockfish
from shared_chess.deadline import remaining
from shared_chess.service import COMMIT_RESERVE, MIN_SEARCH, UCI_OVERHEAD

logger = logging.getLogger(__name__)
START_RESERVE = COMMIT_RESERVE + UCI_OVERHEAD + MIN_SEARCH


def _launch(timeout):
    # В python-chess 1.11.2 поток UCI наследует daemon от вызывающего потока.
    # Иначе Python ждёт его завершения до atexit, а тот ждёт команды quit.
    ready = Future()

    def start():
        try:
            ready.set_result(chess.engine.SimpleEngine.popen_uci('./stockfish', timeout=timeout))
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
        timeout = remaining(1.5, reserve=START_RESERVE)
        emit_histogram('skill.stockfish.startup_budget_ms', timeout * 1000)
        with measure_stockfish('startup'):
            ready = _launch(timeout)
            try:
                self._engine = ready.result(timeout=timeout)
            except TimeoutError:
                self._stopping = stopped = Future()
                ready.add_done_callback(lambda future: _discard_late_start(future, stopped))
                raise
        return self._engine

    def __call__(self, board, level):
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
