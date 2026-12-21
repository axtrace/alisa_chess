from unittest.mock import Mock

import chess
import pytest
from test_shared_chess import alice_event, start

from shared_chess import openings, runtime
from shared_chess.alice import SharedAlice
from shared_chess.repository import SQLiteRepository
from shared_chess.service import stockfish_move


@pytest.fixture
def pilot(monkeypatch, tmp_path):
    repo = SQLiteRepository(tmp_path / 'pilot.sqlite')
    monkeypatch.setattr('shared_chess.ydb_repository.YdbRepository', lambda *args, **kwargs: repo)
    monkeypatch.setenv('SHARED_GAMES_ENABLED', 'true')
    monkeypatch.setenv('CHESS_STORAGE', 'ydb')
    monkeypatch.setenv('SHARED_ALICE_AUTH', 'dialogs_iam')
    monkeypatch.setenv('YDB_ENDPOINT', 'test')
    monkeypatch.setenv('YDB_DATABASE', 'test')
    monkeypatch.setenv('YDB_TABLE_PREFIX', 'test_chess_')
    monkeypatch.delenv('VOICE_YDB_PERCENT', raising=False)
    monkeypatch.delenv('VOICE_CLOSED_PILOT', raising=False)
    runtime.services.cache_clear()
    yield
    runtime.services.cache_clear()


@pytest.mark.parametrize(
    'config',
    [
        {'VOICE_YDB_PERCENT': '25'},
        {'VOICE_CLOSED_PILOT': '1'},
        {'YDB_TABLE_PREFIX': 'prod_chess_'},
        {'SHARED_GAMES_ENABLED': 'false'},
    ],
)
def test_other_routes_keep_stockfish(pilot, monkeypatch, config):
    for key, value in config.items():
        monkeypatch.setenv(key, value)
    assert runtime.services()[1].engine is stockfish_move


def test_book_reply_survives_retry_repeat_and_undo(pilot, monkeypatch, _stub_stockfish_engine):
    _, service, auth = runtime.services()
    alice = SharedAlice(service, auth)
    initial = start(service, skill_level=18)
    user = alice.handle(alice_event(0, 'покажи доску'), 'owner')['user_state_update']
    event = alice_event(1, 'e2e4', user)
    first = alice.handle(event, 'owner')
    snapshot = service.current('owner')
    assert snapshot['history_san'][0] == 'e4'
    assert snapshot['history_san'][1] in ('c5', 'e5', 'e6')
    assert snapshot['skill_level'] == 18
    monkeypatch.setattr(openings, 'book_move', lambda *a: pytest.fail('Дубль не должен выбирать ход снова'))
    assert alice.handle(event, 'owner') == first
    repeat = alice.handle(alice_event(2, 'повтори', first['user_state_update'], first['session_state']), 'owner')
    assert repeat['response'] == first['response']
    undo = alice_event(3, 'отмени ход', first['user_state_update'], repeat['session_state'])
    undo['request']['nlu']['intents'] = {'UNDO': {}}
    alice.handle(undo, 'owner')
    assert service.current('owner')['fen'] == initial['fen']
    _stub_stockfish_engine.assert_not_called()


def test_first_move_for_black_player_uses_book(pilot, _stub_stockfish_engine):
    _, service, auth = runtime.services()
    event = alice_event(0, 'черные', {'game_state': {'skill_state': 'WAITING_COLOR'}})
    event['request']['nlu']['intents'] = {'BLACK_WORD': {}}
    reply = SharedAlice(service, auth).handle(event, 'owner')
    assert reply['user_state_update']['game_state']['user_color'] == 'BLACK'
    assert service.current('owner')['history_san'] in (['d4'], ['e4'])
    _stub_stockfish_engine.assert_not_called()


@pytest.mark.parametrize('level', range(1, 21))
def test_opening_for_both_sides_and_defense_against_mate(level):
    board = chess.Board()
    for move in ('e4', 'e5', 'Qh5', 'Nc6', 'Bc4'):
        if board.ply() < 2:
            assert openings.book_move(board, level) in board.legal_moves
        board.push_san(move)
    board.push(openings.book_move(board, level))
    for reply in board.legal_moves:
        board.push(reply)
        assert not board.is_checkmate()
        board.pop()


@pytest.mark.parametrize('line', ['h4 a5 h5', 'e4 e5 Nf3 Nc6 Bc4 Nf6', ''])
def test_fallback_keeps_level_and_position(tmp_path, monkeypatch, line):
    board = chess.Board()
    for move in line.split():
        board.push_san(move)
    if not line:
        monkeypatch.setattr(openings, 'BOOKS', tmp_path)
        (tmp_path / '2100.bin').write_bytes(b'invalid')
    before = board.fen()
    engine = Mock(return_value=next(iter(board.legal_moves)))
    monkeypatch.setattr(openings, 'stockfish_move', engine)
    assert openings.opening_or_stockfish(board, 19) == engine.return_value
    engine.assert_called_once_with(board, 19)
    assert board.fen() == before
