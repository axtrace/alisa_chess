"""Локальные дебютные книги тестового голосового навыка."""

import logging
from pathlib import Path

from shared_chess.pilot_engine import pilot_stockfish

logger = logging.getLogger(__name__)
BOOKS = Path(__file__).with_name('books')
# Лимит для каждой стороны: 0 отключает книгу, в файлах есть до 15 ходов.
BOOK_MOVES = 10
# Те же группы, что и у лимитов Game.set_skill_level. Это не перевод Skill Level в Elo.
BANDS = ((5, 900), (7, 1100), (10, 1400), (15, 1600), (17, 1900), (20, 2100))


def book_move(board, level):
    if board.ply() >= 2 * BOOK_MOVES or not 1 <= level <= 20 or board.chess960:
        return None
    from chess.polyglot import open_reader

    rating = next(rating for highest, rating in BANDS if level <= highest)
    try:
        with open_reader(BOOKS / f'{rating}.bin') as reader:
            # Передаём доску, а не только ключ: python-chess отфильтрует нелегальные ходы.
            return reader.weighted_choice(board).move
    except IndexError:
        return None
    except OSError as error:
        logger.warning('Не удалось прочитать дебютную книгу %s: %s', rating, type(error).__name__)
        return None


def opening_or_stockfish(board, level):
    move = book_move(board, level)
    return move if move is not None else pilot_stockfish(board, level)
