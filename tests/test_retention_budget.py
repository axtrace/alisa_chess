import copy
import sqlite3
from unittest.mock import Mock

import chess
import pytest
from test_golden_games import make_event
from test_shared_chess import alice_event, command, start
from test_shared_chess import core as core_fixture

import alice_serverless
from shared_chess.alice import SharedAlice
from shared_chess.deadline import budget, remaining
from shared_chess.repository import TABLES
from shared_chess.service import ServiceError, stockfish_move


@pytest.fixture
def core(tmp_path):
    return core_fixture.__wrapped__(tmp_path)


def counts(repo):
    with sqlite3.connect(repo.filename) as db:
        return {table: db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in TABLES}


def test_only_last_ten_replies_survive_and_expired_voice_never_executes(core):
    repo, service, auth, calls = core
    alice = SharedAlice(service, auth)
    original = alice_event(0, 'белые', {'game_state': {'skill_state': 'WAITING_COLOR'}})
    first = alice.handle(copy.deepcopy(original), 'owner')
    assert first['user_state_update']['game_ref']['game_id']
    for index in range(1, 15):
        alice.handle(alice_event(index, 'помощь'), 'owner')
    assert counts(repo)['commands'] == counts(repo)['replies'] == 10
    assert counts(repo)['request_guards'] == 15
    snapshot = service.current('owner')
    # Потерянный самый первый ответ: повтор пришёл без game_ref и session_state.
    failed = alice.handle(original, 'owner')
    assert 'удалён' in failed['response']['text']
    assert service.current('owner') == snapshot
    assert not calls
    repeated = alice.handle(alice_event(15, 'повтори', first['user_state_update'], first['session_state']), 'owner')
    assert 'недоступна' in repeated['response']['text']
    assert counts(repo)['commands'] == 10


def test_expired_device_key_cannot_restart_game_even_with_fresh_revision(core):
    repo, service, _, calls = core
    initial = command(service, 'new_game')
    service.execute('owner', 'first', initial)
    for index in range(15):
        cmd = command(service, 'set_level', {'skill_level': 2})
        last = service.execute('owner', str(index), cmd)
    assert service.execute('owner', '14', cmd) == last
    assert counts(repo)['commands'] == 10
    with pytest.raises(ServiceError) as error:
        service.execute('owner', 'first', command(service, 'new_game'))
    assert error.value.code == 'COMMAND_EXPIRED'
    with pytest.raises(ServiceError) as error:
        service.result('owner', 'first')
    assert error.value.status == 410
    assert not calls


def test_pruning_failure_rolls_back_result_and_can_be_recovered(core, monkeypatch):
    repo, service, _, calls = core
    start(service)
    for index in range(9):
        service.execute('owner', str(index), command(service, 'set_level', {'skill_level': 1}))
    before = service.current('owner')
    cmd = command(service, 'set_level', {'skill_level': 2})
    from shared_chess.repository import SQLiteTransaction

    original = SQLiteTransaction.delete
    monkeypatch.setattr(SQLiteTransaction, 'delete', Mock(side_effect=OSError('delete failed')))
    with pytest.raises(OSError):
        service.execute('owner', 'eleventh', cmd)
    assert service.current('owner')['revision'] == before['revision']
    assert counts(repo)['commands'] == 11  # 10 DONE + 1 RUNNING, lease preserved.
    monkeypatch.setattr(SQLiteTransaction, 'delete', original)
    service.clock = lambda: 10**12
    assert service.execute('owner', 'eleventh', cmd)['code'] == 'OK'
    assert counts(repo)['commands'] == 10


def test_deadline_reserves_time_for_commit(monkeypatch):
    clock = Mock(return_value=10.0)
    monkeypatch.setattr('shared_chess.deadline.time.monotonic', clock)
    with budget(2.5):
        clock.return_value = 11.8
        assert remaining(1.0, reserve=0.45) == pytest.approx(0.25)
        clock.return_value = 12.1
        with pytest.raises(TimeoutError):
            remaining(1.0, reserve=0.45)


def test_stockfish_limit_adapts_after_startup_and_always_quits(monkeypatch):
    game = Mock()
    game.time_level = 2.0
    game.comp_move.return_value = 'e4'
    monkeypatch.setattr('shared_chess.service.Game', lambda **kw: game)
    game.__enter__ = Mock(return_value=game)
    game.__exit__ = Mock(return_value=False)
    monkeypatch.setattr('shared_chess.service.remaining', lambda default, **kw: min(default, 0.2))
    assert stockfish_move(chess.Board(), 20).uci() == 'e2e4'
    assert game.time_level == 0.2
    game.__exit__.assert_called_once()


def test_rollback_duplicate_ydb_reference_is_valid_response():
    event = make_event('e2e4', message_id=1)
    event['state']['session'] = {
        'last_message_id': 1,
        'previous_response': {'version': 1, 'kind': 'ydb_ref', 'reply_id': 'not-an-inline-reply'},
    }
    reply = alice_serverless.handler(event, None)
    assert 'text' in reply['response']
    assert not reply['response']['end_session']


def test_old_journal_is_compacted_without_forgetting_old_keys(core):
    from shared_chess.maintenance import compact_owner

    repo, service, _, _ = core
    start(service)
    # Моделируем прежнюю версию, которая сохраняла результат без recent_commands.
    template = repo.atomic(lambda tx: tx.get('commands', 'owner', 'new'))

    def seed(tx):
        player = tx.get('players', 'owner')
        player.pop('recent_commands', None)
        tx.put('players', 'owner', '', player)
        for index in range(20):
            item = copy.deepcopy(template)
            item['lease_until'] = index
            tx.put('commands', 'owner', str(index), item)

    repo.atomic(seed)
    keys = ['new', *map(str, range(20))]
    assert compact_owner(repo, 'owner', keys)
    assert counts(repo)['commands'] == 10
    assert counts(repo)['request_guards'] == 21
    with pytest.raises(ServiceError) as error:
        service.execute('owner', '0', command(service, 'new_game'))
    assert error.value.code == 'COMMAND_EXPIRED'
