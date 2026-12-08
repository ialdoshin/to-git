# Строгие схемы SOWA

[Оглавление](../README.md) · [Описание](../08-sowa-schema.md)

| Файл | Что проверяет |
| --- | --- |
| [mcp-request.json](mcp-request.json) | Тело запроса `server/discover` и `tools/call` |
| [mcp-response.json](mcp-response.json) | Тело ответа `application/json` |
| [tool-arguments.example.json](tool-arguments.example.json) | Пример схемы аргументов тулы, выбираемой по `Mcp-Name` |

## Чем эта папка отличается от других

Это исходный строгий вариант, он описан в [08-sowa-schema.md](../08-sowa-schema.md). Он отклоняет всё, что не совпадает с профилем буквально: другую версию протокола, лишние ключи, непустые `clientCapabilities`, `content` не только с текстом. Остальные папки — его ослабление и уточнение.

| | **schemas** | [v2](../schema_v2/README.md) | [v3](../schema_v3/README.md) | [v4](../schema_v4/README.md) | [v5](../schema_v5/README.md) |
| --- | --- | --- | --- | --- | --- |
| Суть | Строгая: значения профиля зашиты в схему | Мягкая: только наличие и типы общих полей | Security-режим: у каждого поля границы | v3 под RapidJSON, схема SSE-кадра, сверка с MCP 2026-07-28 | v4, но в SSE только `notifications/progress` |
| Ключевые слова | draft-07 | draft-07 | draft-07 | draft-04 | draft-04 |
| Неизвестные ключи | отклоняются | проходят | проходят, число и длина имени ограничены | как v3 | как v3 |
| Схема SSE-кадра | нет | нет | нет | да: ответ, progress, логи, cancelled | да: ответ и progress |

Как версии ведут себя на одних и тех же телах в RapidJSON — валидаторе SOWA. «+» — тело проходит, «−» — отклоняется.

| | **schemas** | [v2](../schema_v2/README.md) | [v3](../schema_v3/README.md) | [v4](../schema_v4/README.md) | [v5](../schema_v5/README.md) |
| --- | --- | --- | --- | --- | --- |
| Запрос `tools/call` | + | + | + | + | + |
| Запрос `server/discover` | + | + | + | + | + |
| Без `clientInfo` | − | − | + | + | + |
| Без `arguments` | − | + | + | + | + |
| `jsonrpc: "1.0"` | − | +\* | +\* | − | − |
| `protocolVersion: "2025-11-25"` | − | + | + | + | + |
| `requestState` в `params` | − | + | + | + | + |
| `name` длиной 1000 | − | + | +\* | − | − |
| Ответ `result` + `error: null` | − | − | − | + | + |
| `result` без `resultType` | − | − | − | + | + |
| `content` с картинкой | − | + | + | + | + |
| `structuredContent` — массив | + | + | − | + | + |
| Ошибка с `id: null` | − | + | + | + | + |
| Ошибка без `id` | − | − | − | + | + |

\* По стандарту JSON Schema тело отклоняется, но RapidJSON игнорирует `const` и `if`/`then`, поэтому в SOWA оно проходит.
