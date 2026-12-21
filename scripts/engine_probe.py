"""Временный замер в приватной тестовой функции после проверки допуска."""

import time
import uuid

from shared_chess.alice import SharedAlice
from shared_chess.pilot_engine import pilot_stockfish
from shared_chess.service import GameService, stockfish_move

WORKER = uuid.uuid4().hex


def measure(event, service, auth, started):
    probe = event['engine_probe']
    owner = 'benchmark:' + str(uuid.UUID(event['session']['session_id']))
    control = probe['mode'] == 'control'
    if control:
        pilot_stockfish.close()
    before = pilot_stockfish._engine
    stats = {'worker': WORKER}

    def search(board, level):
        begin = time.monotonic()
        move = (stockfish_move if control else service.engine)(board, level)
        stats.update(engine_ms=round((time.monotonic() - begin) * 1000, 2), level=level)
        return move

    isolated = GameService(service.repository, engine=search)
    test = dict(event, request=probe['request'], state=probe['state'])
    result = SharedAlice(isolated, auth, pairing_enabled=False).handle(test, owner)
    after = pilot_stockfish._engine
    stats.update(
        handler_ms=round((time.monotonic() - started) * 1000, 2),
        reused=before is not None and before is after,
        running=after is not None and not after.returncode.done(),
    )
    return {'stats': stats, 'result': result}
