import copy
import os
import sqlite3
import subprocess
import sys
import textwrap
from unittest.mock import Mock

import chess
import pytest
from test_golden_games import make_event
from test_shared_chess import alice_event, command, start
from test_shared_chess import core as core_fixture

import alice_serverless
import shared_alice_serverless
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


def test_first_request_charges_preload_once_and_preserves_warm_search(monkeypatch):
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr('shared_chess.deadline.time.monotonic', clock)
    monkeypatch.setattr(shared_alice_serverless, '_init_cost', iter((0.85,)))
    engine = Mock()
    engine.play.return_value.move = chess.Move.from_uci('e2e4')

    def launch(command, *, timeout):
        clock.return_value += 0.35
        return engine

    def move(event, context):
        clock.return_value += 0.90  # Диалог, подключение и резервирование.
        assert stockfish_move(chess.Board(), 18).uci() == 'e2e4'
        return engine.play.call_args.args[1].time

    monkeypatch.setattr('chess.engine.SimpleEngine.popen_uci', launch)
    monkeypatch.setattr(shared_alice_serverless, '_handle', move)
    assert shared_alice_serverless.handler({}, None) == pytest.approx(0.15)
    clock.return_value += 60
    assert shared_alice_serverless.handler({}, None) == pytest.approx(0.80)
    assert engine.quit.call_count == 2
    assert remaining() == 3.0


def test_nested_budget_cannot_extend_outer_deadline(monkeypatch):
    clock = Mock(return_value=10.0)
    monkeypatch.setattr('shared_chess.deadline.time.monotonic', clock)
    with budget(2.5):
        clock.return_value = 12.0
        with budget(2.5):
            assert remaining() == pytest.approx(0.5)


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


@pytest.mark.parametrize('startup, expected', [(0.47, 0.18), (0.60, 0.05), (0.68, None)])
def test_cold_start_recalculates_search_after_uci(monkeypatch, startup, expected):
    # 1.4 с уже заняли подключение и транзакции. Старый лимит UCI был 450 мс.
    clock = Mock(return_value=10.0)
    monkeypatch.setattr('shared_chess.deadline.time.monotonic', clock)
    engine = Mock()
    engine.play.return_value.move = chess.Move.from_uci('e2e4')

    def launch(command, *, timeout):
        assert timeout == pytest.approx(0.60)
        clock.return_value += startup
        return engine

    monkeypatch.setattr('chess.engine.SimpleEngine.popen_uci', launch)
    with budget(2.5):
        clock.return_value += 1.4
        if expected is None:
            with pytest.raises(TimeoutError):
                stockfish_move(chess.Board(), 20)
            engine.play.assert_not_called()
        else:
            assert stockfish_move(chess.Board(), 20).uci() == 'e2e4'
            limit = engine.play.call_args.args[1]
            assert limit.time == pytest.approx(expected)
            assert remaining() - limit.time - engine.timeout == pytest.approx(0.35)
    engine.quit.assert_called_once()


@pytest.mark.parametrize(
    'options, preload',
    [({}, True), ({'VOICE_YDB_PERCENT': '25'}, False), ({'VOICE_CLOSED_PILOT': '1'}, False)],
)
def test_cold_import_only_preloads_private_pilot(options, preload):
    # Новый процесс: pytest уже загрузил диалог при сборе тестов.
    pytest.importorskip('ydb')
    env = {k: v for k, v in os.environ.items() if not k.startswith(('VOICE_', 'YDB_'))}
    env.update(SHARED_GAMES_ENABLED='true', SHARED_ALICE_AUTH='dialogs_iam', CHESS_STORAGE='ydb', **options)
    script = """
import sys
from unittest.mock import patch

with patch('subprocess.Popen') as popen:
    import shared_alice_serverless
    from shared_chess.runtime import services

    assert ('ydb' in sys.modules) == (sys.argv[1] == 'True')
    for module in ('shared_chess.alice', 'shared_chess.dialog'):
        assert module not in sys.modules, module
    assert services.cache_info().currsize == 0
    popen.assert_not_called()
"""
    subprocess.run([sys.executable, '-c', script, str(preload)], env=env, check=True, timeout=15)


def test_failed_voice_import_stops_driver_and_can_retry(monkeypatch):
    from shared_chess import runtime

    ydb = pytest.importorskip('ydb')
    monkeypatch.setenv('CHESS_STORAGE', 'ydb')
    monkeypatch.setenv('YDB_ENDPOINT', 'test')
    monkeypatch.setenv('YDB_DATABASE', 'test')
    monkeypatch.setenv('SHARED_GAMES_ENABLED', 'true')
    first, second = Mock(), Mock()
    monkeypatch.setattr(ydb, 'credentials_from_env_variables', Mock())
    monkeypatch.setattr(ydb, 'Driver', Mock(side_effect=[first, second]))
    monkeypatch.setattr(ydb, 'QuerySessionPool', Mock())
    monkeypatch.setattr(runtime, '_load_voice_modules', Mock(side_effect=[ImportError('cold start'), None]))
    runtime.services.cache_clear()
    try:
        with pytest.raises(ImportError):
            runtime.services()
        first.stop.assert_called_once()
        first.wait.assert_not_called()
        repository, _, _ = runtime.services()
        assert repository.driver is second
        assert runtime.services()[0] is repository
        second.wait.assert_called_once()
    finally:
        runtime.services.cache_clear()


def test_slow_uci_startup_still_returns_move_and_closes_process(tmp_path, monkeypatch):
    # A real UCI subprocess, not the global engine mock. The previous 400 ms
    # timeout fails during this startup before it can return any move.
    executable = tmp_path / 'slow_uci.py'
    executable.write_text(
        textwrap.dedent("""\
        import sys
        import time

        for line in sys.stdin:
            command = line.strip()
            if command == 'uci':
                time.sleep(0.55)
                print('option name Skill Level type spin default 1 min 0 max 20', flush=True)
                print('uciok', flush=True)
            elif command == 'isready':
                print('readyok', flush=True)
            elif command.startswith('go'):
                print('bestmove e2e4', flush=True)
            elif command == 'quit':
                break
        """),
        encoding='utf-8',
    )
    engines = []

    def launch(command, **options):
        engine = chess.engine.SimpleEngine.popen(chess.engine.UciProtocol, [sys.executable, str(executable)], **options)
        engines.append(engine)
        return engine

    monkeypatch.setattr('chess.engine.SimpleEngine.popen_uci', launch)
    with budget(2.5):
        assert stockfish_move(chess.Board(), 20).uci() == 'e2e4'
    assert len(engines) == 1
    assert engines[0].returncode.result(timeout=1) == 0


def test_api_voice_budget_includes_authentication(core, monkeypatch):
    from shared_chess.api import ChessApi

    _, service, auth, _ = core
    clock = Mock(return_value=10.0)
    monkeypatch.setattr('shared_chess.deadline.time.monotonic', clock)

    def authenticate(*args):
        clock.return_value = 12.0
        assert remaining() == pytest.approx(0.5)
        return {'owner': 'owner'}

    monkeypatch.setattr(auth, 'authenticate', authenticate)
    status, reply = ChessApi(service, auth).dispatch('POST', '/v1/skill', alice_event(0, ''))
    assert status == 200
    assert reply['response']['text']
    assert remaining() == 3.0  # Context is reset after the request.


def test_caught_voice_engine_failure_is_counted_and_preserves_position(core, monkeypatch):
    _, service, auth, _ = core
    snapshot = start(service)
    service.engine = Mock(side_effect=TimeoutError('UCI startup timed out'))
    counter = Mock()
    monkeypatch.setattr('shared_chess.dialog.emit_counter', counter)
    reply = SharedAlice(service, auth).handle(alice_event(1, 'e2e4'), 'owner')
    assert reply['response']['text']
    assert service.current('owner')['fen'] == snapshot['fen']
    counter.assert_called_once_with('skill.engine.error', tags={'kind': 'TimeoutError'})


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


@pytest.mark.parametrize(
    ('table', 'row', 'removed'),
    [
        ('pairings', {'expires': 999}, True),
        ('pairings', {'expires': 1001}, False),
        ('pairings', {'start': 700, 'count': 5}, True),
        ('pairings', {'start': 701, 'count': 5}, False),
        ('device_sessions', {'expires': 1000}, True),
        ('device_sessions', {'expires': 1001, 'revoked': True}, True),
        ('device_sessions', {'expires': 1001, 'revoked': False}, False),
        ('device_sessions', {'expires': None}, False),
    ],
)
def test_auth_pruning_rechecks_current_record(core, table, row, removed):
    from shared_chess.maintenance import prune_auth_record

    repo, _, _, _ = core
    repo.atomic(lambda tx: tx.put(table, 'auth', 'scanned-key', row))
    assert prune_auth_record(repo, table, 'auth', 'scanned-key', 1000) is removed
    assert repo.atomic(lambda tx: tx.get(table, 'auth', 'scanned-key')) == (None if removed else row)
    with pytest.raises(ValueError):
        prune_auth_record(repo, 'request_guards', 'auth', 'scanned-key', 1000)


def test_import_validation_failure_is_counted_without_writing_player(core, monkeypatch):
    repo, service, _, _ = core
    counter = Mock()
    monkeypatch.setattr('shared_chess.service.emit_counter', counter)
    with pytest.raises(ValueError) as error:
        service.import_legacy('owner', {'board_state': 'invalid-fen', 'user_color': 'WHITE'})
    assert repo.atomic(lambda tx: tx.get('players', 'owner')) is None
    counter.assert_called_once_with('skill.import.error', tags={'kind': type(error.value).__name__})
