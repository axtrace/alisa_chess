"""Явная административная миграция прежнего журнала, вне пользовательского запроса."""

from shared_chess.retention import LIMIT, remember


def prune_auth_record(repository, table, owner, key, now):
    """Перечитывает запись в транзакции: обновлённая после скана не удаляется."""
    if table not in ('pairings', 'device_sessions'):
        raise ValueError('Only authentication records may be pruned')

    def prune(tx):
        row = tx.get(table, owner, key)
        if not row:
            return False
        expires = row.get('expires')
        # Счётчики попыток ограничены тем же пяти-минутным окном, что и код.
        if table == 'pairings' and expires is None and isinstance(row.get('start'), (int, float)):
            expires = row['start'] + 300
        expired = isinstance(expires, (int, float)) and expires <= now
        revoked = table == 'device_sessions' and row.get('revoked') is True
        if expired or revoked:
            tx.delete(table, owner, key)
            return True
        return False

    return repository.atomic(prune)


def compact_owner(repository, owner, scanned):
    def compact(tx):
        player = tx.get('players', owner)
        if not player or player.get('operation'):
            return False  # Сначала завершить/восстановить RUNNING, без удаления lease.
        current = []
        for key in scanned:
            row = tx.get('commands', owner, key)
            if row and row['status'] == 'DONE':
                current.append((key, row))
        previous = player.get('recent_commands', [])
        ordered = sorted(current, key=lambda item: (item[1].get('lease_until', 0), item[0]))
        keys = [key for key, _ in ordered if key not in previous] + previous
        player['recent_commands'] = []
        # Общий remember ставит маркеры до вытеснения и удаляет связанные ответы.
        for key in keys:
            if tx.get('commands', owner, key):
                remember(tx, owner, player, key)
        tx.put('players', owner, '', player)
        return len(keys) <= LIMIT or len(player['recent_commands']) == LIMIT

    return repository.atomic(compact)
