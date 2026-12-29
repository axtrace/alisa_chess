"""Временный контрольный ход на приватном тесте. В продовый ZIP не входит."""

import logging
import os
import sys
import uuid

from metrics import logger, measure_skill_request
from shared_chess.dialogs_identity import dialogs_owner

WORKER = uuid.uuid4().hex


def measure(event, context, handle, preload):
    mode = event['engine_probe']
    if mode not in ('control', 'archive', 'read') or not event['session'].get('user', {}).get('user_id'):
        raise ValueError('Unexpected probe')
    if dialogs_owner(event, context) != os.environ['SHARED_DIALOGS_ALLOWED_OWNER']:
        raise ValueError('Not enrolled')
    session_id = str(uuid.UUID(event['session']['session_id']))
    if mode == 'read':
        from shared_chess.runtime import services

        saved = services()[1].current('benchmark:' + session_id)
        return {key: saved.get(key) for key in ('revision', 'fen', 'history_san', 'busy')}
    snapshot = {
        '_version': 2,
        'board_state': 'r4rk1/5ppp/p1pb4/1p1n4/3P2b1/1BP1B1Pq/PP3P1P/RN1QR1K1 w - - 3 16',
        'prev_board_state': '',
        'skill_state': 'WAITING_MOVE',
        'prev_skill_state': 'WAITING_MOVE',
        'user_color': 'WHITE',
        'skill_level': 1,
        'time_level': 0.1,
        'last_move': '',
        'prev_last_move': '',
        'move_count': 0,
    }
    session = event['session']
    slots = {'piece': {'value': 'ферзь'}, 'file_to': {'value': 'd'}, 'rank_to': {'value': '3'}}
    test = {
        'version': '1.0',
        'session': {
            'skill_id': session['skill_id'],
            'session_id': session_id,
            'message_id': 1,
            'user': {'user_id': session['user']['user_id']},
        },
        'state': {'user': {'game_state': snapshot}, 'session': {}},
        'request': {'command': 'ферзь d3', 'nlu': {'intents': {'CHESS_MOVE': {'slots': slots}}}},
    }
    stats = {'worker': WORKER, 'preload_ms': round(preload * 1000, 2)}

    class Capture(logging.Handler):
        def emit(self, record):
            if hasattr(record, 'metric'):
                stats[record.metric] = round(record.metric_value, 2)
                if record.metric == 'skill.ydb.transaction_ms':
                    stats.setdefault('transactions', []).append(
                        [record.metric_tags['operation'], round(record.metric_value, 2)]
                    )
                if record.metric.endswith('.error'):
                    stats['error'] = record.metric_tags.get('kind')

    capture = Capture()
    if mode == 'control':
        # Пустая ссылка выбирает прежний путь без ожидаемых ревизий.
        test['state']['user']['game_ref'] = {}
    logger.addHandler(capture)
    try:
        with measure_skill_request('pilot'):
            reply = handle(test, context, probe=True)
    finally:
        logger.removeHandler(capture)
    sdk = sys.modules.get('ydb')
    if sdk:
        stats['loader'] = type(sdk.__loader__).__name__
        stats['source'] = mode
        stats['zip_sdk'] = sdk.__file__.endswith('.pyc') and 'ydb-sdk.zip/' in sdk.__file__
    stats['request_id'] = getattr(context, 'request_id', None)
    state = reply.get('user_state_update', {})
    stats['revision'] = state.get('game_ref', {}).get('revision')
    stats['fen'] = state.get('game_state', {}).get('board_state')
    return stats
