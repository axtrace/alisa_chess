"""YDB Query API: только короткие Serializable RW транзакции, без движка."""

import json
import logging
import re
import time

from metrics import emit_counter, measure_duration
from shared_chess.deadline import COMMIT_RESERVE, can_retry_ydb, remaining, seconds_left, take_ydb_retry
from shared_chess.repository import TABLES, encode

FIRST_RPC_LIMIT = 0.8
# Оставляем время на выход из транзакции до повторной проверки бюджета.
READ_RETRY_RESERVE = COMMIT_RESERVE + 0.05
logger = logging.getLogger(__name__)


def _change(previous, current):
    if previous is None or current is None:
        return 'unknown'
    return 'same' if previous == current else 'changed'


class YdbRepository:
    def __init__(self, endpoint, database, prefix='chess_', driver=None, *, while_connecting=None):
        import ydb

        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', prefix):
            raise ValueError('Некорректный префикс таблиц')
        self.prefix = prefix
        self.ydb = ydb
        self.driver = driver or ydb.Driver(
            endpoint=endpoint, database=database, credentials=ydb.credentials_from_env_variables()
        )
        try:
            if while_connecting is not None:
                while_connecting()
            self.driver.wait(timeout=remaining(1.0), fail_fast=True)
            self.pool = ydb.QuerySessionPool(self.driver, size=4)
        except Exception:
            self.driver.stop()
            raise

    def create_schema(self):
        """Вызывается явно при настройке, никогда не из обработчика запросов."""
        for table in TABLES:
            self.pool.execute_with_retries(
                f'CREATE TABLE IF NOT EXISTS `{self.prefix}{table}` '
                '(owner_id Utf8 NOT NULL, record_id Utf8 NOT NULL, payload Utf8 NOT NULL, '
                'PRIMARY KEY(owner_id, record_id))'
            )

    def atomic(self, operation):
        safe = getattr(operation, 'replay_safe', False) is True
        tags = {'operation': operation.__name__ if safe else 'other', 'recovery': 'none'}
        attempts = 0
        phase_started = time.monotonic()
        first_session = first_node = None

        def timeout(phase, limit=3.0):
            nonlocal phase_started
            phase_started = time.monotonic()
            tags['phase'] = phase
            seconds = remaining()
            if safe and attempts == 1 and can_retry_ydb():
                # После холодного старта одному SELECT не отдаём весь остаток.
                # Делим время, только если обеим попыткам остаётся хотя бы по 400 мс.
                if phase == 'read' and seconds >= 2 * READ_RETRY_RESERVE:
                    return min(limit, FIRST_RPC_LIMIT, seconds - READ_RETRY_RESERVE)
                if seconds >= FIRST_RPC_LIMIT + COMMIT_RESERVE:
                    return min(limit, FIRST_RPC_LIMIT)
            return min(limit, seconds)

        def run():
            nonlocal attempts, first_session, first_node
            attempts += 1
            tags['attempts'] = str(attempts)
            # Пересчитываем остаток и для внутреннего повтора SDK после backoff.
            with self.pool.checkout(timeout=timeout('acquire', 1.0)) as session:
                # В метриках только результат сравнения, без идентификаторов SDK.
                if attempts == 1:
                    first_session, first_node = session.session_id, session.node_id
                elif 'timeout_phase' in tags:
                    tags['retry_session'] = _change(first_session, session.session_id)
                    tags['retry_node'] = _change(first_node, session.node_id)
                with session.transaction(self.ydb.QuerySerializableReadWrite()) as tx:
                    transaction = YdbTransaction(tx, self.prefix, self.ydb, timeout)
                    result = operation(transaction)
                    transaction.commit()
                    return result

        try:
            with measure_duration('skill.ydb.transaction_ms', tags):
                settings = self.ydb.RetrySettings(
                    max_retries=2,
                    fast_backoff_settings=self.ydb.BackoffSettings(ceiling=2, slot_duration=0.01),
                    slow_backoff_settings=self.ydb.BackoffSettings(ceiling=2, slot_duration=0.02),
                )
                try:
                    return self.ydb.retry_operation_sync(run, retry_settings=settings)
                except self.ydb.issues.DeadlineExceed:
                    tags['timeout_phase'] = tags['phase']
                    left = seconds_left()
                    logger.warning(
                        'YDB deadline',
                        extra={
                            **tags,
                            'phase_ms': round((time.monotonic() - phase_started) * 1000),
                            'remaining_ms': round(left * 1000) if left is not None else None,
                        },
                    )
                    if not safe or attempts != 1 or not take_ydb_retry():
                        tags['recovery'] = 'skipped'
                        raise
                    # Оба контекста закрыты. Повторяем всю транзакцию без нового
                    # цикла повторов SDK, на актуальных данных и без запуска движка.
                    tags['recovery'] = 'failed'
                    result = run()
                    tags['recovery'] = 'ok'
                    return result
        except Exception as error:
            emit_counter('skill.ydb.error', tags={**tags, 'kind': type(error).__name__})
            raise

    def close(self):
        self.pool.stop()
        self.driver.stop()


class YdbTransaction:
    def __init__(self, tx, prefix, ydb, timeout):
        self.tx, self.prefix, self.ydb = tx, prefix, ydb
        self.timeout = timeout
        self.cache = {}
        self.writes = {}

    def _parameters(self, **values):
        return {f'${name}': self.ydb.TypedValue(value, self.ydb.PrimitiveType.Utf8) for name, value in values.items()}

    def prefetch(self, owner, keys):
        """Один запрос для независимых точечных чтений внутри текущей транзакции."""
        missing = [(table, owner, key) for table, key in keys if (table, owner, key) not in self.cache]
        if not missing:
            return
        declarations = ['DECLARE $owner AS Utf8;']
        selects = []
        params = {'owner': owner}
        for i, (table, _, key) in enumerate(missing):
            assert table in TABLES
            declarations.append(f'DECLARE $key_{i} AS Utf8;')
            params[f'key_{i}'] = key
            selects.append(
                f'SELECT {i} AS idx, payload FROM `{self.prefix}{table}` WHERE owner_id=$owner AND record_id=$key_{i}'
            )
        query = ' '.join(declarations) + ' ' + ' UNION ALL '.join(selects) + ';'
        with self.tx.execute(
            query,
            self._parameters(**params),
            settings=self.ydb.BaseRequestSettings().with_timeout(self.timeout('read')),
        ) as stream:
            found = {row.idx: row.payload for result in stream for row in result.rows}
        for i, identity in enumerate(missing):
            self.cache[identity] = found.get(i)

    def get(self, table, owner, key=''):
        identity = (table, owner, key)
        if identity not in self.cache:
            self.prefetch(owner, [(table, key)])
        value = self.cache[identity]
        return json.loads(value) if value is not None else None

    def put(self, table, owner, key, value):
        assert table in TABLES
        identity = (table, owner, key)
        self.cache[identity] = encode(value)
        self.writes[identity] = self.cache[identity]

    def delete(self, table, owner, key):
        assert table in TABLES
        self.cache[table, owner, key] = None
        self.writes[table, owner, key] = None

    def commit(self):
        # One write RPC per transaction; reads after put use the local transaction view.
        # This also avoids premature read-after-write flushes in YDB.
        declarations, statements, parameters = [], [], {}
        for index, ((table, owner, key), payload) in enumerate(self.writes.items()):
            values = {f'owner_{index}': owner, f'key_{index}': key}
            if payload is not None:
                values[f'payload_{index}'] = payload
            declarations.extend(f'DECLARE ${name} AS Utf8;' for name in values)
            parameters.update(self._parameters(**values))
            if payload is None:
                statements.append(
                    f'DELETE FROM `{self.prefix}{table}` WHERE owner_id=$owner_{index} AND record_id=$key_{index};'
                )
            else:
                statements.append(
                    f'UPSERT INTO `{self.prefix}{table}` (owner_id,record_id,payload) '
                    f'VALUES ($owner_{index},$key_{index},$payload_{index});'
                )
        query = ' '.join(declarations + statements) or 'SELECT 1;'
        settings = self.ydb.BaseRequestSettings().with_timeout(self.timeout('write' if self.writes else 'finish_read'))
        with self.tx.execute(query, parameters, commit_tx=True, settings=settings) as stream:
            list(stream)
