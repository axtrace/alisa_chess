import sys
import textwrap
from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import chess
import chess.engine
import pytest
from test_golden_games import make_event

import shared_alice_serverless
from shared_chess import openings, pilot_engine, runtime
from shared_chess.deadline import budget
from shared_chess.dialogs_identity import dialogs_owner
from shared_chess.pilot_engine import PilotEngine
from shared_chess.repository import SQLiteRepository
from shared_chess.state import SharedGameState


@pytest.fixture
def uci(tmp_path, monkeypatch):
    # Реальный дочерний процесс с управляемыми отказами, без бинарника Stockfish.
    script = tmp_path / 'uci.py'
    commands = tmp_path / 'commands'
    script.write_text(
        textwrap.dedent("""\
        import sys
        import time

        with open(sys.argv[1], 'a', buffering=1) as log:
            for line in sys.stdin:
                cmd = line.strip()
                print(cmd, file=log)
                if cmd == 'uci':
                    print('option name Skill Level type spin default 0 min 0 max 20')
                    print('uciok', flush=True)
                elif cmd == 'isready' and sys.argv[2] != 'no-ping':
                    print('readyok', flush=True)
                    if sys.argv[2] == 'stale':
                        sys.argv[2] = 'no-ping'
                elif cmd.startswith('position'):
                    move = 'e7e5' if cmd.endswith('moves e2e4') else 'e2e4'
                elif cmd.startswith('go'):
                    if sys.argv[2] == 'hang':
                        time.sleep(20)
                    print('bestmove ' + move, flush=True)
                elif cmd == 'quit':
                    if sys.argv[2] == 'ignore-quit':
                        time.sleep(20)
                    break
        """),
        encoding='utf-8',
    )
    engines = []
    failures = []

    def launch(cls, command, **kwargs):
        if engines:
            assert engines[-1].returncode.done(), 'Два живых процесса одновременно'
        mode = failures.pop(0) if failures else 'ok'
        args = [sys.executable, str(script), str(commands), mode]
        engine = cls.popen(chess.engine.UciProtocol, args, **kwargs)
        engines.append(engine)
        return engine

    monkeypatch.setattr(chess.engine.SimpleEngine, 'popen_uci', classmethod(launch))
    pilot = PilotEngine()
    try:
        yield pilot, engines, failures, commands
    finally:
        pilot.close()
        for engine in engines:
            assert engine.returncode.done()


def test_reuse_resets_game_skill_and_position(uci):
    pilot, engines, _, commands = uci
    board = chess.Board()
    first = pilot(board, 1)
    assert first.uci() == 'e2e4'
    board.push(first)
    assert pilot(board, 18).uci() == 'e7e5'
    assert pilot(chess.Board(), 1) == first
    assert len(engines) == 1
    assert not engines[0].returncode.done()
    pilot.close()
    pilot.close()
    lines = commands.read_text().splitlines()
    assert lines.count('quit') == 1
    assert lines.count('ucinewgame') == 3
    assert [s for s in lines if s.startswith('position')] == [
        'position startpos',
        'position startpos moves e2e4',
        'position startpos',
    ]
    assert [s.split()[-1] for s in lines if 'Skill Level' in s] == ['1', '18', '1']


@pytest.mark.parametrize('mode', ['stale', 'dead'])
def test_unhealthy_engine_replaced_before_search(uci, mode):
    pilot, engines, failures, commands = uci
    failures.append(mode)
    board = chess.Board()
    pilot(board, 1)
    if mode == 'dead':
        engines[0].close()
        engines[0].returncode.result(timeout=1)
    with budget(2.5):
        assert pilot(board, 1) in board.legal_moves
    assert len(engines) == 2
    assert commands.read_text().count('go movetime') == 2


def test_search_timeout_does_not_repeat_move(uci):
    pilot, engines, failures, commands = uci
    failures.append('hang')
    board = chess.Board()
    with budget(2.5), pytest.raises(TimeoutError):
        pilot(board, 1)
    engines[0].returncode.result(timeout=1)
    assert not board.move_stack and commands.read_text().count('go movetime') == 1
    assert pilot(board, 1) in board.legal_moves
    assert len(engines) == 2


def test_force_stop_when_quit_is_ignored(uci):
    pilot, engines, failures, _ = uci
    failures.append('ignore-quit')
    pilot(chess.Board(), 1)
    pilot.close()
    assert engines[0].returncode.result(timeout=1) != 0


def test_late_start_closed_before_replacement(monkeypatch):
    pilot = PilotEngine()
    ready = Future()
    launch = Mock(return_value=ready)
    monkeypatch.setattr(pilot_engine, '_launch', launch)
    with budget(0.6), pytest.raises(TimeoutError):
        pilot(chess.Board(), 1)
    with pytest.raises(TimeoutError):
        pilot(chess.Board(), 1)
    launch.assert_called_once()
    engine = Mock(returncode=Future())
    ready.set_result(engine)
    engine.close.assert_called_once()
    engine.returncode.set_result(-9)
    pilot.close()


def test_no_start_when_commit_reserve_is_at_risk(_stub_stockfish_engine):
    with budget(0.4), pytest.raises(TimeoutError):
        PilotEngine()(chess.Board(), 1)
    _stub_stockfish_engine.assert_not_called()


@pytest.fixture
def voice_move(monkeypatch, uci, tmp_path):
    pilot, _, _, _ = uci
    monkeypatch.setattr(openings, 'pilot_stockfish', pilot)
    board = chess.Board()
    board.fullmove_number = 16
    snapshot = SharedGameState(initial_fen=board.fen()).legacy_snapshot()
    slots = {'file_to': {'value': 'e'}, 'rank_to': {'value': '4'}}
    event = make_event('е четыре', {'CHESS_MOVE': {'slots': slots}}, user_state=snapshot)
    context = SimpleNamespace(function_name='test-function')
    for key, value in {
        'SHARED_GAMES_ENABLED': 'true',
        'SHARED_ALICE_AUTH': 'dialogs_iam',
        'CHESS_STORAGE': 'ydb',
        'SHARED_DIALOGS_FUNCTION_ID': context.function_name,
        'SHARED_DIALOGS_SKILL_ID': event['session']['skill_id'],
        'YDB_ENDPOINT': 'test',
        'YDB_DATABASE': 'test',
        'YDB_TABLE_PREFIX': 'test_chess_',
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv('VOICE_YDB_PERCENT', raising=False)
    monkeypatch.delenv('VOICE_CLOSED_PILOT', raising=False)
    owner = dialogs_owner(event, context)
    monkeypatch.setenv('SHARED_DIALOGS_ALLOWED_OWNER', owner)
    repo = SQLiteRepository(tmp_path / 'games.sqlite')
    monkeypatch.setattr('shared_chess.ydb_repository.YdbRepository', lambda *args, **kwargs: repo)
    runtime.services.cache_clear()
    yield event, context, owner, repo
    runtime.services.cache_clear()


@pytest.mark.parametrize('production', [False, True])
def test_uci_overlaps_connection_and_import_but_search_waits_for_reservation(voice_move, uci, monkeypatch, production):
    event, context, owner, repo = voice_move
    _, engines, _, commands = uci
    if production:
        monkeypatch.setenv('VOICE_YDB_PERCENT', '50')
        monkeypatch.setenv('VOICE_YDB_OWNER', owner)
        monkeypatch.setenv('YDB_TABLE_PREFIX', 'prod_chess_')
    process_created, imported = Event(), Event()
    transactions = []
    init_engine = chess.engine.SimpleEngine.__init__
    initialize = chess.engine.UciProtocol.initialize
    atomic = repo.atomic

    def on_spawn(self, *args, **kwargs):
        init_engine(self, *args, **kwargs)
        process_created.set()

    async def start(self):
        assert imported.wait(1), 'Запуск должен идти параллельно с импортом'
        await initialize(self)

    def connect(*args, **kwargs):
        assert process_created.is_set(), 'Канал gRPC нельзя создавать одновременно с fork'
        return repo

    def transact(operation):
        result = atomic(operation)
        transactions.append(operation.__name__)
        if operation.__name__ == 'reserve':
            assert result['game']['revision'] == 1
            imported.set()
            assert not commands.exists() or 'go movetime' not in commands.read_text()
        return result

    monkeypatch.setattr(chess.engine.SimpleEngine, '__init__', on_spawn)
    monkeypatch.setattr(chess.engine.UciProtocol, 'initialize', start)
    monkeypatch.setattr('shared_chess.ydb_repository.YdbRepository', connect)
    monkeypatch.setattr(repo, 'atomic', transact)
    reply = shared_alice_serverless.handler(event, context)
    assert transactions == ['reserve', 'commit']
    assert reply['user_state_update']['game_ref']['revision'] == 2
    assert runtime.services()[1].current(owner)['history_san'] == ['e4', 'e5']
    monkeypatch.setattr(repo, 'atomic', atomic)
    assert shared_alice_serverless.handler(event, context) == reply
    assert len(engines) == 1
    assert commands.read_text().count('go movetime') == 1


@pytest.mark.parametrize('case', ['book', 'repeat', 'duplicate', 'illegal', 'help', 'closed', 'legacy'])
def test_no_speculative_launch_for_other_requests(voice_move, uci, monkeypatch, case):
    event, context, _, _ = voice_move
    if case == 'book':
        event['state']['user']['game_state']['board_state'] = chess.STARTING_FEN
    if case == 'repeat':
        event['request']['nlu']['intents']['YANDEX.REPEAT'] = {}
    if case == 'duplicate':
        event['state']['session'] = {'last_message_id': 0, 'previous_response': {'text': 'Дубль'}}
    if case == 'illegal':
        event['request']['nlu']['intents']['CHESS_MOVE']['slots']['rank_to']['value'] = '6'
    if case == 'help':
        event['request'] = {'command': 'помощь', 'nlu': {'intents': {'YANDEX.HELP': {}}}}
    if case == 'closed':
        monkeypatch.setenv('VOICE_CLOSED_PILOT', '1')
    if case == 'legacy':
        monkeypatch.setenv('SHARED_DIALOGS_ALLOWED_OWNER', 'different')
        monkeypatch.setattr('alice_serverless.handler', lambda *_: {'legacy': True})
    launch = Mock(side_effect=AssertionError('Не нужен запуск'))
    monkeypatch.setattr(pilot_engine, '_launch', launch)
    shared_alice_serverless.handler(event, context)
    launch.assert_not_called()


def pending_start(monkeypatch, ready):
    def launch(timeout, spawned):
        spawned.set()
        return ready

    mocked = Mock(side_effect=launch)
    monkeypatch.setattr(pilot_engine, '_launch', mocked)
    return mocked


def test_failed_connection_discards_late_start_without_waiting(voice_move, uci, monkeypatch):
    event, context, _, _ = voice_move
    ready = Future()
    launch = pending_start(monkeypatch, ready)
    monkeypatch.setattr('shared_chess.ydb_repository.YdbRepository', Mock(side_effect=TimeoutError()))
    reply = shared_alice_serverless.handler(event, context)
    assert reply['user_state_update'] == event['state']['user']
    launch.assert_called_once()
    engine = Mock(returncode=Future())
    ready.set_result(engine)
    engine.play.assert_not_called()
    engine.close.assert_called_once()
    engine.returncode.set_result(-9)


def test_stalled_spawn_does_not_open_grpc_and_late_process_is_closed(voice_move, monkeypatch):
    event, context, _, _ = voice_move
    ready = Future()
    monkeypatch.setattr(pilot_engine, '_launch', Mock(return_value=ready))
    connect = Mock()
    monkeypatch.setattr('shared_chess.ydb_repository.YdbRepository', connect)
    with budget(0.65):
        reply = shared_alice_serverless.handler(event, context)
    connect.assert_not_called()
    assert reply['user_state_update'] == event['state']['user']
    engine = Mock(returncode=Future())
    ready.set_result(engine)
    engine.close.assert_called_once()
    engine.returncode.set_result(-9)


def test_slow_storage_cannot_extend_start_deadline_or_spend_commit_reserve(monkeypatch):
    pilot = PilotEngine()
    ready = Future()
    pending_start(monkeypatch, ready)
    with budget(2.5), pilot.prepare(lambda: True), budget(0.45), pytest.raises(TimeoutError):
        pilot(chess.Board(), 1)
    engine = Mock(returncode=Future())
    ready.set_result(engine)
    engine.close.assert_called_once()
    engine.returncode.set_result(-9)
    pilot.close()


def test_stale_snapshot_does_not_override_book_or_keep_unused_engine(voice_move, uci, monkeypatch):
    event, context, owner, _ = voice_move
    _, service, _ = runtime.services()
    # В БД уже есть начальная позиция, а подсказка Диалогов вне книги.
    service.import_legacy(owner, SharedGameState().legacy_snapshot())
    engine = Mock(returncode=Future())
    engine.close.side_effect = lambda: engine.returncode.set_result(0)
    ready = Future()
    ready.set_result(engine)
    launch = Mock(return_value=ready)
    monkeypatch.setattr(pilot_engine, '_launch', launch)
    reply = shared_alice_serverless.handler(event, context)
    assert reply['user_state_update']['game_ref']['revision'] == 2
    assert len(service.current(owner)['history_san']) == 2
    launch.assert_called_once()
    engine.play.assert_not_called()
    engine.close.assert_called_once()
