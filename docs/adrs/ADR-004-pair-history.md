# ADR-004: История пар и запрет повторений

## Title
Хранение истории всех пар с проверкой повторений в течение 1 года

## Status
accepted

## Context
Нельзя чтобы два участника попадали в одну пару чаще чем раз в год. Для этого необходимо хранить историю всех сформированных пар и при каждом новом формировании проверять, не были ли участники пары ранее.

Записи старше 1 года должны автоматически удаляться (FR-4).

## Decision
При формировании пар используется алгоритм с учётом истории:
1. Бот загружает из БД все уникальные пары за последний год
2. При рандомизации участников алгоритм исключает комбинации уже существующих пар
3. Если после исключения ограничений невозможно сформировать хотя бы одну новую пару → бот публикует уведомление в чат о невозможности формирования пар

Структура хранения:
```sql
CREATE TABLE pair_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER NOT NULL,
    user_a_id BIGINT NOT NULL,
    user_b_id BIGINT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (cycle_id) REFERENCES cycles(id)
);
-- Composite index for fast lookup
CREATE INDEX idx_pair_lookup ON pair_history(user_a_id, user_b_id, created_at);
```

Проверка на повтор:
```sql
SELECT COUNT(*) FROM pair_history 
WHERE (user_a_id = X AND user_b_id = Y) OR (user_a_id = Y AND user_b_id = X)
AND created_at >= datetime('now', '-1 year');
```

Очистка устаревших данных:
```sql
DELETE FROM pair_history WHERE created_at < datetime('now', '-1 year');
```

## Consequences
- ✅ Два участника не оказываются в паре дважды за год
- ⚠️ Требуется composite index для оптимизации запросов проверки
- ⚠️ Когда группа стабильно маленькая и все перепробовали друг друга — возникает тупик. Нужно продумать fallback (см. FR-2)
- ⚠️ Записи старше 1 года удаляются при каждом формировании пар или еженедельно cron'ом (FR-4)
