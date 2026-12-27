"""Потеря ответа при записи голосового хода. Только синтетический владелец."""

import os
import uuid

import pytest

from shared_chess.alice import SharedAlice
from shared_chess.auth import DeviceAuth
from shared_chess.repository import SQLiteRepository
from shared_chess.service import GameService


@pytest.fixture(params=['sqlite', 'ydb'])
def storage(request, tmp_path):
    owner = 'timeout-test-' + uuid.uuid4().hex
    if request.param == 'sqlite':
        yield SQLiteRepository(tmp_path / 'recovery.sqlite'), owner
        return
    if os.getenv('CHESS_YDB_INTEGRATION') != '1':
        pytest.skip('Нужна явно разрешённая тестовая YDB')
    from shared_chess.ydb_repository import YdbRepository

    prefix = os.environ['YDB_TABLE_PREFIX']
    assert prefix.startswith('test_chess_')
    repo = YdbRepository(os.environ['YDB_ENDPOINT'], os.environ['YDB_DATABASE'], prefix)
    try:
        yield repo, owner
    finally:
        try:
            for table in ('players', 'games', 'commands', 'replies', 'request_guards'):
                repo.pool.execute_with_retries(
                    f'DECLARE $owner AS Utf8; DELETE FROM `{prefix}{table}` WHERE owner_id=$owner;',
                    {'$owner': repo.ydb.TypedValue(owner, repo.ydb.PrimitiveType.Utf8)},
                )
        finally:
            repo.close()


@pytest.mark.parametrize('committed', [False, True], ids=['before-write', 'lost-ack'])
def test_voice_move_timeout(storage, monkeypatch, committed):
    repo, owner = storage
    searches = []
    now = 100

    def engine(board, level):
        searches.append(board.fen())
        return board.parse_san('c5')

    service = GameService(repo, engine=engine, clock=lambda: now)
    alice = SharedAlice(service, DeviceAuth(repo))
    service.execute(
        owner,
        'start',
        dict(request_id=str(uuid.uuid4()), game_id=None, expected_revision=None, type='new_game', payload={}),
    )

    def ask(number, command, user=None, state=None):
        event = {
            'session': {'skill_id': 'test', 'session_id': 'recovery', 'message_id': number, 'user': {'user_id': owner}},
            'request': {'command': command, 'nlu': {'intents': {}}},
            'state': {'user': user or {}, 'session': state or {}},
        }
        return alice.handle(event, owner)

    original = ask(0, 'покажи доску')['user_state_update']
    atomic = repo.atomic

    def interrupted(operation):
        def run(tx):
            result = operation(tx)
            if searches and not committed:
                # После расчёта, но до отправки накопленных записей в БД.
                raise TimeoutError('before write')
            return result

        result = atomic(run)
        if searches:
            raise TimeoutError('lost acknowledgement')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(repo, 'atomic', interrupted)
        failed = ask(1, 'e2e4', original)
    assert len(searches) == 1
    assert 'покажи доску' in failed['response']['text']
    assert failed['user_state_update'] == original
    assert ask(2, 'повтори', original, failed['session_state'])['response'] == failed['response']
    current = service.current(owner)
    assert current['revision'] == (2 if committed else 1)
    assert current['busy'] == (not committed)
    if not committed:
        assert 'обрабатывается' in ask(3, 'покажи доску', original)['response']['text']
        assert len(searches) == 1
        now += 11  # Срок резервирования истёк; следующая команда восстанавливает ход.
        assert 'восстановлена' in ask(4, 'покажи доску', original)['response']['text']

    refreshed = ask(5, 'покажи доску', original)['user_state_update']
    replay = ask(1, 'e2e4', original)
    final = service.current(owner)
    assert not final['busy']
    assert final['revision'] == refreshed['game_ref']['revision'] == 2
    assert final['history_san'] == ['e4', 'c5']
    assert final['fen'] == refreshed['game_state']['board_state']
    assert final['fen'] == replay['user_state_update']['game_state']['board_state']
    assert len(searches) == (1 if committed else 2)


@pytest.mark.skipif(os.getenv('CHESS_YDB_INTEGRATION') != '1', reason='Нужна явно разрешённая тестовая YDB')
def test_query_pool_replaces_timed_out_session():
    import ydb

    from shared_chess.ydb_repository import YdbRepository

    prefix = os.environ['YDB_TABLE_PREFIX']
    assert prefix.startswith('test_chess_')
    repo = YdbRepository(os.environ['YDB_ENDPOINT'], os.environ['YDB_DATABASE'], prefix)
    try:
        with repo.pool.checkout(timeout=1) as session:
            previous_id = session.session_id
            with pytest.raises(ydb.issues.DeadlineExceed), session.transaction(ydb.QuerySerializableReadWrite()) as tx:
                # Прерываем поток после открытия транзакции, не отправляя записей.
                with tx.execute('SELECT 1;') as stream:
                    list(stream)
                with tx.execute('SELECT 1;', settings=ydb.BaseRequestSettings().with_timeout(0.000001)) as stream:
                    list(stream)
            assert not session.is_active
        with repo.pool.checkout(timeout=1) as replacement:
            assert replacement.session_id != previous_id
            with replacement.execute('SELECT 1 AS value;') as stream:
                assert [row.value for result in stream for row in result.rows] == [1]
    finally:
        repo.close()
