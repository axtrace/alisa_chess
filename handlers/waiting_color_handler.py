import logging

import texts
from move_extractor import MoveExtractor
from position_query import turn_prompt
from skill_state import SkillState

from .base_handler import BaseHandler

logger = logging.getLogger(__name__)


class WaitingColorHandler(BaseHandler):
    """Обработчик состояния ожидания выбора цвета."""

    def __init__(self, game, request):
        super().__init__(game, request)
        self.move_ext = MoveExtractor()

    def handle(self):
        """Обрабатывает запрос в состоянии ожидания выбора цвета."""
        logger.info(f'WaitingColorHandler. handle. Запрос: {self.request}')
        is_color_defined, user_color = self.move_ext.extract_color(self.request)
        if not is_color_defined:
            return self.say(texts.not_get_turn_text)

        self.game.set_user_color(user_color)
        self.game.set_skill_state(SkillState.WAITING_MOVE)

        opening = self.game.comp_move() if user_color == 'BLACK' else ''
        prompt = turn_prompt(user_color, self.game.board) + ' ' + texts.first_move_prompt_text.strip()
        text = tts = prompt
        if opening:
            text = f'Я начинаю {opening}.\n{prompt}'
            tts = f'Я начинаю {self.speaker.say_move(opening)}.\n{prompt}'
        return self.say(self.game.get_board() + '\n' + text, tts=tts)
