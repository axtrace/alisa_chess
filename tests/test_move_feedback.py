from unittest.mock import Mock

import chess
import pytest

from game import Game
from handlers.special_intent_handler import SpecialIntentHandler
from handlers.waiting_move_handler import WaitingMoveHandler
from skill_state import SkillState
from text_preparer import TextPreparer


def pawn_request(square):
    slots = {'piece': {'value': 'пешка'}, 'file_to': {'value': square[0]}, 'rank_to': {'value': square[1]}}
    return {'request': {'command': 'пешка ' + square, 'nlu': {'intents': {'CHESS_MOVE': {'slots': slots}}}}}


def test_duo_max_game():
    with Game() as game:
        game.set_user_color('WHITE')
        game.set_skill_state(SkillState.WAITING_MOVE)
        game._engine = Mock()
        game._engine.play.side_effect = [Mock(move=chess.Move.from_uci(uci)) for uci in ('e7e6', 'a7a5')]
        first = WaitingMoveHandler(game, pawn_request('d4')).handle()
        assert first['tts'] == 'Вы сходили дэ 4.\nЯ отвечаю е 6.\nВаш ход белыми.'
        position = game.board.fen()
        fragment = WaitingMoveHandler(game, {'request': {'command': 'пеш'}}).handle()
        assert 'Повторите ход целиком' in fragment['tts']
        for _ in range(2):
            rejected = WaitingMoveHandler(game, pawn_request('d4')).handle()
            assert 'Ход d4 невозможен. Ваша пешка уже стоит на d4.' in rejected['text']
            assert 'Ход дэ 4 невозможен. Ваша пешка уже стоит на дэ 4.' in rejected['tts']
            assert 'Мой последний ход — е 6.' in rejected['tts']
            assert game.board.fen() == position
        second = WaitingMoveHandler(game, pawn_request('b4')).handle()
        lines = second['text'].split('\n')
        assert len(lines) == 9
        assert lines[3].endswith('   Вы (белые) — b4.')
        assert lines[4].endswith('   Я — a5.')
        assert lines[6].endswith('   Ваш ход!')
        assert lines[8] == '  a b c d e f g h'
        assert second['tts'] == 'Вы сходили бэ 4.\nЯ отвечаю а 5.\nВаш ход белыми.'
        assert game._engine.play.call_count == 2


@pytest.mark.parametrize('command', ['мы за белых или за чёрных?', 'чей ход'])
def test_color_question(command):
    with Game() as game:
        game.set_user_color('BLACK')
        game.set_skill_state(SkillState.WAITING_MOVE)
        game.board.push_san('e4')
        result = SpecialIntentHandler(game, {'request': {'command': command}}).handle()
        assert result['text'] == result['tts'] == 'Вы играете чёрными. Ваш ход.'
        assert game.board.ply() == 1


@pytest.mark.parametrize(
    'move,reason',
    [
        ('Ne2', 'На e2 стоит ваша фигура.'),
        ('d3d4', 'На d3 нет фигуры.'),
        ('a7a6', 'На a7 стоит фигура соперника.'),
        ('pd5', 'Ни одна ваша пешка не может дойти до d5 за один ход.'),
        ('Nh6', 'Попробуйте другой ход.'),
    ],
)
def test_invalid_move(move, reason):
    text, tts = TextPreparer().say_not_legal_move(move, board=chess.Board())
    assert reason in text
    assert 'pd5' not in text
    assert 'd5' not in tts


def test_pinned_pawn():
    board = chess.Board('7k/8/8/8/8/8/r2PK3/8 w - - 0 1')
    text, tts = TextPreparer().say_not_legal_move('pd3', board=board)
    assert 'король окажется под шахом' in text
    assert 'король окажется под шахом' in tts


@pytest.mark.parametrize('color,move,blocker', [('w', 'pd4', 'd3'), ('b', 'pd5', 'd6')])
def test_blocked_pawn(color, move, blocker):
    board = chess.Board(f'7k/3p4/3n4/8/8/3N4/3P4/K7 {color} - - 0 1')
    text, tts = TextPreparer().say_not_legal_move(move, board=board)
    assert f'Пешке мешает фигура на {blocker}.' in text
    assert f'Пешке мешает фигура на дэ {blocker[1]}.' in tts


def test_black_gets_check_in_side_caption_and_voice_once():
    with Game() as game:
        game.set_user_color('BLACK')
        game.set_skill_state(SkillState.WAITING_MOVE)
        game.board.push_san('e4')
        game._engine = Mock()
        game._engine.play.return_value.move = chess.Move.from_uci('f1b5')
        result = WaitingMoveHandler(game, pawn_request('d5')).handle()
        lines = result['text'].split('\n')
        assert len(lines) == 9
        assert lines[3].endswith('Вы (чёрные) — d5.')
        assert lines[4].endswith('Я — Bb5+.')
        assert lines[6].endswith('Шах! Ваш ход!')
        assert lines[8] == '  h g f e d c b a'
        assert result['tts'] == 'Вы сходили дэ 5.\nЯ отвечаю Слон бэ 5 шах.\nВаш ход чёрными.'
        assert game.get_board().endswith('— Шах!\n')
