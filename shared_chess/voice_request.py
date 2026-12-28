"""Сравнение голосовых запросов без хранения текста в session_state."""

import hashlib

from shared_chess.repository import encode


def _digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()[:32]


def request_hash(request):
    # Извлечение хода использует и tokens, и intents со слотами. Не отбрасываем их.
    data = {k: v for k, v in request.items() if k not in ('original_utterance', 'markup')}
    if 'nlu' in data:
        data['nlu'] = {k: v for k, v in data['nlu'].items() if k != 'entities'}
    return 'v2:' + _digest(data)


def matches_request(previous, request):
    # До v2 в состоянии сессии был только хеш полного запроса.
    return isinstance(previous, str) and previous == (
        request_hash(request) if previous.startswith('v2:') else _digest(request)
    )


def matches_entry(entry, request):
    # В журнале даже у прежней версии есть исходный запрос.
    saved = entry['command']['payload'].get('request')
    return saved is not None and request_hash(saved) == request_hash(request)
