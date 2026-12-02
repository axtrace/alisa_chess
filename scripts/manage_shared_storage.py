"""Подготовка схемы до поставки, уплотнение старого журнала после обновления обеих функций."""

import argparse
import re
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


TEST_DATABASE = '/ru-central1/b1gtsmd34503k985ndgb/etnkf4jq5020ksn7e0go'


def prepare(compact=False, prune_auth=False, production_database=None):
    import ydb

    from shared_chess.maintenance import compact_owner, prune_auth_record
    from shared_chess.ydb_repository import YdbRepository

    if production_database is not None and (
        not re.fullmatch(r'/ru-central1/b1gtsmd34503k985ndgb/[a-z0-9]{20}', production_database)
        or production_database == TEST_DATABASE
        or compact
        or prune_auth
    ):
        raise ValueError('Production preparation requires a separate database and permits schema creation only')
    token = subprocess.run(
        ['yc', 'iam', 'create-token'], capture_output=True, text=True, check=True, timeout=30
    ).stdout.strip()
    credentials = ydb.AccessTokenCredentials(token)
    endpoint = 'grpcs://ydb.serverless.yandexcloud.net:2135'
    database = production_database or TEST_DATABASE
    driver = ydb.Driver(endpoint=endpoint, database=database, credentials=credentials)
    repo = YdbRepository(endpoint, database, 'prod_chess_' if production_database else 'test_chess_', driver=driver)
    try:
        repo.create_schema()
        if prune_auth:
            scanned = []
            for table in ('pairings', 'device_sessions'):
                rows = repo.pool.execute_with_retries(
                    f'SELECT owner_id, record_id FROM `test_chess_{table}` LIMIT 10001'
                )
                keys = [(table, row.owner_id, row.record_id) for result in rows for row in result.rows]
                if len(keys) > 10000:
                    raise RuntimeError('Auth migration bound exceeded; use a paginated offline migration')
                scanned.extend(keys)
            now = time.time()
            removed = sum(prune_auth_record(repo, table, owner, key, now) for table, owner, key in scanned)
            print(f'Pruned {removed} expired/revoked auth records; inspected {len(scanned)}')
        if compact:
            owners = defaultdict(list)
            # Пилотная миграция ограничена 2000 командами на владельца.
            # При превышении останавливается до удаления, а не урезает журнал молча.
            rows = repo.pool.execute_with_retries('SELECT owner_id, record_id FROM `test_chess_commands` LIMIT 10001')
            count = 0
            for result in rows:
                for row in result.rows:
                    owners[row.owner_id].append(row.record_id)
                    count += 1
            if count > 10000 or any(len(keys) > 2000 for keys in owners.values()):
                raise RuntimeError('Pilot migration bound exceeded; use a paginated offline migration')
            skipped = sum(not compact_owner(repo, owner, keys) for owner, keys in owners.items())
            if skipped:
                raise RuntimeError(f'{skipped} players have unfinished commands; recover and retry')
            print(f'Compacted {len(owners)} pilot players; full history limit: 10')
        print('Shared storage schema verified')
    finally:
        repo.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compact', action='store_true')
    parser.add_argument('--prune-auth', action='store_true', help='Удалить истёкшие коды, лимитеры и сессии')
    parser.add_argument('--production-database', help='Путь отдельной продовой YDB для создания схемы')
    parser.add_argument('--apply', action='store_true', help='Явно разрешить изменение схемы/журнала')
    args = parser.parse_args()
    if not args.apply:
        parser.error('Для записи в YDB требуется --apply')
    prepare(args.compact, args.prune_auth, args.production_database)
