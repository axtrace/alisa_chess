"""Десять полных результатов; постоянный компактный запрет повторного выполнения."""

LIMIT = 10


def remember(tx, owner, player, operation_id):
    # Маркер фиксируется атомарно с результатом, даже пока результат ещё в кеше.
    tx.put('request_guards', owner, operation_id, {'done': True})
    recent = player.get('recent_commands', [])
    if operation_id not in recent:
        recent = [*recent, operation_id]
    for key in recent[:-LIMIT]:
        old = tx.get('commands', owner, key)
        if not old or old['status'] != 'DONE':
            raise RuntimeError('Cannot evict an unfinished command')
        reply = old.get('result', {}).get('alice_reply')
        context = old.get('reply_context')
        if reply and context:
            from shared_chess.replies import reply_key

            tx.delete('replies', owner, reply_key(context, reply['reference']['reply_id']))
        tx.delete('commands', owner, key)
    player['recent_commands'] = recent[-LIMIT:]
