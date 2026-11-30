"""Явная административная миграция прежнего журнала, вне пользовательского запроса."""

from shared_chess.retention import LIMIT, remember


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
