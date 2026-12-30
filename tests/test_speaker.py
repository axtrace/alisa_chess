import unittest

from game import Game
from handlers.special_intent_handler import SpecialIntentHandler
from skill_state import SkillState
from speaker import Speaker
from text_preparer import TextPreparer


class TestSpeaker(unittest.TestCase):
    def setUp(self):
        self.speaker = Speaker()

    def test_say_move_checkmate_ru_uses_tts_stress_without_markdown_or_dot(self):
        self.assertEqual(self.speaker.say_move('Qf4#', lang='ru'), 'Ферзь эф 4 м+ат')

    def test_say_move_checkmate_en_without_markdown_or_dot(self):
        self.assertEqual(self.speaker.say_move('Qf4#', lang='en'), 'Queen f 4 checkmate')

    def test_say_move_check_unchanged(self):
        self.assertEqual(self.speaker.say_move('Qf4+', lang='ru'), 'Ферзь эф 4 шах')
        self.assertEqual(self.speaker.say_move('Qf4+', lang='en'), 'Queen f 4 check')

    def test_new_session_repeat_last_move_checkmate_tts(self):
        game = Game()
        game.set_skill_state(SkillState.WAITING_MOVE)
        game.set_user_color('BLACK')
        game.last_move = 'Qf4#'
        request = {
            'session': {'new': True},
            'request': {'command': '', 'nlu': {'intents': {}}},
        }

        response = SpecialIntentHandler(game, request).handle()

        self.assertIsNotNone(response)
        self.assertIn('Последний ход — Qf4#.', response['text'])
        self.assertIn('Последний ход — Ферзь эф 4 м+ат.', response['tts'])
        self.assertNotIn('**', response['tts'])
        self.assertNotIn('..', response['tts'])

    def test_say_your_move_checkmate_tts_has_no_double_dot_or_markdown(self):
        text, tts = TextPreparer().say_your_move(
            comp_move='Qf4#',
            prev_turn='WHITE',
            text_to_show='',
            text_to_say='',
        )

        self.assertEqual(text, 'Белые пошли Qf4#.\n\n')
        self.assertEqual(tts, 'Белые пошли Ферзь эф 4 м+ат.\n')
