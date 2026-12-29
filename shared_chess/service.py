"""Команды общей партии: резервирование → расчёт вне транзакции → commit."""

import hashlib
import time
import uuid
from typing import Any, Literal

import chess
from pydantic import BaseModel, ConfigDict, Field

from game import Game
from game_state import GameState
from metrics import emit_counter, emit_histogram
from shared_chess.deadline import COMMIT_RESERVE, MIN_SEARCH, UCI_OVERHEAD, remaining
from shared_chess.moves import extract_move
from shared_chess.repository import encode, replay_safe
from shared_chess.retention import remember
from shared_chess.state import SharedGameState
from shared_chess.voice_request import matches_entry


class Command(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: uuid.UUID
    game_id: str | None
    expected_revision: int | None = Field(ge=0)
    type: Literal['move', 'move_text', 'new_game', 'undo', 'resign', 'set_level', 'voice']
    payload: dict[str, Any] = Field(default_factory=dict)


class ServiceError(Exception):
    def __init__(self, code, message, status=409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


MESSAGES = {
    'OK': 'Готово.',
    'INVALID_MOVE': 'Такой ход сейчас недоступен.',
    'MOVE_NOT_UNDERSTOOD': 'Не удалось понять ход. Назовите исходную и конечную клетки.',
    'AMBIGUOUS_MOVE': 'Подходят несколько ходов. Уточните исходную клетку.',
    'UNDO_UNAVAILABLE': 'Предыдущего хода для отмены нет.',
    'GAME_FINISHED': 'Партия закончена. Можно начать новую.',
    'NOT_YOUR_TURN': 'Сейчас ход компьютера.',
    'ENGINE_ERROR': 'Движок временно недоступен. Позиция сохранена.',
    'INVALID_SETTINGS': 'Проверьте цвет и уровень сложности от 1 до 20.',
}


def stockfish_move(board, level):
    with Game(skill_level=level) as game:
        game.board = board.copy(stack=True)
        game.set_skill_level(level)
        game.engine_timeout = remaining(1.5, reserve=COMMIT_RESERVE + UCI_OVERHEAD + MIN_SEARCH)
        emit_histogram('skill.stockfish.startup_budget_ms', game.engine_timeout * 1000)
        engine = game.engine  # Ленивая загрузка UCI и NNUE расходует часть общего бюджета.
        engine.timeout = UCI_OVERHEAD
        game.time_level = min(game.time_level, remaining(1.0, reserve=COMMIT_RESERVE + UCI_OVERHEAD))
        move_san = game.comp_move()
        if not move_san:
            raise RuntimeError('Stockfish did not return a move')
        return board.parse_san(move_san)


class GameService:
    def __init__(self, repository, engine=stockfish_move, clock=time.time):
        self.repository, self.engine, self.clock = repository, engine, clock

    def _snapshot(self, tx, owner):
        player = tx.get('players', owner)
        if not player or not player.get('game_id'):
            return {
                'game_id': None,
                'revision': None,
                'active_generation': 0,
                'busy': bool(player and player.get('operation')),
            }
        record = tx.get('games', owner, player['game_id'])
        if not record:
            raise ServiceError('RESTORE_FAILED', 'Общая партия не найдена. Требуется восстановление.', 503)
        state = SharedGameState.model_validate(record['state'])
        board = state.board()
        history_board = chess.Board(state.initial_fen)
        history = []
        for uci in state.moves_uci:
            move = chess.Move.from_uci(uci)
            history.append(history_board.san(move))
            history_board.push(move)
        user_turn = board.turn == (state.user_color == 'WHITE') and state.status == 'playing'
        return {
            'game_id': player['game_id'],
            'revision': record['revision'],
            'active_generation': player['generation'],
            'fen': board.fen(),
            'pieces': {chess.square_name(s): p.symbol() for s, p in board.piece_map().items()},
            'legal_moves': [m.uci() for m in board.legal_moves] if user_turn else [],
            'history_san': history,
            'history_complete': state.history_complete,
            'last_move': state.last_move(),
            'user_color': state.user_color,
            'skill_level': state.skill_level,
            'status': state.status,
            'result': state.result,
            'check': board.is_check(),
            'can_undo': bool(state.turn_starts or state.legacy_undo_fen),
            'busy': bool(player.get('operation')),
        }

    def current(self, owner):
        return self.repository.atomic(lambda tx: self._snapshot(tx, owner))

    @staticmethod
    def _dialog(player, record):
        # Прежняя версия device API сохраняет поля игрока, меняя только партию.
        if player.get('dialog_game_id') == player.get('game_id') and player.get('dialog_game_revision') == (
            record['revision'] if record else None
        ):
            return player.get('dialog')
        return None

    def voice_snapshot(self, owner):
        return self.repository.atomic(lambda tx: self._voice_snapshot(tx, owner, self._snapshot(tx, owner)))

    def _voice_snapshot(self, tx, owner, current):
        player = tx.get('players', owner) or {}
        record = tx.get('games', owner, current['game_id']) if current['game_id'] else None
        snapshot = self._dialog(player, record)
        if snapshot is None and current['game_id']:
            snapshot = SharedGameState.model_validate(record['state']).legacy_snapshot()
        return {
            'snapshot': current,
            'game_state': snapshot or {},
            'dialog_revision': player.get('dialog_revision', 0),
        }

    def voice_input(self, owner, operation_id):
        """Читаем команду и позицию из одного снимка до проверки ревизий."""

        @replay_safe
        def read(tx):
            tx.prefetch(owner, [('commands', operation_id), ('players', '')])
            entry = tx.get('commands', owner, operation_id)
            if entry:
                return entry, None
            return None, self._voice_snapshot(tx, owner, self._snapshot(tx, owner))

        return self.repository.atomic(read)

    def result(self, owner, operation_id):
        def read(tx):
            record = tx.get('commands', owner, operation_id)
            if not record and tx.get('request_guards', owner, operation_id):
                raise ServiceError(
                    'COMMAND_EXPIRED', 'Результат старой команды уже удалён. Команда не выполнена повторно.', 410
                )
            return record

        record = self.repository.atomic(read)
        return (
            record.get('result')
            if record and record['status'] == 'DONE'
            else {'status': 'RUNNING' if record else 'NOT_FOUND', 'code': 'IN_PROGRESS' if record else 'NOT_FOUND'}
        )

    def execute(
        self,
        owner,
        operation_id,
        command,
        reply_context=None,
        *,
        include_voice=False,
        recovering=False,
        from_voice_ref=False,
        legacy_snapshot=None,
    ):
        command = Command.model_validate(command).model_dump(mode='json')
        digest = hashlib.sha256(encode(command).encode()).hexdigest()
        # Generated outside retriable callbacks, so retries keep the same identity.
        new_game_id = str(uuid.uuid4())
        reservation_id = uuid.uuid4().hex
        keys = [('commands', operation_id), ('players', '')]
        if command['game_id']:
            keys.append(('games', command['game_id']))

        def replay(tx, result):
            if not include_voice:
                return result
            # Доставляем сохранённую реплику, но не откатываем состояние более новой партии.
            return {**result, 'voice': self._voice_snapshot(tx, owner, self._snapshot(tx, owner))}

        @replay_safe
        def reserve(tx):
            tx.prefetch(owner, [*keys, ('request_guards', operation_id)])
            now = self.clock()
            saved = tx.get('commands', owner, operation_id)
            if saved and from_voice_ref:
                # После потери ответа Диалоги могут прислать другую ревизию с тем же message_id.
                if not matches_entry(saved, command['payload']['request']):
                    raise ServiceError('IDEMPOTENCY_KEY_REUSED', 'Номер сообщения уже использован для другого запроса.')
                if saved['status'] != 'DONE' and saved['digest'] != digest:
                    return {'resume': saved}
            elif saved and saved['digest'] != digest:
                raise ServiceError('IDEMPOTENCY_KEY_REUSED', 'Этот номер запроса уже использован для другой команды.')
            if saved and saved['status'] == 'DONE':
                return {'result': replay(tx, saved['result'])}
            if not saved and tx.get('request_guards', owner, operation_id):
                raise ServiceError(
                    'COMMAND_EXPIRED', 'Результат старой команды уже удалён. Команда не выполнена повторно.', 410
                )
            player = tx.get('players', owner)
            if legacy_snapshot is not None and not saved:
                if player:
                    # Нет game_ref, но другой запрос уже перенёс партию. Привязываем
                    # команду к прочитанной ревизии и перепроверяем её при резерве.
                    current = self._snapshot(tx, owner)
                    bound = {
                        **command,
                        'game_id': current['game_id'],
                        'expected_revision': current['revision'],
                        'payload': {**command['payload'], 'dialog_revision': player.get('dialog_revision', 0)},
                    }
                    return {'resume': {'command': bound, 'reply_context': reply_context}}
                self._write_legacy(tx, owner, legacy_snapshot, command['game_id'])
                player = tx.get('players', owner)
            player = player or {'game_id': None, 'generation': 0}
            same_game = command['game_id'] == player['game_id']
            game = tx.get('games', owner, player['game_id']) if same_game and player['game_id'] else None
            stale_position = command['expected_revision'] != (game['revision'] if game else None)
            stale_dialog = command['type'] == 'voice' and command['payload']['dialog_revision'] != player.get(
                'dialog_revision', 0
            )
            if from_voice_ref and not saved:
                if not player['game_id'] and not self._dialog(player, None):
                    raise ServiceError('RESTORE_FAILED', 'Общая партия недоступна. Попробуйте позже.', 503)
                if same_game and not game:
                    raise ServiceError('RESTORE_FAILED', 'Общая партия не найдена. Требуется восстановление.', 503)
                if not same_game or stale_position or stale_dialog:
                    raise ServiceError(
                        'STALE_REVISION', 'Позиция изменилась на другом устройстве. Скажите «покажи доску».'
                    )
            locked = player.get('operation')
            # Потерян ответ на наш commit. Другой вызов с тем же message_id
            # получит свой reservation_id и не начнёт второй расчёт.
            if (
                locked == operation_id
                and saved
                and saved.get('reservation_id') == reservation_id
                and saved['attempt'] == player.get('attempt')
                and player['lease_until'] > now
                and same_game
                and not stale_position
                and not stale_dialog
            ):
                return {'entry': saved, 'game': game, 'dialog': self._dialog(player, game)}
            if locked and (player['lease_until'] > now or (recovering and locked != operation_id)):
                return {
                    'result': {
                        'status': 'RUNNING',
                        'code': 'IN_PROGRESS' if locked == operation_id else 'GAME_BUSY',
                        'message': 'Предыдущий ход ещё обрабатывается.',
                    }
                }
            if locked and locked != operation_id:
                abandoned = tx.get('commands', owner, locked)
                return {'recover': abandoned}
            if not same_game:
                raise ServiceError('STALE_GAME', 'Партия изменилась. Обновите доску.')
            if stale_position:
                raise ServiceError('STALE_REVISION', 'Позиция изменилась. Повторите ход на обновлённой доске.')
            if stale_dialog:
                raise ServiceError('STALE_REVISION', 'Диалог изменился. Повторите запрос.')
            if not game and command['type'] not in ('new_game', 'voice'):
                raise ServiceError('NO_GAME', 'Сначала начните новую партию.')
            attempt = (saved or {}).get('attempt', 0) + 1
            lease = now + 10
            entry = {
                'operation_id': operation_id,
                'command': command,
                'digest': digest,
                'status': 'RUNNING',
                'attempt': attempt,
                'reservation_id': reservation_id,
                'lease_until': lease,
                'new_game_id': (saved or {}).get('new_game_id', new_game_id),
                'reply_context': (saved or {}).get('reply_context', reply_context),
            }
            player.update(operation=operation_id, lease_until=lease, attempt=attempt)
            tx.put('players', owner, '', player)
            tx.put('commands', owner, operation_id, entry)
            return {'entry': entry, 'game': game, 'dialog': self._dialog(player, game)}

        try:
            reserved = self.repository.atomic(reserve)
        except Exception as error:
            if legacy_snapshot is not None and not isinstance(error, ServiceError):
                emit_counter('skill.import.error', tags={'kind': type(error).__name__})
            raise
        if legacy_snapshot is not None and 'entry' in reserved:
            emit_counter('skill.import.success')
        if 'resume' in reserved:
            saved = reserved['resume']
            return self.execute(owner, operation_id, saved['command'], saved['reply_context'], include_voice=True)
        if 'recover' in reserved:
            abandoned = reserved['recover']
            if not abandoned:
                raise ServiceError('RESTORE_FAILED', 'Не найдена запись незавершённой команды.', 503)
            recovered = self.execute(
                owner,
                abandoned['operation_id'],
                abandoned['command'],
                abandoned.get('reply_context'),
                include_voice=include_voice,
                recovering=True,
            )
            if recovered['status'] != 'DONE':
                return recovered
            return {
                'status': 'RUNNING',
                'code': 'GAME_BUSY',
                'message': 'Предыдущая команда восстановлена. Повторите запрос.',
                **({'voice': recovered['voice']} if 'voice' in recovered else {}),
            }
        if 'result' in reserved:
            return reserved['result']
        entry, record = reserved['entry'], reserved['game']
        state = SharedGameState.model_validate(record['state']) if record else None
        before_state = state.model_copy(deep=True) if state else None
        dialog, response = None, None
        code = 'OK'
        try:
            if command['type'] == 'voice':
                from shared_chess.dialog import play_dialog

                snapshot = reserved['dialog']
                if snapshot is None:
                    snapshot = state.legacy_snapshot() if state else {}
                state, dialog, response = play_dialog(state, snapshot, command['payload'], self.engine)
            else:
                state = self._apply(state, command)
        except ValueError as error:
            code = str(error).split(':', 1)[0]
            if code not in MESSAGES:
                code = 'INVALID_MOVE'
            state = before_state
        except Exception:
            code, state = 'ENGINE_ERROR', before_state

        @replay_safe
        def commit(tx):
            tx.prefetch(owner, keys)
            now = self.clock()
            live = tx.get('commands', owner, operation_id)
            player = tx.get('players', owner)
            if live and live['status'] == 'DONE':
                return replay(tx, live['result'])
            if (
                not live
                or not player
                or live['attempt'] != entry['attempt']
                or player.get('operation') != operation_id
                or player['lease_until'] <= now
            ):
                return {
                    'status': 'RUNNING',
                    'code': 'IN_PROGRESS',
                    'message': 'Результат уточняется. Повторите тот же запрос.',
                }
            current = tx.get('games', owner, player['game_id']) if player['game_id'] else None
            if (
                player['game_id'] != command['game_id']
                or (current['revision'] if current else None) != command['expected_revision']
            ):
                raise ServiceError('STALE_REVISION', 'Позиция изменилась во время расчёта.')
            if code == 'OK':
                if command['type'] == 'voice' and state is None:
                    player['game_id'] = None
                elif command['type'] == 'new_game' or current is None:
                    player['game_id'] = entry['new_game_id']
                    player['generation'] += 1
                    revision = 1
                    tx.put('games', owner, player['game_id'], {'state': state.model_dump(), 'revision': revision})
                elif state != before_state:
                    revision = current['revision'] + 1
                    tx.put('games', owner, player['game_id'], {'state': state.model_dump(), 'revision': revision})
                if command['type'] == 'voice':
                    if player.get('dialog') != dialog:
                        player['dialog_revision'] = player.get('dialog_revision', 0) + 1
                    player['dialog'] = dialog
                    player['dialog_game_id'] = player['game_id']
                    written = tx.get('games', owner, player['game_id']) if player['game_id'] else None
                    player['dialog_game_revision'] = written['revision'] if written else None
                else:
                    player.pop('dialog', None)
                    player.pop('dialog_game_id', None)
                    player.pop('dialog_game_revision', None)
                    player['dialog_revision'] = player.get('dialog_revision', 0) + 1
            player.pop('operation', None)
            player.pop('lease_until', None)
            tx.put('players', owner, '', player)
            result = {
                'status': 'DONE',
                'code': code,
                'message': MESSAGES[code],
                'request_id': command['request_id'],
                'snapshot': self._snapshot(tx, owner),
            }
            context = entry.get('reply_context')
            if context:
                from shared_chess.replies import save_reply_in_transaction

                result['alice_reply'] = save_reply_in_transaction(tx, owner, context, result, state, response)
            live.pop('reservation_id', None)
            live.update(status='DONE', result=result)
            tx.put('commands', owner, operation_id, live)
            remember(tx, owner, player, operation_id)
            tx.put('players', owner, '', player)
            if include_voice:
                # Не сохраняем вторую копию состояния в журнале. Возвращаем именно
                # ту ревизию, к которой относится ответ, без чтения после commit.
                return {**result, 'voice': self._voice_snapshot(tx, owner, result['snapshot'])}
            return result

        return self.repository.atomic(commit)

    def _apply(self, state, command):
        kind, payload = command['type'], command['payload']
        if kind == 'new_game':
            if payload.get('user_color', 'WHITE') not in ('WHITE', 'BLACK'):
                raise ValueError('INVALID_SETTINGS')
            level = payload.get('skill_level', 1)
            if type(level) is not int or not 1 <= level <= 20:
                raise ValueError('INVALID_SETTINGS')
            state = SharedGameState(user_color=payload.get('user_color', 'WHITE'), skill_level=level)
            if state.user_color == 'BLACK':
                board = state.board()
                move = self.engine(board, level)
                if move not in board.legal_moves:
                    raise RuntimeError('Illegal engine move')
                state.moves_uci.append(move.uci())
            return state
        if kind == 'undo':
            state.undo()
            return state
        if kind == 'set_level':
            level = payload.get('skill_level')
            if type(level) is not int or not 1 <= level <= 20:
                raise ValueError('INVALID_SETTINGS')
            state.skill_level = level
            return state
        if state.status == 'finished':
            raise ValueError('GAME_FINISHED')
        if kind == 'resign':
            state.status, state.result = 'finished', '0-1' if state.user_color == 'WHITE' else '1-0'
            return state
        board = state.board()
        if board.turn != (state.user_color == 'WHITE'):
            raise ValueError('NOT_YOUR_TURN')
        if kind == 'move_text':
            move = extract_move(board, str(payload.get('text', ''))[:300])
        else:
            move = board.parse_uci(str(payload.get('uci', '')))
        if move not in board.legal_moves:
            raise ValueError('INVALID_MOVE')
        state.turn_starts.append(len(state.moves_uci))
        board.push(move)
        state.moves_uci.append(move.uci())
        if not board.is_game_over():
            reply = self.engine(board, state.skill_level)
            if reply not in board.legal_moves:
                raise RuntimeError('Illegal engine move')
            state.moves_uci.append(reply.uci())
        state.refresh_result()
        return state

    def import_legacy(self, owner, snapshot, *, include_voice=False):
        try:
            result = self._import_legacy(owner, snapshot, include_voice)
        except Exception as error:
            emit_counter('skill.import.error', tags={'kind': type(error).__name__})
            raise
        emit_counter('skill.import.success')
        return result

    def _import_legacy(self, owner, snapshot, include_voice):
        game_id = str(uuid.uuid4())

        def result(tx):
            current = self._snapshot(tx, owner)
            return self._voice_snapshot(tx, owner, current) if include_voice else current

        @replay_safe
        def migrate(tx):
            player = tx.get('players', owner)
            if player:
                return result(tx)
            self._write_legacy(tx, owner, snapshot, game_id)
            return result(tx)

        return self.repository.atomic(migrate)

    @staticmethod
    def _write_legacy(tx, owner, snapshot, game_id):
        dialog = GameState.from_dict(snapshot).to_dict()
        state = SharedGameState.import_legacy(snapshot) if dialog['user_color'] else None
        if state:
            tx.put('games', owner, game_id, {'state': state.model_dump(), 'revision': 1})
        tx.put(
            'players',
            owner,
            '',
            {
                'game_id': game_id if state else None,
                'generation': 1 if state else 0,
                'storage_mode': 'shared',
                'dialog': dialog,
                'dialog_revision': 0,
                'dialog_game_id': game_id if state else None,
                'dialog_game_revision': 1 if state else None,
            },
        )
