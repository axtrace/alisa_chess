import logging
import re

import chess

import texts
from speaker import Speaker

logger = logging.getLogger(__name__)


class TextPreparer:
    """
    Class for prepare text for show and text for speak from text.py
    """

    def __init__(self):
        self.speaker = Speaker()

    def say_do_not_get(self, command_text):
        not_get = texts.not_get_move.format(command_text)
        not_get_tts = not_get
        return not_get, not_get_tts

    def say_your_move(self, comp_move='', prev_turn='', text_to_show='', text_to_say='', lang='ru'):
        # form speech for your move

        # logger.info(f"say_your_move received: comp_move={comp_move}, prev_turn={prev_turn}, text_to_show={text_to_show}, text_to_say={text_to_say}")  # Отладочный вывод

        text = text_to_show if text_to_show else ''
        text_tts = text_to_say if text_to_say else ''

        move_to_say = self.speaker.say_move(comp_move, lang) if comp_move else ''
        prev_turn_tts = self.speaker.say_turn(prev_turn, lang) if prev_turn else ''

        if prev_turn:
            text = f'{prev_turn_tts} пошли {comp_move}.\n\n{text}'
            text_tts = f'{prev_turn_tts} пошли {move_to_say}.' + '\n' + text_tts

        return text, text_tts

    def say_repeat_last_move(self, last_move):
        text = texts.repeat_last_move.format(last_move)
        text_tts = self.speaker.say_move(last_move)
        return text, text_tts

    def move_summary(self, user_move, comp_move, user_color):
        color = 'чёрными' if user_color == 'BLACK' else 'белыми'
        played = self.speaker.say_move(user_move)
        reply = self.speaker.say_move(comp_move)
        return f'Вы сходили {played}.\nЯ отвечаю {reply}.\nВаш ход {color}.'

    def say_not_legal_move(self, user_move='', text_to_show='', text_to_say='', *, board=None, last_move=''):
        if not user_move:
            return text_to_show, text_to_say
        move = user_move.removeprefix('p').removeprefix('P')
        reason = self._illegal_reason(board, move)
        text = texts.not_legal_move.strip().format(move, reason)
        tts = re.sub(r'[a-h][1-8]', lambda m: self.speaker.say_move(m[0]), reason)
        tts = texts.not_legal_move.strip().format(self.speaker.say_move(move), tts)
        if last_move:
            text += f' Мой последний ход — {last_move}.'
            tts += f' Мой последний ход — {self.speaker.say_move(last_move)}.'
        return text_to_show + text, text_to_say + tts

    @staticmethod
    def _illegal_reason(board, move):
        # Объясняем только то, что можно проверить по текущей позиции.
        if board is None:
            return 'Попробуйте другой ход.'
        match = re.fullmatch(r'([KQRBN]?)([a-h][1-8])?([a-h][1-8])', move)
        if match:
            piece, origin, target = match.groups()
            dest = chess.parse_square(target)
            occupant = board.piece_at(dest)
            if occupant and occupant.color == board.turn:
                if not piece and occupant.piece_type == chess.PAWN:
                    return f'Ваша пешка уже стоит на {target}.'
                return f'На {target} стоит ваша фигура.'
            source = chess.parse_square(origin) if origin else None
            if source is not None:
                if not board.piece_at(source):
                    return f'На {origin} нет фигуры.'
                if board.color_at(source) != board.turn:
                    return f'На {origin} стоит фигура соперника.'
            for candidate in board.generate_pseudo_legal_moves(to_mask=chess.BB_SQUARES[dest]):
                if source is not None and candidate.from_square != source:
                    continue
                symbol = chess.piece_symbol(board.piece_type_at(candidate.from_square)).upper()
                if symbol == (piece or 'P') and board.is_into_check(candidate):
                    return 'После этого хода ваш король окажется под шахом.'
            if not piece and not origin and not occupant and dest != board.ep_square:
                step = 8 if board.turn == chess.WHITE else -8
                pawns = board.pieces(chess.PAWN, board.turn)
                behind = dest - step
                if behind not in range(64) or behind not in pawns:
                    start = dest - 2 * step
                    home_rank = 1 if board.turn == chess.WHITE else 6
                    if start not in range(64) or chess.square_rank(start) != home_rank or start not in pawns:
                        return f'Ни одна ваша пешка не может дойти до {target} за один ход.'
                    if board.piece_at(behind):
                        return f'Пешке мешает фигура на {chess.square_name(behind)}.'
            if occupant and not piece and not origin and not (board.attackers(board.turn, dest) & board.pawns):
                return 'Пешка берёт фигуры только по диагонали. Ни одна ваша пешка не атакует эту клетку.'
        if board.is_check():
            return 'Вашему королю объявлен шах. Защитите короля.'
        return 'Попробуйте другой ход.'

    @staticmethod
    def say_choose_color():
        text = texts.choose_turn_text
        text_tts = text
        return text, text_tts

    @staticmethod
    def say_undo_unavailable():
        text = texts.undo_unavailable.strip()
        text_tts = text
        return text, text_tts

    @staticmethod
    def say_help_text():

        text = texts.help_text_intro
        text_tts = texts.help_text_intro

        text += texts.names_for_pieces.format('', '', '', '', '')
        text_tts += texts.names_for_pieces.format('sil <[70]>', 'sil <[60]>', 'sil <[60]>', 'sil <[60]>', 'sil <[60]>')

        text += texts.coord_rules.format('Слон d3')
        text_tts += texts.coord_rules.format('Слон дэ 3')

        text += texts.undo_unavailable
        text_tts += texts.undo_unavailable

        text += texts.engine_info
        text_tts += texts.engine_info

        return text, text_tts

    def say_ambiguous_move(self, moves):
        text = texts.ambiguous_move
        text_tts = texts.ambiguous_move
        for m in moves:
            text += f'{m}\n'
            text_tts += self.speaker.say_move(m)
        return text, text_tts
