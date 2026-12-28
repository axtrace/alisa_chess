"""Опциональная точка входа голосового навыка с fail-closed авторизацией общего режима."""

import os
import time

from alice_state import has_account, player_state, player_state_update
from logging_config import setup_logging
from metrics import emit_counter, measure_skill_request
from shared_chess.deadline import budget
from shared_chess.replies import inline_state
from shared_chess.runtime import preload_pilot_modules
from shared_chess.voice_request import matches_request, request_hash

_init_started = time.monotonic()
setup_logging()
# Временный замер в закрытой тестовой функции: как в проде, ydb импортируется внутри services().
_profile_test = (
    os.environ.get('SHARED_DIALOGS_FUNCTION_ID') == 'd4e8q2rnrsp61kcn3n2c'
    and os.environ.get('SHARED_ALICE_AUTH') == 'dialogs_iam'
    and os.environ.get('CHESS_STORAGE') == 'ydb'
    and os.environ.get('SHARED_GAMES_ENABLED') == 'true'
    and os.environ.get('YDB_DATABASE', '').endswith('/etnkf4jq5020ksn7e0go')
    and os.environ.get('YDB_TABLE_PREFIX') == 'test_chess_'
    and 'VOICE_YDB_PERCENT' not in os.environ
    and 'VOICE_CLOSED_PILOT' not in os.environ
)
if not _profile_test:
    preload_pilot_modules()
# Списываем предзагрузку только один раз. Простой до первого запроса не учитываем.
_init_cost = iter((time.monotonic() - _init_started,))
HANDLER_LIMIT = 2.5
COLD_LIMIT = 2.7  # Оставляем 300 мс на запуск среды и доставку ответа.


def handler(event, context):
    first = next(_init_cost, None)
    seconds = min(HANDLER_LIMIT, COLD_LIMIT - (first or 0.0))
    if event == {'profile_init': 1}:
        if not _profile_test or getattr(context, 'function_name', None) != 'd4e8q2rnrsp61kcn3n2c':
            raise ValueError('Not testing')
        from shared_chess.runtime import services

        with budget(seconds):
            started = time.perf_counter()
            repo, _, _ = services()
            elapsed = time.perf_counter() - started
            return {
                'first': first is not None,
                'services_ms': round(elapsed * 1000, 2),
                'phases_ms': repo.init_profile if first is not None else {},
            }
    with (
        budget(seconds, retry_ydb=True),
        measure_skill_request('voice-ydb' if 'VOICE_YDB_PERCENT' in os.environ else 'pilot'),
    ):
        return _handle(event, context)


def _handle(event, context):
    user = player_state(event)
    enabled = os.environ.get('SHARED_GAMES_ENABLED', '').lower() == 'true'
    # Existing users stay on the current handler until explicitly enabled and linked.
    if not enabled and not user.get('game_ref'):
        from alice_serverless import handler as legacy

        return legacy(event, context)
    session = event.get('session', {})
    session_state = event.get('state', {}).get('session', {})
    previous = session_state.get('previous_response') or {}
    request = event.get('request', {})
    repeats = 'YANDEX.REPEAT' in request.get('nlu', {}).get('intents', {}) or request.get(
        'command', ''
    ).strip().lower() in ('повтори', 'повторить')
    duplicate = session_state.get('last_message_id') is not None and session_state['last_message_id'] == session.get(
        'message_id'
    )
    prior_hash = session_state.get('request_hash')
    conflict = duplicate and prior_hash and not matches_request(prior_hash, request)
    if previous.get('kind') == 'inline' and (repeats or duplicate) and not conflict:
        # Reply replay grants no game access and must work during a storage outage.
        return {
            'version': '1.0',
            'session': session,
            'response': previous['response'],
            **player_state_update(session, user),
            'session_state': {
                **session_state,
                'last_message_id': session.get('message_id'),
                'request_hash': request_hash(request),
            },
        }
    access_token = (session.get('user') or {}).get('access_token', '')
    try:
        mode = os.environ.get('SHARED_ALICE_AUTH', 'linked_token')
        owner = None
        if mode == 'dialogs_iam':
            from shared_chess.dialogs_identity import dialogs_owner

            owner = dialogs_owner(event, context)
            percent = os.environ.get('VOICE_YDB_PERCENT')
            if percent is None and owner and request.get('command', '').strip().lower() == 'код тестера':
                response, state = inline_state(session.get('message_id'), 'Код тестера: ' + owner)
                return {
                    'version': '1.0',
                    'session': session,
                    'response': response,
                    **player_state_update(session, user),
                    'session_state': state,
                }
            setting = (
                'SHARED_DIALOGS_ALLOWED_OWNER' if has_account(session) else 'SHARED_DIALOGS_ALLOWED_APPLICATION_OWNER'
            )
            if percent is None:
                enrolled = owner and owner == os.environ.get(setting)
            elif percent == 'owner':
                enrolled = has_account(session) and owner and owner == os.environ.get('VOICE_YDB_OWNER')
            else:
                # dialogs_owner already authenticates the transport and hashes the scoped identity.
                if percent not in {'1', '5', '25', '35', '50', '75', '100'}:
                    raise ValueError('Invalid production rollout percentage')
                enrolled = owner and (
                    owner == os.environ.get('VOICE_YDB_OWNER') or int(owner.split(':')[1][:8], 16) % 100 < int(percent)
                )
            if not enrolled:
                if user.get('game_ref'):
                    raise ValueError('Shared player is not enabled')
                from alice_serverless import handler as legacy

                return legacy(event, context)
        elif mode == 'linked_token':
            if not access_token and not user.get('game_ref'):
                from alice_serverless import handler as legacy

                return legacy(event, context)
        else:
            raise ValueError('Unknown shared skill authorization mode')
        from shared_chess.runtime import prepare_voice_move, services

        snapshot = None if repeats or duplicate else user.get('game_state')
        with prepare_voice_move(snapshot, request):
            _, service, auth = services()
            from shared_chess.alice import SharedAlice

            if mode == 'linked_token':
                owner = auth.authenticate(access_token, 'skill')['owner']
            return SharedAlice(
                service,
                auth,
                pairing_enabled='VOICE_YDB_PERCENT' not in os.environ and os.environ.get('VOICE_CLOSED_PILOT') != '1',
            ).handle(event, owner)
    except Exception as error:
        emit_counter('skill.shared.error', tags={'kind': type(error).__name__})
        response, state = inline_state(
            session.get('message_id'), 'Общая партия временно недоступна. Позиция сохранена.'
        )
        return {
            'version': '1.0',
            'session': session,
            'response': response,
            **player_state_update(session, user),
            'session_state': state,
        }
