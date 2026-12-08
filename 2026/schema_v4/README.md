# Схемы SOWA v4: draft-04 и SSE-кадр

[Оглавление](../README.md) · [Строгий вариант](../08-sowa-schema.md) · [v3](../schema_v3/README.md)

v4 исправляет то, что всплыло при подключении v3 к поточной цепочке SOWA. Правило security-режима из v3 сохраняется: у каждого объявленного поля есть явные границы.

| Файл | Что проверяет |
| --- | --- |
| [mcp-request.json](mcp-request.json) | Тело запроса `server/discover` и `tools/call` |
| [mcp-response.json](mcp-response.json) | Тело ответа `application/json`: одно JSON-RPC-сообщение |
| [mcp-response-sse.json](mcp-response-sse.json) | Каждый кадр `text/event-stream`, который `JsonValidation` получает от `EventSourceConverter` |
| [tools/lint-constraints.js](tools/lint-constraints.js) | Все поля ограничены, ключевые слова только из draft-04 |
| [tools/build-sse-schema.js](tools/build-sse-schema.js) | Собирает `mcp-response-sse.json` из `mcp-response.json` |
| [tools/check-examples.py](tools/check-examples.py) | Прогоняет [examples](examples) через RapidJSON и python-jsonschema |

## Главное

> **Только draft-04.** Валидатор SOWA — RapidJSON. Он исполняет только ключевые слова draft-04, а `const`, `propertyNames`, `if`/`then` и `contains` молча игнорирует, даже если в `$schema` указан draft-07. Проверено на `python-rapidjson`: схема `{"const": "a"}` пропускает `"b"`. Поэтому в v3 под RapidJSON фактически не работали `jsonrpc: "2.0"`, обязательный `name` у `tools/call`, `resultType: complete` и все лимиты длины имён ключей. В v4:
>
> | v3 | v4 |
> | --- | --- |
> | `"const": "2.0"` | `"enum": ["2.0"]` |
> | `"propertyNames": {"maxLength": 256}` | `"patternProperties": {"^.{1,256}$": {}}` + `"additionalProperties": false` |
> | `if`/`then` по `method` | `oneOf` из двух веток по `method` |
> | `$id` | `id` |

> **SSE проверяется по кадру.** В поточной цепочке на вход `JsonValidation` приходит не JSON-RPC-сообщение, а кадр `{"event": "message", "data": {...}}`. JSON из `data` уже разобран. Для такого потока нужна `mcp-response-sse.json`, а `mcp-response.json` — для тела `application/json`.

> **`error: null` рядом с `result` допустим.** Многие генераторы отвечают `{"result": {...}, "error": null}`. Наличие ключа не значит наличие значения: в v3 такой ответ отклонялся. В v4 ветки `oneOf` взаимоисключающие по значению: ровно одно из `result` и `error` — объект, второе отсутствует или `null`.

> **`resultType` необязателен.** Серверы на прежнем формате MCP (например, afisha) его не присылают. Если поле есть, допустимы `complete` и `input_required`. Пропускать ли `input_required`, решает сервис 2.

## Ответ: `mcp-response.json`

| Тело | Результат |
| --- | --- |
| `result` — объект, `error` нет | проходит |
| `result` — объект, `error: null` | проходит |
| `error` — объект, `result` нет или `null` | проходит |
| `result` и `error` — оба объекты | отклоняется |
| Оба `null` или оба отсутствуют | отклоняется |

В `result` объявлены и ограничены `resultType`, `content` (до 256 элементов, `text` до 1 Mi), `isError`, `structuredContent` (до 256 ключей), `inputRequests` (до 16 ключей), `requestState` (до 64 Ki), `supportedVersions`, `capabilities`, `ttlMs`, `cacheScope`, `_meta`.

`error.data` — **осознанный компромисс**. По JSON-RPC это произвольная структура, поэтому ограничены тип, длина строки, число элементов и ключей, но не содержимое. Например, `{"@exceptionless": null}` проходит.

## SSE-кадр: `mcp-response-sse.json`

| Поле кадра | Правило |
| --- | --- |
| `event` | Строка 1–64. Обязательна, если есть `data` |
| `data` | Финальное сообщение по правилам `mcp-response.json` либо `notifications/progress` |
| `id` | id события SSE, строка до 256. Не путать с JSON-RPC `id` внутри `data` |
| `retry` | Целое 0–86 400 000 |
| `comment` | Строка до 1024. Кадр только с `comment` (keep-alive) проходит |
| Другие ключи | Отклоняются |

`notifications/progress` требует `progressToken` и `progress`. `total`, `message` и `_meta` необязательны. Другие уведомления, например `notifications/message`, отклоняются.

Файл самодостаточный и имеет собственный `id: "mcp-response-sse-v4"`. Внешнего `$ref` на `mcp-response.json` нет, поэтому резолвер не путает два файла. Определения копирует генератор:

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
cd 2026/schema_v4
node tools/lint-constraints.js mcp-request.json mcp-response.json mcp-response-sse.json
node tools/build-sse-schema.js --check
pip install python-rapidjson jsonschema
python3 tools/check-examples.py
```

`ajv-cli` 5 draft-04 не поддерживает. Для ajv нужен пакет `ajv-draft-04`.
