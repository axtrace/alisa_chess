import logging

import texts
from metrics import emit_counter
from move_extractor import MoveExtractor
from position_query import turn_prompt
from request_validators.intent_validator import IntentValidator
from skill_state import SkillState
from text_preparer import TextPreparer
from tts_builder import TtsBuilder

from .base_handler import BaseHandler

logger = logging.getLogger(__name__)


class WaitingMoveHandler(BaseHandler):
    """Обработчик состояния ожидания хода пользователя."""

    def __init__(self, game, request):
        super().__init__(game, request)
        self.move_ext = MoveExtractor()
        self.intent_validator = IntentValidator(request)
        self.text_preparer = TextPreparer()

    def handle(self):
        """Обрабатывает запрос в состоянии ожидания хода."""
        logger.debug(f'WaitingMoveHandler.handle. Запрос: {self.request}')

        user_color = self.game.get_user_color()
        board_before_turn = self.game.board.copy(stack=True)
        last_move_before_turn = self.game.get_last_move()

        # Обработка и выполнение хода пользователя
        user_moves, reason_type = self._handle_user_move()

        # Если вернулась какая-то причина, то обрабатываем её (ход некорректен)
        if reason_type != 'OK':
            logger.info(f'WaitingMoveHandler.handle. reason_type: {reason_type}')
            return self._reason_handler(reason_type, user_moves)

        # Если причина не вернулась и вернулся список ходов, то выбираем первый
        if isinstance(user_moves, list):
            user_move = user_moves[0]
        else:
            user_move = user_moves

        # Если игра после хода ПОЛЬЗОВАТЕЛЯ закончилась, то говорим об этом
        game_state = self._check_game_state(current_move=user_move, prev_turn=user_color)
        if game_state:
            self.game.prev_board = board_before_turn.fen()
            self.game.prev_last_move = last_move_before_turn
            return game_state

        # Делаем один ход компьютера. Если движок не ответил, откатываем всю
        # пару ходов, чтобы следующий запрос снова обрабатывался как ход игрока.
        comp_color = (
            self.game.who()
        )  # who возвращает сторону, которая делает ход. До хода компьютера - это и есть сторона компьютера
        try:
            comp_move = self.game.comp_move()
            if not comp_move:
                raise RuntimeError('Stockfish не вернул ход')
        except Exception:
            self.game.board = board_before_turn
            self.game.last_move = last_move_before_turn
            logger.warning('Ход игрока отменён из-за ошибки Stockfish; состояние партии восстановлено')
            raise

        self.game.prev_board = board_before_turn.fen()
        self.game.prev_last_move = last_move_before_turn

        # Если игра после хода КОМПЬЮТЕРА закончилась, то говорим об этом
        game_state = self._check_game_state(current_move=comp_move, prev_turn=comp_color)
        if game_state:
            return game_state

        text = self.game.get_board(move_pair=(user_move, comp_move))
        tts = self.text_preparer.move_summary(user_move, comp_move, user_color)
        return self.say(text, tts=tts)

    def _handle_user_move(self):
        """Обрабатывает ход пользователя.

        Returns:
            str: Ход пользователя или None, если ход некорректен
        """
        matching_moves, extracted_move = self.move_ext.extract_move(self.request, self.game.board)

        if extracted_move is None:
            return None, 'NOT_DEFINED'
        elif not matching_moves:
            return extracted_move, 'INVALID'
        elif len(matching_moves) > 1:
            return matching_moves, 'AMBIGUOUS'

        user_move = matching_moves[0]

        # Делаем ход
        try:
            self.game.user_move(user_move)
        except ValueError:
            return user_move, 'INVALID'

        logger.info(f'WaitingMoveHandler._handle_user_move. Ход сделан: {user_move}')
        emit_counter('skill.move.ok')
        return user_move, 'OK'

    def _check_game_state(self, current_move, prev_turn=''):
        """Проверяет состояние игры после хода.

        Args:
            current_move: Текущий ход
            previous_move: Предыдущий ход (опционально)

        Returns:
            str: Ответ с описанием состояния или None, если игра продолжается
        """
        # Проверяем на недостаточность материала
        if self.game.is_insufficient_material():
            self.game.set_skill_state(SkillState.GAME_OVER)
            text, text_tts = self.prep_text_to_say(
                comp_move=current_move, prev_turn=prev_turn, text_to_show=self.game.get_board(), text_to_say=''
            )
            text += '\n' + texts.insufficient_material_text
            text_tts += '\n' + texts.insufficient_material_text
            return self.say(text, tts=text_tts)

        # Проверяем на пятикратное повторение
        if self.game.is_fivefold_repetition():
            self.game.set_skill_state(SkillState.GAME_OVER)
            text, text_tts = self.prep_text_to_say(
                comp_move=current_move, prev_turn=prev_turn, text_to_show=self.game.get_board(), text_to_say=''
            )
            text += '\n' + texts.fivefold_repetition_text
            text_tts += '\n' + texts.fivefold_repetition_text
            return self.say(text, tts=text_tts)

        # Проверяем на троекратное повторение (правило ничьей по требованию)
        if self.game.can_claim_threefold_repetition():
            self.game.set_skill_state(SkillState.GAME_OVER)
            text, text_tts = self.prep_text_to_say(
                comp_move=current_move, prev_turn=prev_turn, text_to_show=self.game.get_board(), text_to_say=''
            )
            text += '\n' + texts.threefold_repetition_text
            text_tts += '\n' + texts.threefold_repetition_text
            return self.say(text, tts=text_tts)

        # Проверяем на правило 50 ходов
        if self.game.can_claim_fifty_moves():
            self.game.set_skill_state(SkillState.GAME_OVER)
            text, text_tts = self.prep_text_to_say(
                comp_move=current_move, prev_turn=prev_turn, text_to_show=self.game.get_board(), text_to_say=''
            )
            text += '\n' + texts.fifty_moves_text
            text_tts += '\n' + texts.fifty_moves_text
            return self.say(text, tts=text_tts)

        # Проверяем на мат
        if self.game.is_checkmate():
            self.game.set_skill_state(SkillState.GAME_OVER)
            text, text_tts = self.prep_text_to_say(
                comp_move=current_move, prev_turn=prev_turn, text_to_show=self.game.get_board(), text_to_say=''
            )
            text += '\n' + texts.checkmate_text
            text_tts += '\n' + texts.checkmate_text
            text_tts = TtsBuilder.with_sound_prefix(TtsBuilder.SOUND_GAME_WIN, text_tts)
            return self.say(text, tts=text_tts)

        # Проверяем на пат
        if self.game.is_stalemate():
            self.game.set_skill_state(SkillState.GAME_OVER)
            text, text_tts = self.prep_text_to_say(
                comp_move=current_move, prev_turn=prev_turn, text_to_show=self.game.get_board(), text_to_say=''
            )
            text += '\n' + texts.stalemate_text
            text_tts += '\n' + texts.stalemate_text
            return self.say(text, tts=text_tts)

        return None

    def _unmake_handler(self):
        """Обрабатывает отмену последнего хода."""
        if self.game.undo_move():
            text, text_tts = self.text_preparer.say_your_move('', '', '', '', self.game.get_board(), '')
            return self.say(text, tts=text_tts)
        return self.say(texts.undo_unavailable)

    def _reason_handler(self, reason_type, user_move):
        """Обрабатывает причину некорректного хода."""
        logger.info(f'WaitingMoveHandler._reason_handler. reason_type: {reason_type}, user_move: {user_move}')
        emit_counter('skill.move.' + reason_type.lower())
        if reason_type == 'NOT_DEFINED':
            command_text = self.request.get('request', {}).get('command', '')
            if command_text.strip().lower() in ('пеш', 'пешка'):
                return self.say('Повторите ход целиком. Назовите пешку и клетку, например «пешка дэ четыре».')
            text, text_tts = self.text_preparer.say_do_not_get(command_text=command_text)
            return self.say(text, tts=text_tts)
        if reason_type == 'INVALID':
            text, text_tts = self.text_preparer.say_not_legal_move(
                user_move=user_move, board=self.game.board, last_move=self.game.get_last_move()
            )
            prompt = turn_prompt(self.game.get_user_color(), self.game.board)
            if prompt:
                text += '\n' + prompt
                text_tts += '\n' + prompt
            return self.say(text, tts=text_tts)
        if reason_type == 'AMBIGUOUS':
            text, text_tts = self.text_preparer.say_ambiguous_move(moves=user_move)

            return self.say(text, tts=text_tts)
