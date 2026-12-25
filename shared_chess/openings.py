"""Локальные дебютные книги голосового навыка с YDB."""

import logging
from pathlib import Path

import chess

from move_extractor import MoveExtractor
from shared_chess.moves import extract_move
from shared_chess.pilot_engine import pilot_stockfish
from skill_state import SkillState

logger = logging.getLogger(__name__)
BOOKS = Path(__file__).with_name('books')
# Лимит для каждой стороны: 0 отключает книгу, в файлах есть до 15 ходов.
BOOK_MOVES = 10
# Те же группы, что и у лимитов Game.set_skill_level. Это не перевод Skill Level в Elo.
BANDS = ((5, 900), (7, 1100), (10, 1400), (15, 1600), (17, 1900), (20, 2100))


def book_move(board, level, *, probe=False):
    if board.ply() >= 2 * BOOK_MOVES or not 1 <= level <= 20 or board.chess960:
        return None
    from chess.polyglot import open_reader

    rating = next(rating for highest, rating in BANDS if level <= highest)
    try:
        with open_reader(BOOKS / f'{rating}.bin') as reader:
            # Передаём доску, а не только ключ: python-chess отфильтрует нелегальные ходы.
            if probe:
                # Не расходуем случайный выбор на неподтверждённую позицию.
                return next(reader.find_all(board)).move
            return reader.weighted_choice(board).move
    except (IndexError, StopIteration):
        return None
    except OSError as error:
        logger.warning('Не удалось прочитать дебютную книгу %s: %s', rating, type(error).__name__)
        return None


def needs_stockfish(snapshot, request):
    """Прогноз по снимку Диалогов. После чтения YDB ход проверяется заново."""
    if not snapshot or snapshot.get('skill_state') != SkillState.WAITING_MOVE:
        return False
    intents = request.get('nlu', {}).get('intents', {})
    if intents and 'CHESS_MOVE' not in intents:
        return False
    board = chess.Board(snapshot['board_state'])
    if not board.is_valid() or snapshot.get('user_color') != ('WHITE' if board.turn else 'BLACK'):
        return False
    matches, extracted = MoveExtractor().extract_move({'request': request}, board)
    if extracted is None and not intents:
        try:
            board.push(extract_move(board, request.get('command', '')))
        except ValueError:
            return False
    elif matches and len(matches) == 1:
        board.push_san(matches[0])
    else:
        return False
    return not board.is_game_over() and book_move(board, snapshot['skill_level'], probe=True) is None


def opening_or_stockfish(board, level):
    move = book_move(board, level)
    return move if move is not None else pilot_stockfish(board, level)
