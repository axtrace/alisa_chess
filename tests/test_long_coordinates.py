import chess
import pytest

from move_extractor import MoveExtractor

# Позиция облачного замера из docs/stockfish-cold-start.md после 15...Bg4.
MARSHALL_FEN = 'r4rk1/5ppp/p1pb4/1p1n4/3P2b1/1BP1B1Pq/PP3P1P/RN1QR1K1 w - - 3 16'


def matches(board, command, slots=None):
    intents = {'CHESS_MOVE': {'slots': {key: {'value': value} for key, value in slots.items()}}} if slots else {}
    request = {'request': {'command': command, 'nlu': {'intents': intents}}}
    return MoveExtractor().extract_move(request, board)[0]


@pytest.mark.parametrize(
    'command', ['d1d3', 'd1 d3', 'd1-d3', 'с d1 на d3', 'дэ один дэ три', 'ферзь d3', 'ферзь с d1 на d3']
)
def test_marshall(command):
    assert matches(chess.Board(MARSHALL_FEN), command) == ['Qd3']


def test_intent_coordinates():
    board = chess.Board(MARSHALL_FEN)
    dest = dict(file_to='d', rank_to='3')
    assert matches(board, '', dict(dest, file_from='d', rank_from='1')) == ['Qd3']
    assert matches(board, 'd1d3', dest) == ['Qd3']
    assert matches(board, 'ферзь с d2 на d3', dict(dest, piece='ферзь')) == []


@pytest.mark.parametrize('command', ['ферзь с d2 на d3', 'ладья с d1 на d3', 'пешка d1d3', 'd1d5'])
def test_no_fallback(command):
    assert matches(chess.Board(MARSHALL_FEN), command) == []


@pytest.mark.parametrize(
    ('fen', 'command', 'uci'),
    [
        (chess.STARTING_FEN, 'e2e4', 'e2e4'),
        (chess.STARTING_FEN, 'g1f3', 'g1f3'),
        (MARSHALL_FEN, 'e1f1', 'e1f1'),
        (MARSHALL_FEN, 'b3d5', 'b3d5'),
        (MARSHALL_FEN, 'g1h1', 'g1h1'),
        ('4k3/8/8/8/8/8/8/R3K2R w KQ - 0 1', 'e1g1', 'e1g1'),
        ('4k3/8/8/8/8/8/8/R3K2R w KQ - 0 1', 'e1c1', 'e1c1'),
        ('4k3/8/8/8/8/8/8/1N2KN2 w - - 0 1', 'f1d2', 'f1d2'),
        ('4k3/P7/8/8/8/8/8/4K3 w - - 0 1', 'a7a8', 'a7a8q'),
        ('4k3/P7/8/8/8/8/8/4K3 w - - 0 1', 'a7a8n', 'a7a8n'),
        ('4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 2', 'e5d6', 'e5d6'),
    ],
)
def test_long_move(fen, command, uci):
    board = chess.Board(fen)
    assert matches(board, command) == [board.san(board.parse_uci(uci))]
