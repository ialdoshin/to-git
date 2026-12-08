# Схемы SOWA v5: в SSE только `notifications/progress`

[Оглавление](../README.md) · [Строгий вариант](../08-sowa-schema.md) · [v4](../schema_v4/README.md) · [v3](../schema_v3/README.md)

v5 — это [v4](../schema_v4/README.md) с более узким потоком. Клиент может вызывать `server/discover` и `tools/call`. Ответ приходит телом `application/json` или потоком `text/event-stream`, а в потоке кроме финального ответа разрешены только `notifications/progress`. Схемы запроса и ответа `application/json` совпадают с v4, отличаются только `id` и заголовки. Draft-04 и правило security-режима сохраняются: у каждого объявленного поля есть явные границы.

| Файл | Что проверяет |
| --- | --- |
| [mcp-request.json](mcp-request.json) | Тело запроса `server/discover` и `tools/call` |
| [mcp-response.json](mcp-response.json) | Тело ответа `application/json`: одно JSON-RPC-сообщение |
| [mcp-response-sse.json](mcp-response-sse.json) | Каждый кадр `text/event-stream`, который `JsonValidation` получает от `EventSourceConverter` |
| [tools/lint-constraints.js](tools/lint-constraints.js) | Все поля ограничены, ключевые слова только из draft-04 |
| [tools/build-sse-schema.js](tools/build-sse-schema.js) | Собирает `mcp-response-sse.json` из `mcp-response.json` |
| [tools/check-examples.py](tools/check-examples.py) | Прогоняет [examples](examples) через RapidJSON и python-jsonschema |

## Чем эта папка отличается от других

От v4 v5 отличается только потоком: в SSE из уведомлений проходит одно `notifications/progress`, а логи `notifications/message` и `notifications/cancelled` отклоняются. Запрос, включая `server/discover`, и ответ `application/json` проверяются так же, как в v4.

| | [schemas](../schemas/README.md) | [v2](../schema_v2/README.md) | [v3](../schema_v3/README.md) | [v4](../schema_v4/README.md) | **v5** |
| --- | --- | --- | --- | --- | --- |
| Суть | Строгая: значения профиля зашиты в схему | Мягкая: только наличие и типы общих полей | Security-режим: у каждого поля границы | v3 под RapidJSON, схема SSE-кадра, сверка с MCP 2026-07-28 | v4, но в SSE только `notifications/progress` |
| Ключевые слова | draft-07 | draft-07 | draft-07 | draft-04 | draft-04 |
| Неизвестные ключи | отклоняются | проходят | проходят, число и длина имени ограничены | как v3 | как v3 |
| Схема SSE-кадра | нет | нет | нет | да: ответ, progress, логи, cancelled | да: ответ и progress |

Как версии ведут себя на одних и тех же телах в RapidJSON — валидаторе SOWA. «+» — тело проходит, «−» — отклоняется.

| | [schemas](../schemas/README.md) | [v2](../schema_v2/README.md) | [v3](../schema_v3/README.md) | [v4](../schema_v4/README.md) | **v5** |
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

## Отличия от v4

| | v4 | v5 |
| --- | --- | --- |
| Запрос и ответ `application/json` | `server/discover` и `tools/call` | то же |
| Уведомления в SSE | `progress`, `message` (логи), `cancelled` | только `progress` |
| Служебные кадры SSE (`comment`, `retry`, priming) | проходят | проходят |

## Главное

> **Только draft-04.** Валидатор SOWA — RapidJSON. Он исполняет только ключевые слова draft-04, а `const`, `propertyNames`, `if`/`then` и `contains` молча игнорирует, даже если в `$schema` указан draft-07. Проверено на `python-rapidjson`: схема `{"const": "a"}` пропускает `"b"`. Поэтому в v3 под RapidJSON фактически не работали `jsonrpc: "2.0"`, обязательный `name` у `tools/call`, `resultType: complete` и все лимиты длины имён ключей. В v4 и v5:
>
> | v3 | v4 и v5 |
> | --- | --- |
> | `"const": "2.0"` | `"enum": ["2.0"]` |
> | `"propertyNames": {"maxLength": 256}` | `"patternProperties": {"^.{1,256}$": {}}` + `"additionalProperties": false` |
> | `if`/`then` по `method` | `oneOf` из двух веток по `method` |
> | `$id` | `id` |

> **SSE проверяется по кадру.** В поточной цепочке на вход `JsonValidation` приходит не JSON-RPC-сообщение, а кадр `{"event": "message", "data": {...}}`. JSON из `data` уже разобран. Для такого потока нужна `mcp-response-sse.json`, а `mcp-response.json` — для тела `application/json`.

> **`error: null` рядом с `result` допустим.** Многие генераторы отвечают `{"result": {...}, "error": null}`. Наличие ключа не значит наличие значения: в v3 такой ответ отклонялся. В v4 и v5 ветки `oneOf` взаимоисключающие по значению: ровно одно из `result` и `error` — объект, второе отсутствует или `null`.

> **`resultType` необязателен.** Серверы на прежнем формате MCP (например, afisha) его не присылают. Если поле есть, допустимы `complete` и `input_required`. Пропускать ли `input_required`, решает сервис 2.

## Ответ: `mcp-response.json`

| Тело | Результат |
| --- | --- |
| `result` — объект, `error` нет | проходит |
| `result` — объект, `error: null` | проходит |
| `error` — объект, `result` нет или `null` | проходит |
| `error` — объект, `id` нет | проходит: в MCP 2026-07-28 `id` у ошибки необязателен |
| `result` — объект, `id` нет | отклоняется |
| `result` и `error` — оба объекты | отклоняется |
| Оба `null` или оба отсутствуют | отклоняется |

В `result` объявлены и ограничены `resultType`, `content` (до 256 элементов, `text` до 1 Mi), `isError`, `structuredContent`, `inputRequests` (до 16 ключей), `requestState` (до 64 Ki), `supportedVersions`, `capabilities`, `ttlMs`, `cacheScope`, `_meta`.

`structuredContent` и `error.data` по спецификации — любое JSON-значение: объект, массив, строка, число, boolean или `null`. Оба поля описаны общим определением `jsonValue`. Строка в нём до 65 536 символов, массив до 256 элементов (каждый элемент снова `jsonValue`), объект до 256 ключей. Содержимое объектов не проверяется — это **осознанный компромисс**. Например, `{"@exceptionless": null}` в `error.data` проходит. Содержимое `structuredContent` проверяет `outputSchema` тулы.

## Проверка на спецификации и реальном трафике

- **Официальные примеры MCP 2026-07-28** из `schema/2026-07-28/examples` репозитория спецификации — 54 проверки, из них проходят 52. Это запросы `tools/call` и `server/discover`, результаты `CallToolResult`, `DiscoverResult` и `InputRequiredResult`, все виды `content`, ошибки `-32700`, `-32601`, `-32602`, `-32603`, `-32020`, `-32021`, `-32022` и `notifications/progress`. Ответы проверены и телом `application/json`, и SSE-кадром. Отклоняются ровно два примера, и так задумано: лог `notifications/message` и `notifications/cancelled`.
- **Трафик официального TypeScript SDK** (1.32.2), записанный в обоих режимах, `application/json` и `text/event-stream`. Все ответы проходят: успешные, с `isError`, со `structuredContent`, с картинкой и `resource_link`, ошибки JSON-RPC и кадры progress. Отклоняются только кадры логов `notifications/message`. Запросы SDK схема отклоняет: SDK работает по протоколу 2025-11-25 с `initialize` и без `_meta`, а профиль рассчитан на 2026-07-28.

## SSE-кадр: `mcp-response-sse.json`

| Поле кадра | Правило |
| --- | --- |
| `event` | Строка 1–64. Необязательна: без строки `event:` конвертер может её не ставить |
| `data` | Финальное сообщение по правилам `mcp-response.json`, `notifications/progress` или пустая строка |
| `id` | id события SSE, строка до 256. Не путать с JSON-RPC `id` внутри `data` |
| `retry` | Целое 0–86 400 000 |
| `comment` | Строка до 1024 |
| Другие ключи | Отклоняются |

Кадр проходит, если в нём есть хотя бы одно из `data`, `comment` или `retry`. Поэтому проходят служебные кадры: keep-alive только с `comment`, кадр только с `retry` и priming-событие с `id` и пустым `data`. Пустой кадр `{}` отклоняется.

`notifications/progress` требует `progressToken` и `progress`. `progress` и `total` — от 0 до 2^53 − 1, `message` до 4096 символов, `_meta` необязателен. Любые другие уведомления отклоняются: логи `notifications/message`, `notifications/cancelled`, `notifications/tools/list_changed` и прочие. Непустая строка в `data` (не JSON-объект) тоже отклоняется.

Файл самодостаточный и имеет собственный `id: "mcp-response-sse-v5"`. Внешнего `$ref` на `mcp-response.json` нет, поэтому резолвер не путает два файла. Определения копирует генератор:

```bash
node tools/build-sse-schema.js          # после правки mcp-response.json
node tools/build-sse-schema.js --check  # проверить, что файл не устарел
```

## Запрос: `mcp-request.json`

Правила и лимиты те же, что в [v3](../schema_v3/README.md#лимиты-запроса), включая необязательный `clientInfo`. Изменена только запись под draft-04. Теперь RapidJSON действительно отклоняет `jsonrpc: "1.0"`, `tools/call` без `name` и ключи длиннее 256 символов.

Ошибка в ветке `tools/call` RapidJSON сообщает как `oneOf #`, без точного пути к полю: такова его грамматика сообщений для `oneOf`.

## Большие тексты

Превышение лимита — это отказ валидатора, а не сбой. Замер на RapidJSON (`python-rapidjson`):

| Ввод | Время | Результат |
| --- | --- | --- |
| `params.name` 1 000 000 символов | ~12 мс | отклонён |
| `params.name` 10 000 000 символов | ~53 мс | отклонён |
| Имя ключа в `arguments` 10 000 000 символов | ~143 мс | отклонён |
| SSE-кадр с `text` 10 000 000 символов | ~54 мс | отклонён |

Регулярные выражения `^.{1,256}$`, `^[A-Za-z0-9_.-]+$` и `^[0-9]{4}-[0-9]{2}-[0-9]{2}$` без вложенных квантификаторов, время на любой длине линейное. Лимит размера тела и глубины вложенности по-прежнему нужен в nginx и SOWA: схема его не заменяет.

## Проверка

```bash
cd 2026/schema_v5
node tools/lint-constraints.js mcp-request.json mcp-response.json mcp-response-sse.json
node tools/build-sse-schema.js --check
pip install python-rapidjson jsonschema
python3 tools/check-examples.py
```

`ajv-cli` 5 draft-04 не поддерживает. Для ajv нужен пакет `ajv-draft-04`.
