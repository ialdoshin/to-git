# MCP 2026-07-28

Описание версии без сессии и `initialize`. Архитектура прежняя: сервис 1, сервис 2, SOWA и сервис 4.

## С чего читать

1. [Профиль и отличия от 2025-11-25](01-profil.md)
2. [Вызов: discover, tools/call, progress и итоговые ответы](03-vyzov.md)
3. [Требования к сервисам, ошибки и диаграммы](06-trebovaniya.md)

## Справочные разделы

- [Capabilities и контроль функций](02-capabilities.md)
- [input_required: все варианты сообщений](04-input-required.md)
- [Все методы и что можно разрешить позже](05-metody.md)
- [Заголовки запроса и ответа](07-zagolovki.md)
- [Авторизация в MCP: механизмы и поток OAuth](../MCP-AUTHORIZATION.md)
- [Общая схема SOWA на discover и tools/call](08-sowa-schema.md)
- [Схема SOWA v2: только общие поля, мягкая проверка](schema_v2/README.md)
- [Схема SOWA v3: security-режим, явные границы у каждого поля](schema_v3/README.md)
- [Схема SOWA v4: draft-04 для RapidJSON, SSE-кадр, error: null](schema_v4/README.md)
- [Схема SOWA v5: как v4, но в SSE только notifications/progress](schema_v5/README.md)

## Диаграммы

- [server/discover](../diagrams/2026-01-discover.puml)
- [tools/call с JSON-ответом](../diagrams/2026-02-tool-call-json.puml)
- [tools/call с SSE и progress](../diagrams/2026-03-tool-call-sse-progress.puml)
- [Отклонённый input_required](../diagrams/2026-04-input-required.puml)

## Другие версии

- [V1 — MCP 2025-11-25, GET запрещён](../README.md)
- [V2 — MCP 2025-11-25, GET и SSE resume](../V2.md)
