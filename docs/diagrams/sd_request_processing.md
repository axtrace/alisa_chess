# Обработка голосового запроса

## Прод с хранением в Диалогах

В режиме `production-ydb` сюда попадают игроки вне группы YDB без ссылки на общую партию.

```mermaid
sequenceDiagram
    participant D as Яндекс Диалоги
    participant F as alice_serverless.handler
    participant A as AliceChess
    participant G as Game
    participant E as Stockfish 14.1
    D->>F: Запрос, state.user / state.application и state.session
    Note over F,A: Аккаунт — user<br/>Аноним — application
    F->>A: handle_request(event)
    alt Дубликат message_id
        A-->>F: previous_response из session_state
    else Новый запрос
        A->>G: Восстановить GameState V1/V2
        A->>A: Специальный интент или обработчик SkillState
        alt YANDEX.REPEAT
            A-->>F: previous_response из session_state
        else Обычная команда
            opt Нужен ответный ход
                A->>G: comp_move()
                G->>E: Ленивый запуск UCI и расчёт
                E-->>G: Ход
            end
            A-->>F: Ответ и обновлённые состояния
        end
    end
    F->>G: Game.quit() при выходе из with AliceChess
    Note over G,E: Созданный процесс Stockfish закрывается
    F-->>D: response, user_state_update / application_state, session_state
    D->>D: Сохранить позицию и контекст сессии
```

## Голосовой режим YDB

Ранняя подготовка движка работает на тесте и в продовой группе YDB.
На тесте первый ход из `WAITING_MOVE` без ссылки объединяет импорт
и резервирование команды, в проде это пока отдельные транзакции.

Схема показывает обычную команду разрешённого аккаунта. Входной адаптер также
может вернуть короткую сохранённую реплику из сессии или передать аккаунт вне
пилота без `game_ref` продовому обработчику.

```mermaid
sequenceDiagram
    participant D as Яндекс Диалоги
    participant F as shared_alice_serverless.handler
    participant A as SharedAlice
    participant S as GameService
    participant DB as YDB
    participant C as AliceChess и VoiceGame
    participant E as Stockfish 14.1
    D->>F: Закрытый IAM-вызов с запросом и state
    F->>F: Проверить функцию, навык и допуск по списку или группе YDB
    opt Тест — вероятен ход вне книги и нет готового процесса
        F->>E: Создать дочерний процесс до открытия канала gRPC
        E-->>F: Транспорт создан, инициализация UCI продолжается
    end
    Note over F,E: Пока UCI готовится в фоне, основной поток работает с YDB
    F->>DB: При первом обращении открыть соединение
    F->>A: handle(event, owner)
    opt Нужен отдельный снимок или повтор
        A->>DB: Прочитать состояние, команду или сохранённый ответ
    end
    alt Команда уже завершена или запрошен повтор
        DB-->>A: Сохранённый результат или полная реплика
    else Новая команда
        opt Перенос вне быстрого пути первого хода
            A->>S: import_legacy
            S->>DB: Импортировать, только если нет сохранённой партии
        end
        A->>S: execute() с ID команды и ревизиями
        Note over S,DB: Тест — для первого хода без game_ref импорт входит в резервирование
        S->>DB: Транзакция резервирования
        DB-->>S: Снимок партии, диалог и lease
        S->>C: play_dialog() со штатными обработчиками
        opt Нужен ответный ход
            alt Ход есть в дебютной книге
                C->>C: Выбрать легальный ход без UCI
            else Нужен расчёт
                C->>E: Проверить процесс, дождаться запуска или запустить новый
                C->>E: Сбросить состояние, задать уровень и позицию
                E-->>C: Ход
                Note over C,E: Исправный процесс остаётся до следующего расчёта
            end
        end
        C-->>S: Позиция, этап диалога и ответ
        S->>DB: Проверить lease и ревизию, сохранить всё одной транзакцией
        DB-->>S: Записанный результат команды
        S-->>A: Результат и ссылка на ответ
    end
    A-->>F: Ответ, совместимый снимок и game_ref
    opt Подготовленный процесс не понадобился
        F-)E: Закрыть после запуска
    end
    F-->>D: response, user_state_update / application_state, session_state
```

Ходы приложения проходят через Gateway и `ChessApi` в собственный экземпляр
того же `GameService`. Конфликтующие операции проверяются по общей ревизии в YDB.
Резервирование и завершение команды описаны в [архитектуре тестового контура](../architecture.md#тест).
