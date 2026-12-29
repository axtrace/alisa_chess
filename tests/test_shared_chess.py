import copy
import hashlib
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import chess
import pytest

from shared_chess.alice import SharedAlice
from shared_chess.api import ChessApi
from shared_chess.auth import DeviceAuth
from shared_chess.repository import SQLiteRepository, encode
from shared_chess.service import GameService, ServiceError
from shared_chess.state import SharedGameState


@pytest.mark.parametrize(('body', 'encoded'), [(None, True), ('', True), ('e30=', True), ('', False)])
def test_cloud_gateway_empty_get_body(core, monkeypatch, body, encoded):
    from shared_chess.api import cloud_handler

    repo, service, auth, _ = core
    token = 'test-device-token-' + 'x' * 32
    auth.seed_test_session('owner', token, kind='device')
    monkeypatch.setattr('shared_chess.runtime.services', lambda: (repo, service, auth))
    result = cloud_handler(
        {
            'httpMethod': 'GET',
            'path': '/v1/games/current',
            'headers': {'Authorization': 'Bearer ' + token},
            'body': body,
            'isBase64Encoded': encoded,
        },
        None,
    )
    assert result['statusCode'] == 200
    assert json.loads(result['body'])['game_id'] is None


def test_cloud_gateway_rejects_invalid_base64(core, monkeypatch):
    from shared_chess.api import cloud_handler

    repo, service, auth, _ = core
    monkeypatch.setattr('shared_chess.runtime.services', lambda: (repo, service, auth))
    result = cloud_handler({'httpMethod': 'POST', 'path': '/v1/pairings', 'body': '{}', 'isBase64Encoded': True}, None)
    assert result['statusCode'] == 400


@pytest.fixture
def core(tmp_path):
    repo = SQLiteRepository(tmp_path / 'test.sqlite')
    calls = []

    def engine(board, level):
        calls.append(board.fen())
        return next(iter(board.legal_moves))

    service = GameService(repo, engine=engine)
    return repo, service, DeviceAuth(repo), calls


def command(service, kind, payload=None, snapshot=None, request_id=None):
    snapshot = snapshot or service.current('owner')
    return {
        'request_id': request_id or str(uuid.uuid4()),
        'game_id': snapshot['game_id'],
        'expected_revision': snapshot['revision'],
        'type': kind,
        'payload': payload or {},
    }


def start(service, **payload):
    return service.execute('owner', 'new', command(service, 'new_game', payload))['snapshot']


def test_move_repeat_and_undo_are_one_command(core):
    repo, service, _, calls = core
    before = start(service)
    move = command(service, 'move', {'uci': 'e2e4'}, before)
    result = service.execute('owner', 'move', move)
    assert result['code'] == 'OK'
    assert result['snapshot']['revision'] == 2
    assert service.execute('owner', 'move', move) == result
    assert len(calls) == 1
    undo = command(service, 'undo')
    undone = service.execute('owner', 'undo', undo)
    assert undone['snapshot']['fen'] == chess.STARTING_FEN
    assert service.execute('owner', 'undo', undo) == undone
    with pytest.raises(ServiceError, match='номер запроса'):
        service.execute('owner', 'move', {**move, 'payload': {'uci': 'd2d4'}})


def test_two_clients_and_engine_outside_transaction(core):
    repo, service, _, calls = core
    start(service)
    entered, release = threading.Event(), threading.Event()

    def slow(board, level):
        # A different connection can reserve/read while the engine is running.
        assert service.current('owner')['busy']
        entered.set()
        assert release.wait(3)
        return next(iter(board.legal_moves))

    service.engine = slow
    first = command(service, 'move', {'uci': 'e2e4'})
    second = command(service, 'move', {'uci': 'd2d4'})
    with ThreadPoolExecutor() as pool:
        future = pool.submit(service.execute, 'owner', 'a', first)
        assert entered.wait(3)
        assert service.execute('owner', 'a', first)['code'] == 'IN_PROGRESS'
        assert service.execute('owner', 'b', second)['code'] == 'GAME_BUSY'
        release.set()
        assert future.result()['code'] == 'OK'
    with pytest.raises(ServiceError) as error:
        service.execute('owner', 'b', second)
    assert error.value.code == 'STALE_REVISION'


def test_engine_error_preserves_board_and_is_replayed(core):
    _, service, _, _ = core
    before = start(service)

    def fail(*_):
        raise OSError('engine down')

    service.engine = fail
    cmd = command(service, 'move', {'uci': 'e2e4'})
    result = service.execute('owner', 'move', cmd)
    assert result['code'] == 'ENGINE_ERROR'
    assert service.current('owner')['fen'] == before['fen']
    assert service.current('owner')['revision'] == before['revision']
    assert service.execute('owner', 'move', cmd) == result


def test_new_game_and_late_old_result_keep_current_generation(core):
    _, service, _, _ = core
    start(service)
    old_cmd = command(service, 'move', {'uci': 'e2e4'})
    old_result = service.execute('owner', 'old', old_cmd)
    new = service.execute('owner', 'newer', command(service, 'new_game', {'user_color': 'BLACK'}))
    assert new['snapshot']['active_generation'] == 2
    assert new['snapshot']['user_color'] == 'BLACK'
    assert not new['snapshot']['can_undo']
    assert service.execute('owner', 'old', old_cmd) == old_result
    assert service.current('owner')['game_id'] == new['snapshot']['game_id']


def test_import_once_and_undo_rebases_history(core):
    _, service, _, _ = core
    board = chess.Board()
    board.push_san('e4')
    board.push_san('e5')
    old = {
        'board_state': board.fen(),
        'prev_board_state': chess.STARTING_FEN,
        'user_color': 'WHITE',
        'skill_state': 'WAITING_MOVE',
        'last_move': 'e5',
    }
    imported = service.import_legacy('owner', old)
    assert not imported['history_complete']
    assert service.import_legacy('owner', {**old, 'board_state': chess.STARTING_FEN}) == imported
    undone = service.execute('owner', 'undo', command(service, 'undo'))
    assert undone['snapshot']['fen'] == chess.STARTING_FEN
    assert not undone['snapshot']['can_undo']
    assert service.execute('owner', 'undo2', command(service, 'undo'))['code'] == 'UNDO_UNAVAILABLE'
    again = service.execute('owner', 'move', command(service, 'move', {'uci': 'd2d4'}))
    assert again['code'] == 'OK'


def test_late_worker_cannot_commit_after_lease_is_taken(core):
    repo, service, _, _ = core
    start(service)
    now = [100.0]
    service.clock = lambda: now[0]
    entered, release = threading.Event(), threading.Event()
    calls = [0]

    def engine(board, level):
        calls[0] += 1
        if calls[0] == 1:
            entered.set()
            assert release.wait(3)
            return chess.Move.from_uci('e7e5')
        return chess.Move.from_uci('c7c5')

    service.engine = engine
    cmd = command(service, 'move', {'uci': 'e2e4'})
    with ThreadPoolExecutor() as pool:
        future = pool.submit(service.execute, 'owner', 'move', cmd)
        assert entered.wait(3)
        now[0] += 11
        recovered = service.execute('owner', 'move', cmd)
        release.set()
        assert future.result() == recovered
    assert recovered['snapshot']['history_san'] == ['e4', 'c5']
    assert service.current('owner')['revision'] == 2


def test_auth_pairing_owner_isolation_expiry_and_revoke(core):
    repo, service, auth, _ = core
    pairing = auth.create_pairing('client')
    with pytest.raises(ServiceError):
        auth.authenticate(pairing['device_token'])
    with pytest.raises(ServiceError):
        auth.pairing_status(pairing['pairing_id'], 'wrong')
    auth.confirm_pairing('owner', pairing['code'])
    assert auth.pairing_status(pairing['pairing_id'], pairing['poll_secret'])['status'] == 'CONFIRMED'
    assert auth.authenticate(pairing['device_token'])['owner'] == 'owner'
    with pytest.raises(ServiceError):
        auth.confirm_pairing('attacker', pairing['code'])
    auth.revoke(pairing['device_token'])
    with pytest.raises(ServiceError):
        auth.authenticate(pairing['device_token'])


def test_pairing_rate_limits_and_expiry(core):
    repo, _, _, _ = core
    now = [0.0]
    auth = DeviceAuth(repo, clock=lambda: now[0])
    pairing = auth.create_pairing('ip')
    for _ in range(4):
        auth.create_pairing('ip')
    with pytest.raises(ServiceError) as error:
        auth.create_pairing('ip')
    assert error.value.status == 429
    now[0] = 301
    assert auth.pairing_status(pairing['pairing_id'], pairing['poll_secret'])['status'] == 'EXPIRED'
    with pytest.raises(ServiceError):
        auth.confirm_pairing('owner', pairing['code'])


def test_http_rejects_forged_owner_and_recovers_response(core):
    _, service, auth, _ = core
    auth.seed_test_session('owner', 'a' * 43, kind='device')
    auth.seed_test_session('stranger', 'b' * 43, kind='device')
    api = ChessApi(service, auth)
    assert api.dispatch('GET', '/v1/games/current', {}, '')[0] == 401
    cmd = command(service, 'new_game')
    status, result = api.dispatch('POST', '/v1/commands', cmd, 'Bearer ' + 'a' * 43)
    assert status == 200
    assert api.dispatch('GET', '/v1/commands/' + cmd['request_id'], {}, 'Bearer ' + 'a' * 43)[1] == result
    assert api.dispatch('GET', '/v1/games/current', {}, 'Bearer ' + 'b' * 43)[1]['game_id'] is None
    assert api.dispatch('POST', '/v1/commands', {**cmd, 'owner': 'owner'}, 'Bearer ' + 'b' * 43)[0] == 400


def alice_event(message, text, user=None, state=None):
    return {
        'session': {'skill_id': 'skill', 'session_id': 'dialog', 'message_id': message, 'user': {'user_id': 'account'}},
        'request': {'command': text, 'nlu': {'intents': {}}},
        'state': {'user': user or {}, 'session': state or {}},
    }


def test_alice_zero_id_exact_repeat_and_reply_budget(core):
    _, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    event = alice_event(0, 'пешка с е два на е четыре')
    response = alice.handle(event, 'owner')
    assert len(calls) == 1
    repeated_event = alice_event(
        0, 'пешка с е два на е четыре', response['user_state_update'], response['session_state']
    )
    assert alice.handle(repeated_event, 'owner')['response'] == response['response']
    repeat = alice.handle(alice_event(1, 'повтори', response['user_state_update'], response['session_state']), 'owner')
    assert repeat['response'] == response['response']
    assert len(calls) == 1
    assert len(encode(response['session_state']).encode()) <= 1024
    assert len(encode(response['user_state_update']).encode()) <= 1024


@pytest.mark.parametrize('with_ref, limit', [(False, 3), (True, 2)])
def test_voice_move_needs_no_read_after_commit(core, monkeypatch, with_ref, limit):
    repo, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    user = alice.handle(alice_event(0, 'покажи доску'), 'owner')['user_state_update'] if with_ref else {}
    atomic = repo.atomic
    transactions = []

    def until_commit(operation):
        if len(transactions) >= limit:
            raise TimeoutError('no time left for another transaction')
        transactions.append(operation)
        return atomic(operation)

    monkeypatch.setattr(repo, 'atomic', until_commit)
    event = alice_event(1, 'e2e4', user)
    reply = alice.handle(event, 'owner')
    assert len(transactions) == limit
    assert reply['user_state_update']['game_ref']['revision'] == 2
    monkeypatch.setattr(repo, 'atomic', atomic)
    assert reply['user_state_update']['game_state']['board_state'] == service.current('owner')['fen']
    assert alice.handle(event, 'owner') == reply
    assert len(calls) == 1


def test_voice_retry_with_updated_reference_replays_without_rolling_back_device(core):
    _, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    user = alice.handle(alice_event(0, 'покажи доску'), 'owner')['user_state_update']
    first = alice.handle(alice_event(1, 'e2e4', user), 'owner')
    current = service.execute('owner', 'touch', command(service, 'new_game'))['snapshot']
    # Ссылка обновилась, а session_state с репликой потерян.
    updated = first['user_state_update']
    replay = alice.handle(alice_event(1, 'e2e4', updated), 'owner')
    assert replay['response'] == first['response']
    assert replay['user_state_update']['game_ref']['game_id'] == current['game_id']
    changed = alice.handle(alice_event(1, 'd2d4', updated), 'owner')
    assert changed['response']['text'] == 'Команду не выполнила. Вы играете белыми. Ваш ход.'
    assert changed['user_state_update']['game_ref']['game_id'] == service.current('owner')['game_id']
    assert service.current('owner') == current
    assert len(calls) == 1


@pytest.mark.parametrize('first_turn', [True, False])
def test_expired_voice_lease_recovers_on_next_request(core, monkeypatch, first_turn):
    repo, service, auth, calls = core
    alice = SharedAlice(service, auth)
    if first_turn:
        original = alice_event(0, '')
    else:
        start(service)
        before = alice.handle(alice_event(0, 'покажи доску'), 'owner')
        original = alice_event(1, 'e2e4', before['user_state_update'], before['session_state'])
    atomic = repo.atomic

    def lose_reservation(operation):
        result = atomic(operation)
        if isinstance(result, dict) and 'entry' in result:
            raise TimeoutError('reservation persisted before worker stopped')
        return result

    monkeypatch.setattr(repo, 'atomic', lose_reservation)
    failed = alice.handle(original, 'owner')
    monkeypatch.setattr(repo, 'atomic', atomic)
    assert 'недоступно' in failed['response']['text']
    assert service.current('owner')['busy']
    assert not calls
    service.clock = lambda: 10**12
    recovered = alice.handle(alice_event(2, 'помощь', failed['user_state_update'], failed['session_state']), 'owner')
    assert 'восстановлена' in recovered['response']['text']
    assert not service.current('owner')['busy']
    if first_turn:
        assert recovered['user_state_update']['game_state']['skill_state'] == 'WAITING_CONFIRM'
    else:
        assert recovered['user_state_update']['game_ref']['revision'] == 2
    assert alice.handle(original, 'owner')['user_state_update'] == recovered['user_state_update']
    assert len(calls) == (0 if first_turn else 1)


def test_lost_voice_commit_can_refresh_position_without_second_move(core, monkeypatch):
    repo, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    original = alice.handle(alice_event(0, 'покажи доску'), 'owner')['user_state_update']
    atomic = repo.atomic

    def lose_commit(operation):
        result = atomic(operation)
        if isinstance(result, dict) and result.get('status') == 'DONE':
            raise TimeoutError('commit response lost')
        return result

    monkeypatch.setattr(repo, 'atomic', lose_commit)
    failed = alice.handle(alice_event(1, 'e2e4', original), 'owner')
    assert 'покажи доску' in failed['response']['text']
    assert failed['user_state_update'] == original
    monkeypatch.setattr(repo, 'atomic', atomic)
    stale = alice.handle(alice_event(2, 'e2e4', original, failed['session_state']), 'owner')
    assert 'Позиция изменилась' in stale['response']['text']
    refreshed = alice.handle(alice_event(3, 'покажи доску', original, stale['session_state']), 'owner')
    assert refreshed['user_state_update']['game_ref']['revision'] == 2
    assert refreshed['user_state_update']['game_state']['board_state'] == service.current('owner')['fen']
    assert len(calls) == 1


def test_retry_of_expired_reservation_uses_original_voice_command(core, monkeypatch):
    repo, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    user = alice.handle(alice_event(0, 'покажи доску'), 'owner')['user_state_update']
    original = alice_event(1, 'e2e4', user)
    atomic = repo.atomic

    def interrupt(operation):
        result = atomic(operation)
        if isinstance(result, dict) and 'entry' in result:
            raise TimeoutError
        return result

    monkeypatch.setattr(repo, 'atomic', interrupt)
    alice.handle(original, 'owner')
    monkeypatch.setattr(repo, 'atomic', atomic)
    assert service.current('owner')['busy']
    service.clock = lambda: 10**12
    retry = copy.deepcopy(original)
    retry['state']['user']['game_ref']['revision'] += 1
    reply = alice.handle(retry, 'owner')
    assert reply['user_state_update']['game_ref']['revision'] == 2
    assert service.current('owner')['history_san'][0] == 'e4'
    assert alice.handle(original, 'owner') == reply
    assert len(calls) == 1


def test_recovery_does_not_claim_success_while_other_worker_owns_lease(core, monkeypatch):
    repo, service, _, _ = core
    start(service)
    cmd = command(service, 'move', {'uci': 'e2e4'})
    atomic = repo.atomic
    now = [100]
    service.clock = lambda: now[0]

    def race(operation):
        result = atomic(operation)
        if isinstance(result, dict) and 'entry' in result:
            raise TimeoutError
        if isinstance(result, dict) and 'recover' in result:
            with pytest.raises(TimeoutError):
                service.execute('owner', 'lost', cmd)
        return result

    monkeypatch.setattr(repo, 'atomic', race)
    with pytest.raises(TimeoutError):
        service.execute('owner', 'lost', cmd)
    now[0] += 11
    busy = service.execute('owner', 'new-request', cmd)
    assert busy['code'] == 'IN_PROGRESS'
    assert 'восстановлена' not in busy['message']


def test_repeat_of_storage_error_is_inline_and_does_not_need_database(core):
    repo, service, auth, _ = core
    alice = SharedAlice(service, auth)

    def unavailable(_):
        raise OSError('offline')

    repo.atomic = unavailable
    failed = alice.handle(alice_event(0, 'e2e4'), 'owner')
    repeated = alice.handle(alice_event(1, 'повтори', failed['user_state_update'], failed['session_state']), 'owner')
    assert repeated['response'] == failed['response']
    assert not repeated['response']['end_session']


def test_negated_multi_move_and_ambiguous_promotion_rejected(core):
    _, service, _, _ = core
    start(service)
    for number, text in enumerate(['не ходи е2 е4', 'е2 е4 и е7 е5']):
        result = service.execute('owner', str(number), command(service, 'move_text', {'text': text}))
        assert result['code'] != 'OK'
        assert service.current('owner')['revision'] == 1


def test_state_rejects_inconsistent_history():
    with pytest.raises(ValueError):
        SharedGameState(moves_uci=['e2e5'])
    with pytest.raises(ValueError):
        SharedGameState(turn_starts=[1])


def test_alice_lost_state_replays_original_after_new_game(core):
    _, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    event = alice_event(0, 'e2e4')
    first = alice.handle(event, 'owner')
    assert alice.handle(event, 'owner')['response'] == first['response']
    assert len(calls) == 1
    service.execute('owner', 'next-game', command(service, 'new_game'))
    replay = alice.handle(event, 'owner')
    assert replay['response'] == first['response']
    assert replay['user_state_update']['game_ref']['game_id'] == service.current('owner')['game_id']
    changed = alice.handle(alice_event(0, 'd2d4'), 'owner')
    assert changed['response']['text'] == 'Команду не выполнила. Вы играете белыми. Ваш ход.'
    assert changed['user_state_update']['game_ref']['game_id'] == service.current('owner')['game_id']


def test_alice_stale_confirmation_cannot_resign_new_position(core):
    _, service, auth, _ = core
    start(service)
    alice = SharedAlice(service, auth)
    confirm = alice.handle(alice_event(0, 'сдаюсь'), 'owner')
    service.execute('owner', 'touch', command(service, 'move', {'uci': 'e2e4'}))
    response = alice.handle(alice_event(1, 'да', confirm['user_state_update'], confirm['session_state']), 'owner')
    assert 'Позиция изменилась' in response['response']['text']
    assert service.current('owner')['status'] == 'playing'


def test_lost_commit_response_is_recovered_without_second_engine(core):
    repo, service, _, calls = core
    start(service)
    atomic = repo.atomic
    count = [0]

    def lost_commit(operation):
        result = atomic(operation)
        count[0] += 1
        if count[0] == 2:
            raise OSError('commit response lost')
        return result

    cmd = command(service, 'move', {'uci': 'e2e4'})
    repo.atomic = lost_commit
    with pytest.raises(OSError):
        service.execute('owner', 'lost-response', cmd)
    repo.atomic = atomic
    recovered = service.execute('owner', 'lost-response', cmd)
    assert recovered['code'] == 'OK'
    assert recovered['snapshot']['revision'] == 2
    assert len(calls) == 1


def test_black_mate_has_no_extra_engine_and_undo_uses_turn_boundaries(core):
    _, service, _, _ = core
    replies = iter(['f2f3', 'g2g4'])
    service.engine = lambda board, level: chess.Move.from_uci(next(replies))
    opening = start(service, user_color='BLACK')
    assert opening['history_san'] == ['f3'] and not opening['can_undo']
    service.execute('owner', 'e5', command(service, 'move', {'uci': 'e7e5'}))
    mate = service.execute('owner', 'mate', command(service, 'move', {'uci': 'd8h4'}))
    assert mate['snapshot']['result'] == '0-1'
    assert mate['snapshot']['status'] == 'finished'
    first = service.execute('owner', 'undo-mate', command(service, 'undo'))
    assert first['snapshot']['history_san'] == ['f3', 'e5', 'g4']
    assert first['snapshot']['status'] == 'playing'
    second = service.execute('owner', 'undo-e5', command(service, 'undo'))
    assert second['snapshot']['history_san'] == ['f3']
    assert not second['snapshot']['can_undo']


def test_promotion_and_castling_are_legal_server_moves(core):
    _, service, _, _ = core
    service.import_legacy(
        'owner', {'board_state': '7k/P7/8/8/8/8/8/7K w - - 0 1', 'user_color': 'WHITE', 'skill_state': 'WAITING_MOVE'}
    )
    assert {m for m in service.current('owner')['legal_moves'] if m.startswith('a7a8')} == {
        'a7a8q',
        'a7a8r',
        'a7a8b',
        'a7a8n',
    }
    result = service.execute('owner', 'promote', command(service, 'move', {'uci': 'a7a8n'}))
    assert result['snapshot']['pieces']['a8'] == 'N'


def test_migrated_game_does_not_fall_back_to_context_without_auth(monkeypatch):
    import shared_alice_serverless

    monkeypatch.setenv('SHARED_GAMES_ENABLED', 'false')
    user = {'game_ref': {'game_id': 'existing', 'revision': 2}, 'game_state': {'board_state': chess.STARTING_FEN}}
    event = alice_event(0, 'e2e4', user)
    monkeypatch.setattr('shared_chess.runtime.services', lambda: (_ for _ in ()).throw(OSError('offline')))
    reply = shared_alice_serverless.handler(event, None)
    assert reply['user_state_update'] == user
    assert not reply['response']['end_session']
    assert reply['session_state']['previous_response']['kind'] == 'inline'
    repeated = shared_alice_serverless.handler(alice_event(1, 'повтори', user, reply['session_state']), None)
    assert repeated['response'] == reply['response']


def test_voice_setup_survives_missing_context_and_replays_black_opening(core):
    _, service, auth, calls = core
    alice = SharedAlice(service, auth)
    greeting = alice.handle(alice_event(0, ''), 'owner')
    assert greeting['user_state_update']['game_state']['skill_state'] == 'WAITING_CONFIRM'
    assert service.current('owner')['game_id'] is None
    # Пришёл запрос из другой сессии без локальной копии партии.
    choice = alice.handle(alice_event(1, 'да'), 'owner')
    assert choice['user_state_update']['game_state']['skill_state'] == 'WAITING_COLOR'
    event = alice_event(2, 'черные')
    reply = alice.handle(event, 'owner')
    assert reply['user_state_update']['game_state']['user_color'] == 'BLACK'
    assert service.current('owner')['revision'] == 1
    assert len(service.current('owner')['history_san']) == 1
    assert not service.current('owner')['can_undo']
    assert alice.handle(event, 'owner') == reply  # Ответ потерян до записи контекста.
    for result in (greeting, choice, reply):
        assert len(encode(result['session_state']).encode()) <= 1024
        assert len(encode(result['user_state_update']).encode()) <= 1024
    assert len(calls) == 1


@pytest.mark.parametrize(
    ('stage', 'answer', 'next_stage'),
    [
        ('WAITING_CONFIRM', 'да', 'WAITING_COLOR'),
        ('WAITING_COLOR', 'белые', 'WAITING_MOVE'),
    ],
)
def test_voice_import_keeps_unfinished_setup(core, stage, answer, next_stage):
    _, service, auth, _ = core
    alice = SharedAlice(service, auth)
    event = alice_event(0, answer, {'game_state': {'skill_state': stage}})
    response = alice.handle(event, 'owner')
    assert response['user_state_update']['game_state']['skill_state'] == next_stage
    assert service.voice_snapshot('owner')['game_state']['skill_state'] == next_stage


def test_voice_engine_failure_keeps_color_question_and_allows_retry(core):
    _, service, auth, calls = core
    alice = SharedAlice(service, auth)
    alice.handle(alice_event(0, ''), 'owner')
    choice = alice.handle(alice_event(1, 'да'), 'owner')
    engine = service.engine
    service.engine = lambda *_: (_ for _ in ()).throw(RuntimeError('engine unavailable'))
    failed = alice.handle(alice_event(2, 'черные', choice['user_state_update'], choice['session_state']), 'owner')
    assert 'ошибка' in failed['response']['text']
    assert not failed['response']['end_session']
    assert failed['user_state_update'] == choice['user_state_update']
    assert service.current('owner')['game_id'] is None
    service.engine = engine
    retry = alice.handle(alice_event(3, 'черные', failed['user_state_update'], failed['session_state']), 'owner')
    assert retry['user_state_update']['game_state']['skill_state'] == 'WAITING_MOVE'
    assert len(calls) == 1


def test_voice_and_touch_preserve_history_and_undo_the_same_turn(core):
    _, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    first = alice.handle(alice_event(0, 'e2e4'), 'owner')
    before_touch = service.current('owner')
    touched = service.execute('owner', 'touch', command(service, 'move', {'uci': 'g1f3'}))['snapshot']
    assert len(touched['history_san']) == 4
    # Запрос позиции обновляет копию в Диалогах после касания.
    latest = alice.handle(alice_event(1, 'назови позицию', first['user_state_update']), 'owner')
    assert latest['user_state_update']['game_state']['board_state'] == touched['fen']
    event = alice_event(2, 'отмени ход', latest['user_state_update'], latest['session_state'])
    event['request']['nlu']['intents'] = {'UNDO': {}}
    undone = alice.handle(event, 'owner')
    assert 'Ход отменен' in undone['response']['text']
    assert service.current('owner')['fen'] == before_touch['fen']
    assert service.current('owner')['history_san'] == before_touch['history_san']
    assert len(calls) == 2


@pytest.mark.parametrize('extra', [{}, {'dialog_revision': 1}])
def test_missing_shared_record_is_not_reimported_from_old_context(core, extra):
    _, service, auth, _ = core
    alice = SharedAlice(service, auth)
    user = {
        'game_ref': {'game_id': 'lost', 'revision': 2, **extra},
        'game_state': {'board_state': chess.STARTING_FEN, 'user_color': 'WHITE'},
    }
    reply = alice.handle(alice_event(0, 'e2e4', user), 'owner')
    assert 'недоступна' in reply['response']['text']
    assert reply['user_state_update'] == user
    assert service.current('owner')['game_id'] is None


def test_device_cannot_submit_internal_voice_command(core):
    _, service, auth, _ = core
    token = 'd' * 43
    auth.seed_test_session('owner', token, kind='device')
    api = ChessApi(service, auth)
    status, _ = api.dispatch('POST', '/v1/commands', command(service, 'voice'), 'Bearer ' + token)
    assert status == 400
    assert service.current('owner')['game_id'] is None


def test_old_yes_cannot_confirm_a_different_voice_question(core):
    _, service, auth, _ = core
    start(service)
    alice = SharedAlice(service, auth)
    resign = alice.handle(alice_event(0, 'сдаюсь'), 'owner')
    other_session = alice_event(0, 'новая игра')
    other_session['session']['session_id'] = 'another-dialog'
    alice.handle(other_session, 'owner')
    reply = alice.handle(alice_event(1, 'да', resign['user_state_update'], resign['session_state']), 'owner')
    assert 'Позиция изменилась' in reply['response']['text']
    assert service.current('owner')['status'] == 'playing'
    assert service.voice_snapshot('owner')['game_state']['skill_state'] == 'WAITING_NEWGAME_CONFIRM'


def test_voice_engine_runs_outside_transaction_and_blocks_touch(core):
    _, service, auth, _ = core
    start(service)
    entered, release = threading.Event(), threading.Event()

    def engine(board, level):
        assert service.current('owner')['busy']
        entered.set()
        assert release.wait(3)
        return chess.Move.from_uci('e7e5')

    service.engine = engine
    alice = SharedAlice(service, auth)
    user = alice.handle(alice_event(0, 'покажи доску'), 'owner')['user_state_update']
    with ThreadPoolExecutor() as pool:
        future = pool.submit(alice.handle, alice_event(1, 'e2e4', user), 'owner')
        assert entered.wait(3)
        try:
            result = service.execute('owner', 'touch', command(service, 'move', {'uci': 'd2d4'}))
            assert result['code'] == 'GAME_BUSY'
        finally:
            release.set()
        reply = future.result()
    assert reply['user_state_update']['game_ref']['revision'] == 2
    assert service.current('owner')['history_san'] == ['e4', 'e5']


@pytest.mark.parametrize(('kind', 'stage'), [('new_game', 'WAITING_COLOR'), ('resign', 'INITIATED')])
def test_pending_confirmation_from_previous_pilot_version(core, kind, stage):
    _, service, auth, _ = core
    current = start(service)
    user = {'game_ref': {'game_id': current['game_id'], 'revision': current['revision']}}
    state = {'confirm': {'type': kind, 'game_id': current['game_id'], 'revision': current['revision']}}
    reply = SharedAlice(service, auth).handle(alice_event(0, 'да', user, state), 'owner')
    assert reply['user_state_update']['game_state']['skill_state'] == stage
    if kind == 'new_game':
        assert service.current('owner')['game_id'] is None
    else:
        assert service.current('owner')['status'] == 'finished'


def test_repeat_keeps_pending_screen_pairing(core):
    _, service, auth, _ = core
    pair = auth.create_pairing('test-client')
    alice = SharedAlice(service, auth)
    question = alice.handle(alice_event(0, 'подключить экран ' + pair['code']), 'owner')
    repeated = alice.handle(alice_event(1, 'повтори', state=question['session_state']), 'owner')
    assert repeated['response'] == question['response']
    alice.handle(alice_event(2, 'да', state=repeated['session_state']), 'owner')
    assert auth.authenticate(pair['device_token'])['owner'] == 'owner'


def test_voice_uses_shared_history_to_recognize_repetition(core):
    repo, service, auth, calls = core
    current = start(service)
    state = SharedGameState(
        moves_uci=['g1f3', 'g8f6', 'f3g1', 'f6g8'] * 2,
        turn_starts=[0, 2, 4, 6],
    )
    repo.atomic(lambda tx: tx.put('games', 'owner', current['game_id'], {'state': state.model_dump(), 'revision': 5}))
    event = alice_event(0, 'конь f3')
    event['request']['nlu']['intents'] = {
        'CHESS_MOVE': {'slots': {'piece': {'value': 'конь'}, 'file_to': {'value': 'f'}, 'rank_to': {'value': '3'}}},
    }
    reply = SharedAlice(service, auth).handle(event, 'owner')
    assert reply['user_state_update']['game_state']['skill_state'] == 'GAME_OVER'
    assert service.current('owner')['result'] == '1/2-1/2'
    assert not calls


def test_voice_restores_position_after_a_previous_device_api_writes(core):
    repo, service, auth, _ = core
    opening = start(service)
    alice = SharedAlice(service, auth)
    question = alice.handle(alice_event(0, 'сдаюсь'), 'owner')

    def old_device_write(tx):
        # Старый API обновлял games и оставлял поля dialog в players без изменений.
        record = tx.get('games', 'owner', opening['game_id'])
        state = service._apply(
            SharedGameState.model_validate(record['state']), {'type': 'move', 'payload': {'uci': 'e2e4'}}
        )
        tx.put('games', 'owner', opening['game_id'], {'state': state.model_dump(), 'revision': 2})

    repo.atomic(old_device_write)
    restored = alice.handle(alice_event(1, 'назови позицию', question['user_state_update']), 'owner')
    assert restored['user_state_update']['game_state']['board_state'] == service.current('owner')['fen']
    assert restored['user_state_update']['game_state']['skill_state'] == 'WAITING_MOVE'
    alice.handle(alice_event(2, 'да', restored['user_state_update'], restored['session_state']), 'owner')
    assert service.current('owner')['status'] == 'playing'


def test_voice_imported_undo_restores_previous_computer_move(core):
    _, service, auth, _ = core
    board = chess.Board()
    for san in ('e4', 'e5'):
        board.push_san(san)
    before = board.fen()
    for san in ('Nf3', 'Nc6'):
        board.push_san(san)
    user = {
        'game_state': {
            '_version': 2,
            'board_state': board.fen(),
            'prev_board_state': before,
            'skill_state': 'WAITING_MOVE',
            'user_color': 'WHITE',
            'last_move': 'Nc6',
            'prev_last_move': 'e5',
        }
    }
    event = alice_event(0, 'отмени ход', user)
    event['request']['nlu']['intents'] = {'UNDO': {}}
    reply = SharedAlice(service, auth).handle(event, 'owner')
    assert reply['user_state_update']['game_state']['last_move'] == 'e5'
    assert service.current('owner')['fen'] == before
    assert service.current('owner')['last_move'] == 'e5'
    assert not service.current('owner')['can_undo']


@pytest.mark.parametrize('route', ['session', 'journal', 'reserve'])
def test_voice_recognition_metadata_and_conflict(core, route, monkeypatch):
    _, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    original = alice_event(0, 'e2e4')
    original['request']['original_utterance'] = 'Е два Е четыре'
    first = alice.handle(original, 'owner')
    position = service.current('owner')
    assert position['revision'] == 2
    user = first['user_state_update'] if route != 'journal' else {}
    state = first['session_state'] if route == 'session' else {}
    retry = alice_event(0, 'e2e4', user, state)
    retry['request'].update(original_utterance='Е два Е четыре!', markup={'dangerous_context': False})
    retry['request']['nlu']['entities'] = [{'type': 'YANDEX.NUMBER', 'value': 4}]
    assert alice.handle(retry, 'owner')['response'] == first['response']
    events = []
    monkeypatch.setattr('shared_chess.alice.emit_counter', lambda name, tags: events.append((name, tags)))
    # Вопрос о цвете теперь читается через журнал. Для резервирования нужен другой ход.
    command = 'd2d4' if route == 'reserve' else 'мы за белых или за черных'
    changed = alice.handle(alice_event(0, command, user, state), 'owner')
    assert events == [('skill.voice.message_conflict', {'source': route})]
    answer = changed['response']
    assert 'Вы играете белыми. Последний ход' in answer['text']
    assert answer['text'].endswith('Ваш ход.')
    assert answer['tts'] == answer['text']
    assert not answer['end_session']
    assert changed['user_state_update'] == first['user_state_update']
    assert all(len(encode(changed[k]).encode()) <= 1024 for k in ('session_state', 'user_state_update'))
    repeat = alice_event(1, 'повтори', changed['user_state_update'], changed['session_state'])
    assert alice.handle(repeat, 'owner')['response'] == answer
    retry['state']['session'] = changed['session_state']
    assert alice.handle(retry, 'owner')['response'] == first['response']
    assert service.current('owner') == position
    assert len(calls) == 1


@pytest.mark.parametrize('nlu', [{'tokens': ['не', 'ходи']}, {'intents': {'UNDO': {}}}])
def test_voice_changed_meaning_is_not_a_retry(core, nlu):
    _, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    first = alice.handle(alice_event(0, 'e2e4'), 'owner')
    event = alice_event(0, 'e2e4', first['user_state_update'], first['session_state'])
    event['request']['nlu'].update(nlu)
    assert 'Команду не выполнила' in alice.handle(event, 'owner')['response']['text']
    assert len(calls) == 1


def test_conflict_storage_failure_preserves_state(core, monkeypatch):
    _, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    first = alice.handle(alice_event(0, 'e2e4'), 'owner')

    def offline(owner):
        raise TimeoutError

    monkeypatch.setattr(service, 'voice_snapshot', offline)
    changed = alice.handle(alice_event(0, 'd4', first['user_state_update'], first['session_state']), 'owner')
    assert 'Не удалось проверить позицию' in changed['response']['text']
    assert not changed['response']['end_session']
    assert changed['user_state_update'] == first['user_state_update']
    assert len(calls) == 1


def test_voice_legacy_hash_accepts_retry_with_changed_transcript(core):
    _, service, auth, calls = core
    start(service)
    alice = SharedAlice(service, auth)
    event = alice_event(0, 'e2e4')
    event['request']['original_utterance'] = 'Е два Е четыре'
    first = alice.handle(event, 'owner')
    session = first['session_state']
    session['request_hash'] = hashlib.sha256(encode(event['request']).encode()).hexdigest()[:32]
    retry = alice_event(0, 'e2e4', first['user_state_update'], session)
    replay = alice.handle(retry, 'owner')
    assert replay['response'] == first['response']
    assert replay['session_state']['request_hash'].startswith('v2:')
    assert len(calls) == 1


def test_inline_conflict_and_repeat_through_handler(core, monkeypatch):
    import shared_alice_serverless

    repo, service, auth, calls = core
    start(service)
    monkeypatch.setenv('SHARED_GAMES_ENABLED', 'true')
    monkeypatch.setenv('SHARED_ALICE_AUTH', 'linked_token')
    monkeypatch.setattr('shared_chess.runtime.services', lambda: (repo, service, auth))
    monkeypatch.setattr(auth, 'authenticate', lambda *args: {'owner': 'owner'})
    alice = SharedAlice(service, auth)
    first = alice.handle(alice_event(0, 'e2e4'), 'owner')
    user = first['user_state_update']
    conflict = alice.handle(alice_event(0, 'd4', user, first['session_state']), 'owner')
    replay = shared_alice_serverless.handler(alice_event(0, 'e2e4', user, conflict['session_state']), None)
    assert replay['response'] == first['response']
    monkeypatch.setattr('shared_chess.runtime.services', lambda: pytest.fail('repeat must work offline'))
    repeat = shared_alice_serverless.handler(alice_event(1, 'повтори', user, conflict['session_state']), None)
    retry = shared_alice_serverless.handler(alice_event(1, 'повтори', user, repeat['session_state']), None)
    assert retry['response'] == repeat['response'] == conflict['response']
    assert len(calls) == 1


def test_color_question_at_same_message_id_as_d4(core):
    repo, _, auth, calls = core

    def engine(board, level):
        calls.append(board.fen())
        return board.parse_san('e6')

    service = GameService(repo, engine=engine)
    start(service)
    alice = SharedAlice(service, auth)
    first = alice.handle(alice_event(0, 'пешка d4'), 'owner')
    question = alice_event(0, 'мы за белых или за черных', first['user_state_update'], first['session_state'])
    answer = alice.handle(question, 'owner')['response']
    assert answer['text'] == 'Команду не выполнила. Вы играете белыми. Последний ход — е 6. Ваш ход.'
    assert service.current('owner')['history_san'] == ['d4', 'e6']
    assert len(calls) == 1


def test_first_voice_move_without_ref_keeps_existing_game(core):
    _, service, auth, searches = core
    alice = SharedAlice(service, auth)
    board = chess.Board()
    board.push_san('e4')
    board.push_san('c5')
    current = service.import_legacy('owner', SharedGameState(initial_fen=board.fen()).legacy_snapshot())
    event = {
        'session': {'skill_id': 'test', 'session_id': 'legacy', 'message_id': 1, 'user': {'user_id': 'owner'}},
        'request': {'command': 'e4e5', 'nlu': {'intents': {}}},
        'state': {'user': {'game_state': SharedGameState().legacy_snapshot()}},
    }
    reply = alice.handle(event, 'owner')
    board.push_san('e5')
    assert searches == [board.fen()]
    assert reply['user_state_update']['game_ref']['game_id'] == current['game_id']
    assert alice.handle(event, 'owner') == reply
    event['request']['command'] = 'e2e4'
    assert 'Команду не выполнила' in alice.handle(event, 'owner')['response']['text']
    assert service.current('owner')['revision'] == 2
    assert len(searches) == 1
