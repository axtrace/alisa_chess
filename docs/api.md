# API документация

## Ответы во время партии

После пары ходов в `response.text` девять строк. Справа от доски показаны цвет игрока, оба хода и очередь. При шахе последняя подсказка меняется на «Шах! Ваш ход!».

```text
8 ♜ ♞ ♝ ♛ ♚ ♝ ♞ ♜
7 ▫ ♟ ♟ ♟ □ ♟ ♟ ♟
6 □ □ □ □ ♟ □ □ □
5 ♟ □ □ □ □ □ □ □   Вы (белые) — b4.
4 □ ♙ □ ♙ □ □ □ □   Я — a5.
3 □ □ □ □ □ □ □ □
2 ♙ □ ♙ □ ♙ ♙ ♙ ♙   Ваш ход!
1 ♖ ♘ ♗ ♕ ♔ ♗ ♘ ♖
  a b c d e f g h
```

В `response.tts` оба хода произносятся через `Speaker.say_move`. При выборе цвета и возобновлении партии Алиса называет цвет и очередь. На вопрос «Чей ход?» она отвечает по позиции на доске.

При повторной попытке сыграть d4 после d4 e6 навык сообщает, что своя пешка уже стоит на d4, и напоминает ответ e6. Если причину установить не удалось, навык предлагает другой ход. Обрывок «пеш» вызывает просьбу повторить ход целиком. Позиция в обоих случаях сохраняется.

## Основные эндпоинты

### 1. Обработчик навыка Алисы
```python
# alice_chess.py
def handler(event, context):
    """
    Основной обработчик для навыка Алисы.
    
    Args:
        event (dict): Событие от Алисы
        context (dict): Контекст выполнения
        
    Returns:
        dict: Ответ для Алисы
    """
```

### 2. Обработчик бессерверной функции
```python
# alice_serverless.py
def handler(event, context):
    """
    Обработчик для бессерверной функции Яндекс Облака.
    
    Args:
        event (dict): Событие от Яндекс Облака
        context (dict): Контекст выполнения
        
    Returns:
        dict: Ответ для Яндекс Облака
    """
```

## Основные классы

### 1. Игровая логика
```python
# game.py
class ChessGame:
    """
    Основной класс для управления шахматной игрой.
    
    Methods:
        make_move(move: str) -> bool: Сделать ход
        get_board_state() -> dict: Получить состояние доски
        is_game_over() -> bool: Проверить окончание игры
    """
```

### 2. Обработка ходов
```python
# move_extractor.py
class MoveExtractor:
    """
    Класс для обработки и валидации ходов.
    
    Methods:
        extract_move(text: str) -> str: Извлечь ход из текста
        validate_move(move: str) -> bool: Проверить корректность хода
    """
```

### 3. Генерация ответов
```python
# speaker.py
class Speaker:
    """
    Класс для генерации текстовых ответов.
    
    Methods:
        generate_response(game_state: dict) -> str: Сгенерировать ответ
        format_move(move: str) -> str: Отформатировать ход
    """
```

## Форматы данных

Состояние аккаунта читается из `state.user` и возвращается в `user_state_update`.
Без `session.user.user_id` используется `state.application` → `application_state`.
`session.user_id` устарел и не обозначает аккаунт; [контракт анонимной игры](anonymous-games.md).

### 1. Входящий запрос
```json
{
    "version": "1.0",
    "session": {
        "session_id": "string",
        "user_id": "string"
    },
    "request": {
        "command": "string",
        "original_utterance": "string",
        "type": "string"
    }
}
```

### 2. Исходящий ответ
```json
{
    "version": "1.0",
    "session": {
        "session_id": "string",
        "user_id": "string"
    },
    "response": {
        "text": "string",
        "end_session": false
    }
}
```

## Обработка ошибок

### 1. Неверный ход
```python
{'response': {'text': 'Ход невозможен. Попробуйте другой ход.', 'end_session': false}}
```

### 2. Неверный формат
```python
{'response': {'text': 'Извините, я не поняла ваш ход. Пожалуйста, повторите.', 'end_session': false}}
```

## Примеры использования

### 1. Сделать ход
```python
game = ChessGame()
move = 'e4'
if game.make_move(move):
    response = speaker.generate_response(game.get_board_state())
else:
    response = 'Ход невозможен'
```

### 2. Проверить состояние игры
```python
if game.is_game_over():
    result = game.get_game_result()
    response = f'Игра окончена. Результат: {result}'
```
