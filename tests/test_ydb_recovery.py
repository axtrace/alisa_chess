"""Потеря ответа при записи голосового хода. Только синтетический владелец."""

import os
import uuid
from unittest.mock import MagicMock

import pytest

from shared_chess.alice import SharedAlice
from shared_chess.auth import DeviceAuth
from shared_chess.deadline import budget, can_retry_ydb
from shared_chess.repository import SQLiteRepository, replay_safe
from shared_chess.service import GameService
from shared_chess.state import SharedGameState
from shared_chess.ydb_repository import YdbRepository, YdbTransaction


@pytest.fixture(params=['sqlite', 'ydb'])
def storage(request, tmp_path):
    owner = 'timeout-test-' + uuid.uuid4().hex
    if request.param == 'sqlite':
        yield SQLiteRepository(tmp_path / 'recovery.sqlite'), owner
        return
    if os.getenv('CHESS_YDB_INTEGRATION') != '1':
        pytest.skip('Нужна явно разрешённая тестовая YDB')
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


@pytest.mark.parametrize('phase', ['reserve-ack', 'before-write', 'commit-ack', 'read'])
@pytest.mark.parametrize('legacy', [False, True])
def test_one_turn_recovers_without_second_search(storage, monkeypatch, phase, legacy):
    repo, owner = storage
    searches = []

    def engine(board, level):
        searches.append(board.fen())
        return board.parse_san('c5')

    service = GameService(repo, engine=engine)
    alice = SharedAlice(service, DeviceAuth(repo))
    if legacy:
        user = {'game_state': SharedGameState().legacy_snapshot()}
    else:
        start = service.execute(
            owner,
            'start',
            dict(request_id=str(uuid.uuid4()), game_id=None, expected_revision=None, type='new_game', payload={}),
        )['snapshot']
        user = {'game_ref': {'game_id': start['game_id'], 'revision': 1, 'dialog_revision': 1}}
    event = {
        'session': {'skill_id': 'test', 'session_id': 'recover', 'message_id': 1, 'user': {'user_id': owner}},
        'request': {'command': 'e2e4', 'nlu': {'intents': {}}},
        'state': {'user': user},
    }
    injected = []

    def duplicate():
        # Конкурирующая доставка не может воспользоваться чужим резервом.
        concurrent = alice.handle(event, owner)
        assert 'обрабатывается' in concurrent['response']['text']
        assert not searches

    if isinstance(repo, SQLiteRepository):
        # На SQLite воспроизводим только повтор callback. Пул и SDK проверяем ниже.
        atomic = repo.atomic

        def replay(operation):
            target = 'reserve' if phase == 'reserve-ack' else 'commit'
            if injected or operation.__name__ != target:
                return atomic(operation)
            assert operation.replay_safe
            injected.append(phase)
            if phase.endswith('-ack'):
                atomic(operation)
                if phase == 'reserve-ack':
                    duplicate()
            else:

                def abort(tx):
                    operation(tx)
                    raise TimeoutError

                with pytest.raises(TimeoutError):
                    atomic(abort)
            return atomic(operation)

        monkeypatch.setattr(repo, 'atomic', replay)
    else:
        import ydb
        from ydb.query.transaction import QueryTxContext

        execute = QueryTxContext.execute
        commit = YdbTransaction.commit

        def interrupt(tx, query, *args, **kwargs):
            # Настоящий обрыв SELECT в SDK; ни одна запись не отправляется.
            if not injected and searches and phase == 'read' and not kwargs.get('commit_tx'):
                injected.append(phase)
                kwargs['settings'] = ydb.BaseRequestSettings().with_timeout(0.000001)
            return execute(tx, query, *args, **kwargs)

        def lose_ack(transaction):
            if injected or phase == 'read' or bool(searches) != (phase != 'reserve-ack'):
                return commit(transaction)
            injected.append(phase)
            if phase != 'before-write':
                commit(transaction)
                if phase == 'reserve-ack':
                    duplicate()
            raise ydb.issues.DeadlineExceed(phase)

        monkeypatch.setattr(QueryTxContext, 'execute', interrupt)
        monkeypatch.setattr(YdbTransaction, 'commit', lose_ack)

    with budget(2.5, retry_ydb=True):
        reply = alice.handle(event, owner)
        if isinstance(repo, YdbRepository):
            assert not can_retry_ydb()
    assert injected == [phase]
    assert reply['user_state_update']['game_ref']['revision'] == 2
    assert reply['session_state']['previous_response']['kind'] == 'ydb_ref'
    assert alice.handle(event, owner)['response'] == reply['response']
    current = service.current(owner)
    assert not current['busy']
    assert current['revision'] == 2
    assert current['history_san'] == ['e4', 'c5']
    assert len(searches) == 1


@pytest.fixture
def pooled(monkeypatch):
    import ydb

    pool = MagicMock()
    monkeypatch.setattr(ydb, 'QuerySessionPool', lambda driver, size: pool)
    repo = YdbRepository('test', 'test', driver=MagicMock())
    tx = pool.checkout.return_value.__enter__.return_value.transaction.return_value.__enter__.return_value
    return repo, tx


def test_only_one_deadline_retry_per_request(pooled, monkeypatch):
    repo, tx = pooled
    clock = [0.0]
    monkeypatch.setattr('shared_chess.deadline.time.monotonic', lambda: clock[0])

    @replay_safe
    def write(t):
        t.put('players', 'test', '', {})

    def interrupted(*args, **kwargs):
        clock[0] += 0.8
        raise repo.ydb.issues.DeadlineExceed('no response')

    tx.execute.side_effect = interrupted
    with budget(2.5, retry_ydb=True):
        with pytest.raises(repo.ydb.issues.DeadlineExceed):
            repo.atomic(write)
        assert repo.pool.checkout.call_count == 2
        with pytest.raises(repo.ydb.issues.DeadlineExceed):
            repo.atomic(write)
        assert repo.pool.checkout.call_count == 3
    assert [c.kwargs['settings'].timeout for c in tx.execute.call_args_list] == pytest.approx([0.8, 1.7, 0.9])


@pytest.mark.parametrize('safe,voice,seconds', [(False, True, 2.5), (True, False, 2.5), (True, True, 0.25)])
def test_no_unsafe_or_late_replay(pooled, safe, voice, seconds):
    repo, tx = pooled
    tx.execute.side_effect = repo.ydb.issues.DeadlineExceed('no response')

    def write(t):
        t.put('players', 'test', '', {})

    with budget(seconds, retry_ydb=voice), pytest.raises(repo.ydb.issues.DeadlineExceed):
        repo.atomic(replay_safe(write) if safe else write)
    assert tx.execute.call_count == 1
    assert tx.execute.call_args.kwargs['settings'].timeout == pytest.approx(seconds, abs=0.05)


def test_recovery_rechecks_acquisition_budget_and_reports_initial_phase(pooled, monkeypatch):
    repo, tx = pooled
    clock = [0.0]
    monkeypatch.setattr('shared_chess.deadline.time.monotonic', lambda: clock[0])
    observations = []
    monkeypatch.setattr('metrics.emit_histogram', lambda name, value, tags: observations.append(tags))

    def acquire(timeout):
        if repo.pool.checkout.call_count == 1:
            assert timeout == 0.8
            clock[0] += 0.8
            raise repo.ydb.issues.DeadlineExceed('acquire')
        assert timeout == pytest.approx(0.6)
        return repo.pool.checkout.return_value

    repo.pool.checkout.side_effect = acquire

    @replay_safe
    def read(t):
        return t.get('players', 'test')

    with budget(1.4, retry_ydb=True):
        assert repo.atomic(read) is None
    assert tx.execute.call_count == 2
    assert [m['recovery'] for m in observations] == ['ok']
    assert observations[0]['timeout_phase'] == 'acquire'
    assert observations[0]['phase'] == 'finish_read'


@pytest.mark.parametrize('left', [0.85, 0.95, 1.08, 1.15])
def test_slow_read_after_cold_start_leaves_time_for_recovery(pooled, monkeypatch, left):
    repo, tx = pooled
    clock = [0.0]
    monkeypatch.setattr('shared_chess.deadline.time.monotonic', lambda: clock[0])
    observations = []
    monkeypatch.setattr('metrics.emit_histogram', lambda name, value, tags: observations.append(tags))
    session = repo.pool.checkout.return_value.__enter__.return_value
    session.session_id = 'first'
    session.node_id = 1

    def execute(*args, settings, **kwargs):
        if tx.execute.call_count == 1:
            # Первый SELECT исчерпал свой лимит. Выход из контекста тоже занимает время.
            clock[0] += settings.timeout + 0.025
            session.session_id = 'next'
            session.node_id = 2
            raise repo.ydb.issues.DeadlineExceed('read')
        assert 0.09 <= settings.timeout <= 2.5 - clock[0] + 1e-6
        clock[0] += 0.09
        return MagicMock()

    tx.execute.side_effect = execute

    @replay_safe
    def read(t):
        return t.get('players', 'test')

    with budget(2.5, retry_ydb=True):
        clock[0] = 2.5 - left
        assert repo.atomic(read) is None
        assert not can_retry_ydb()
        assert clock[0] < 2.5
    assert tx.execute.call_count == 3
    assert observations[0]['recovery'] == 'ok'
    assert observations[0]['retry_session'] == 'changed'
    assert observations[0]['retry_node'] == 'changed'


@pytest.mark.parametrize('safe,voice,seconds', [(True, True, 0.7), (False, True, 1.0), (True, False, 1.0)])
def test_read_without_room_or_permission_keeps_full_budget(pooled, safe, voice, seconds):
    repo, tx = pooled

    def read(t):
        return t.get('players', 'test')

    with budget(seconds, retry_ydb=voice):
        repo.atomic(replay_safe(read) if safe else read)
    assert tx.execute.call_args_list[0].kwargs['settings'].timeout == pytest.approx(seconds, abs=0.05)


def test_short_budget_does_not_cut_write_timeout(pooled):
    repo, tx = pooled

    @replay_safe
    def write(t):
        t.put('players', 'test', '', {})

    with budget(1.0, retry_ydb=True):
        repo.atomic(write)
    assert tx.execute.call_args.kwargs['settings'].timeout == pytest.approx(1.0, abs=0.05)
