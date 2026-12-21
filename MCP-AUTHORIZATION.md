# Авторизация в MCP: как работает и какие есть механизмы

> Обзор по спецификациям MCP `2025-11-25` и `2026-07-28` и официальным расширениям
> авторизации ([ext-auth](https://github.com/modelcontextprotocol/ext-auth)).
> Нормативный текст — [Authorization 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
> и [Authorization 2025-11-25](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization).

## Коротко

- Авторизация в MCP **необязательна**. Если она включена, для HTTP-транспорта
  используется OAuth 2.1, для STDIO — учётные данные из окружения процесса.
- MCP-сервер — это **OAuth resource server**. Он только проверяет токены. Токены выдаёт
  отдельный **authorization server** (AS), который может жить рядом с MCP-сервером
  или быть внешним IdP.
- MCP-клиент находит AS сам: из ответа `401` и документа
  Protected Resource Metadata (RFC 9728).
- Токен передаётся в каждом HTTP-запросе: `Authorization: Bearer <token>`.
  Токен в URL запрещён.
- Токен привязан к конкретному MCP-серверу через параметр `resource` (RFC 8707) и
  проверку audience на сервере. Пробрасывать токен клиента дальше (token passthrough)
  запрещено.
- Базовый поток — Authorization Code + PKCE (`S256`) от имени пользователя.
  Для machine-to-machine, SSO в корпорации, workload identity и защиты от кражи токена
  есть отдельные расширения.

## Где применяется

| Транспорт | Что использовать |
| --- | --- |
| Streamable HTTP | Спецификация авторизации MCP (OAuth 2.1), описанная ниже |
| STDIO | Спецификацию **не** применять. Учётные данные берутся из окружения: переменные, файлы конфигурации, keychain |
| Другие транспорты | Общепринятые практики безопасности для этого транспорта |

## Роли

```text
Пользователь (resource owner)
        │ согласие / логин
        ▼
Authorization Server ──выдаёт токен──▶ MCP-клиент (OAuth client)
                                            │ Authorization: Bearer ...
                                            ▼
                                   MCP-сервер (resource server)
```

- **MCP-клиент** — OAuth 2.1 client. Действует от имени пользователя или от своего имени.
- **MCP-сервер** — OAuth 2.1 resource server. Проверяет токен, audience и scope.
- **Authorization server** — взаимодействует с пользователем и выдаёт токены.
  Его устройство вне рамок MCP.

## Стандарты, на которых построена авторизация

| Стандарт | Для чего в MCP |
| --- | --- |
| OAuth 2.1 (draft-ietf-oauth-v2-1-13) | Базовый протокол, PKCE, обработка токенов |
| RFC 6750 Bearer Token Usage | Заголовок `Authorization: Bearer`, challenge в `WWW-Authenticate` |
| RFC 9728 Protected Resource Metadata | MCP-сервер сообщает, какой AS его защищает и какие scope есть |
| RFC 8414 AS Metadata / OpenID Connect Discovery | Клиент узнаёт эндпоинты AS |
| RFC 8707 Resource Indicators | Параметр `resource`: токен выдаётся для конкретного MCP-сервера |
| Client ID Metadata Documents (CIMD) | `client_id` в виде HTTPS-URL на JSON с метаданными клиента |
| RFC 7591 Dynamic Client Registration | Регистрация клиента на лету. В `2026-07-28` объявлена устаревшей |
| RFC 9207 Issuer Identification | Параметр `iss` в ответе авторизации, защита от mix-up. Добавлен в `2026-07-28` |

## Полный поток авторизации (Authorization Code + PKCE)

### 1. Запрос без токена и challenge

```http
POST /mcp HTTP/1.1
Host: mcp.example.com
Content-Type: application/json
```

```http
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource",
                         scope="files:read"
```

Клиент обязан разбирать `WWW-Authenticate`. `scope` в challenge — то, что нужно для
текущего запроса.

### 2. Protected Resource Metadata (RFC 9728)

Сервер обязан опубликовать документ одним из способов:

1. URL в `resource_metadata` из `WWW-Authenticate` при `401`.
2. Well-known URI:
   - с путём MCP-эндпоинта: `https://example.com/.well-known/oauth-protected-resource/public/mcp`;
   - в корне: `https://example.com/.well-known/oauth-protected-resource`.

Клиент сначала берёт URL из заголовка, а если его нет — пробует well-known в этом порядке.

```json
{
  "resource": "https://mcp.example.com/mcp",
  "authorization_servers": ["https://auth.example.com"],
  "scopes_supported": ["files:read"]
}
```

`authorization_servers` содержит хотя бы один AS. Если их несколько, выбирает клиент.

### 3. Метаданные authorization server

AS обязан поддерживать хотя бы один из механизмов: RFC 8414 или OpenID Connect Discovery.
Клиент обязан уметь оба. Порядок перебора для issuer с путём
`https://auth.example.com/tenant1`:

1. `https://auth.example.com/.well-known/oauth-authorization-server/tenant1`
2. `https://auth.example.com/.well-known/openid-configuration/tenant1`
3. `https://auth.example.com/tenant1/.well-known/openid-configuration`

Для issuer без пути — `/.well-known/oauth-authorization-server`, затем
`/.well-known/openid-configuration`.

Если в метаданных нет `code_challenge_methods_supported`, клиент обязан **отказаться**
продолжать: это означает, что PKCE не поддерживается.

### 4. Регистрация клиента (получение `client_id`)

Порядок выбора, если клиент поддерживает все варианты:

| Приоритет | Механизм | Когда подходит | Признак поддержки у AS |
| --- | --- | --- | --- |
| 1 | Pre-registration | Клиент и сервер уже знакомы. `client_id` и секрет заданы заранее или введены пользователем | — |
| 2 | Client ID Metadata Document | Клиент и сервер не знакомы. Самый частый случай для публичных MCP | `client_id_metadata_document_supported: true` |
| 3 | Dynamic Client Registration (RFC 7591) | Обратная совместимость со старыми AS | `registration_endpoint` |
| 4 | Ручной ввод пользователем | Ничего другого нет | — |

**Client ID Metadata Document.** `client_id` — это HTTPS-URL с путём, по которому лежит
JSON клиента. `client_id` внутри документа должен точно совпадать с URL. AS скачивает
документ, кэширует его и проверяет `redirect_uris`.

```json
{
  "client_id": "https://app.example.com/oauth/client-metadata.json",
  "client_name": "Example MCP Client",
  "redirect_uris": ["http://127.0.0.1:3000/callback"],
  "grant_types": ["authorization_code"],
  "response_types": ["code"],
  "token_endpoint_auth_method": "none"
}
```

**Dynamic Client Registration** в `2025-11-25` — MAY для совместимости, в `2026-07-28` —
deprecated и оставлена только для AS без поддержки CIMD.

### 5. Выбор scope

1. Если в `401` есть `scope` — запросить его.
2. Иначе — все `scopes_supported` из Protected Resource Metadata.
3. Если и их нет — не передавать `scope`.

`scopes_supported` должен описывать минимальный набор для базовой работы. Остальное
добирается через step-up (см. ниже).

### 6. Авторизация пользователя и обмен кода на токен

Запрос авторизации и запрос токена содержат:

- PKCE: `code_challenge` с методом `S256`;
- `state` (рекомендуется) и проверку его в ответе;
- `resource` — канонический URI MCP-сервера (RFC 8707), обязательно в обоих запросах,
  даже если AS его не поддерживает.

Канонический URI: схема + хост (+ порт, + путь, если он нужен для различения серверов),
без фрагмента и, как правило, без завершающего `/`. Например:
`https://mcp.example.com/mcp`, `https://mcp.example.com:8443`.

```text
&resource=https%3A%2F%2Fmcp.example.com%2Fmcp
```

**Проверка `iss` в ответе авторизации (только `2026-07-28`, RFC 9207).** До редиректа
клиент запоминает `issuer` выбранного AS рядом с PKCE verifier и `state`. При получении
ответа:

| `authorization_response_iss_parameter_supported` | `iss` в ответе | Действие клиента |
| --- | --- | --- |
| `true` | есть | Сравнить с сохранённым issuer строго посимвольно |
| `true` | нет | Отклонить ответ |
| `false` / нет | есть | Сравнить с сохранённым issuer |
| `false` / нет | нет | Продолжить |

При несовпадении клиент не отправляет код на token endpoint и не показывает
`error_description` из ответа.

### 7. Запросы к MCP-серверу с токеном

```http
POST /mcp HTTP/1.1
Host: mcp.example.com
Authorization: Bearer eyJhbGciOiJIUzI1NiIs...
Content-Type: application/json
Accept: application/json, text/event-stream
MCP-Protocol-Version: 2026-07-28
Mcp-Method: tools/list
```

- Заголовок `Authorization` — в **каждом** HTTP-запросе, в том числе внутри одной сессии
  и для `GET`/`DELETE /mcp`.
- Токен в query string запрещён.
- Клиент отправляет серверу только токены, выданные AS этого сервера.

### 8. Проверка токена на сервере

MCP-сервер обязан:

- проверить токен по OAuth 2.1, раздел 5.2 (подпись или introspection, срок, issuer);
- проверить, что токен выдан **именно для него** (audience / `resource`);
- учитывать иерархию scope: более широкий scope покрывает более узкий;
- не принимать и не пробрасывать дальше чужие токены.

## Ошибки и step-up авторизация

| HTTP | Когда |
| --- | --- |
| `401` | Нет токена, токен невалиден или истёк. В ответе `WWW-Authenticate: Bearer ...` |
| `403` | Не хватает scope / прав. `error="insufficient_scope"` |
| `400` | Некорректный запрос авторизации |

Пример нехватки scope во время работы:

```http
HTTP/1.1 403 Forbidden
WWW-Authenticate: Bearer error="insufficient_scope",
                         scope="files:write",
                         resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource",
                         error_description="File write permission required for this operation"
```

Step-up:

1. Клиент разбирает challenge.
2. Определяет нужный набор scope. В `2026-07-28` — **объединение** ранее запрошенных scope
   и scope из challenge, чтобы не потерять старые права. В `2025-11-25` сервер мог сам
   включать старые scope в challenge.
3. Повторно проходит авторизацию с этим набором.
4. Повторяет исходный запрос ограниченное число раз; потом считает ошибку постоянной.

Сервер в `2026-07-28` должен отдавать **все** недостающие scope операции одним challenge,
а не по одному.

Клиент, работающий от своего имени (`client_credentials`), может сразу прервать запрос
вместо step-up.

## Refresh-токены

- Клиент хранит refresh-токен конфиденциально и не рассчитывает, что AS его выдаст.
- Клиент может указать `refresh_token` в `grant_types` и запросить `offline_access`,
  если AS объявляет его в `scopes_supported`.
- MCP-сервер не должен указывать `offline_access` в своём challenge или
  `scopes_supported`: это не требование ресурса.
- Для публичных клиентов AS обязан ротировать refresh-токены.

## Требования безопасности

| Угроза | Мера |
| --- | --- |
| Токен используется не на том сервере | `resource` в запросах клиента, проверка audience на сервере |
| Token passthrough / confused deputy | Сервер не пробрасывает токен клиента в upstream API. Для upstream он получает **свой** токен как отдельный OAuth-клиент |
| Кража токена | Безопасное хранение, короткоживущие access-токены, ротация refresh-токенов, при необходимости DPoP |
| Перехват authorization code | PKCE `S256` обязателен |
| Mix-up атаки | Проверка `iss` (RFC 9207) |
| Open redirect | Только зарегистрированные `redirect_uri`, точное сравнение; `state` |
| Транспорт | Все эндпоинты AS — HTTPS; `redirect_uri` — HTTPS или `localhost` |
| SSRF при CIMD | AS ограничивает, какие URL `client_id` он скачивает |
| Подмена клиента через `localhost` при CIMD | AS показывает хост `redirect_uri`, предупреждает о `localhost`-only клиентах, может требовать attestation |
| MCP-прокси со статическим `client_id` | Прокси обязан получать согласие пользователя для каждого динамически зарегистрированного клиента до перехода к стороннему AS |

## Расширения авторизации

Расширения необязательны, не ломают базовый протокол и сочетаются друг с другом. Список —
в [modelcontextprotocol/ext-auth](https://github.com/modelcontextprotocol/ext-auth).

### Стабильные

#### OAuth Client Credentials

Machine-to-machine без пользователя.

- Клиент заранее зарегистрирован администратором. DCR не используется.
- Аутентификация клиента: JWT (`private_key_jwt`, RFC 7523) — рекомендуется,
  или `client_secret`.
- В метаданных AS — `token_endpoint_auth_methods_supported` с `private_key_jwt` или
  `client_secret_basic`.
- Discovery такой же: `401` → Protected Resource Metadata → метаданные AS → `POST /token`
  с `grant_type=client_credentials`.

#### Enterprise-Managed Authorization (ID-JAG)

Корпоративный SSO: пользователь входит в MCP-клиент через корпоративный IdP, а токены для
MCP-серверов клиент получает без повторного согласия пользователя.

1. Пользователь логинится в клиент через IdP (OIDC или SAML) → ID Token.
2. Клиент делает Token Exchange (RFC 8693) у IdP: ID Token + идентификатор MCP-сервера →
   **ID-JAG** (Identity Assertion JWT Authorization Grant). IdP применяет политику
   организации.
3. Клиент предъявляет ID-JAG как JWT Authorization Grant (RFC 7523) authorization server
   MCP-сервера и получает access token.

Плюсы: администратор централизованно управляет тем, какие MCP-серверы доступны, а
пользователю не нужно подключать каждый сервер вручную.

### Экспериментальные

#### DPoP (RFC 9449)

Sender-constrained токены: токен привязан к ключу клиента, украденный токен без
приватного ключа бесполезен.

```http
POST /mcp HTTP/1.1
Authorization: DPoP eyJhbGciOiJFUzI1NiIs...
DPoP: eyJ0eXAiOiJkcG9wK2p3dCIs...
```

- Сервер объявляет `dpop_signing_alg_values_supported` и, если DPoP обязателен,
  `dpop_bound_access_tokens_required: true` в Protected Resource Metadata.
- Сервер проверяет proof, отклоняет `iat` вне окна ±5 минут, может требовать nonce.
- DPoP-токен, предъявленный как `Bearer`, сервер обязан отклонить.

#### Workload Identity Federation (Workload Authorization Grant)

Клиент-workload (агент, сервис) действует сам за себя, без `client_id` и долгоживущего
секрета.

- Клиент получает подписанный JWT (`typ: oauth-wag+jwt`) у Workload Identity Provider,
  например на основе Kubernetes service account token или SPIFFE JWT-SVID.
- `POST /token` с `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer`,
  `assertion=<WAG>` и `resource=<URI MCP-сервера>`.
- Администратор один раз регистрирует у AS доверенный Workload Identity Provider;
  отдельные клиенты не регистрируются.
- AS объявляет `urn:ietf:params:oauth:grant-profile:wag` в
  `authorization_grant_profiles_supported`.

## Сводка механизмов

| Механизм | От чьего имени | Участие пользователя | Регистрация клиента | Статус |
| --- | --- | --- | --- | --- |
| Authorization Code + PKCE | Пользователь | Логин и согласие | Pre-registration / CIMD / DCR | Базовая спецификация |
| Client Credentials | Клиент (сервис) | Нет | Только pre-registration | Стабильное расширение |
| Enterprise-Managed (ID-JAG) | Пользователь | Только SSO в клиент | Через корпоративный IdP | Стабильное расширение |
| Workload Identity Federation | Workload | Нет | Не нужна, доверие к IdP workload | Экспериментальное |
| DPoP | Любой из выше | — | — | Экспериментальное, усиливает токен |
| Учётные данные из окружения | Процесс | Нет | — | Для STDIO |

## Изменения между версиями

| Версия | Что важно для авторизации |
| --- | --- |
| `2025-03-26` | Первая версия: OAuth 2.1, MCP-сервер мог сам быть AS, DCR рекомендовался |
| `2025-06-18` | MCP-сервер стал только resource server; обязательны RFC 9728 и `resource` (RFC 8707); запрет token passthrough |
| `2025-11-25` | Client ID Metadata Documents; OpenID Connect Discovery наравне с RFC 8414; `scope` в challenge и step-up; DCR понижен до MAY |
| `2026-07-28` | DCR — deprecated; проверка `iss` по RFC 9207; объединение scope при step-up и все scope одним challenge; явные правила для refresh-токенов |

## Применение к нашему тракту

Тракт `Сервис 1 → Сервис 2 → SOWA → Сервис 4` (или
`Brain → IAG → Cross-hub → SOWA → Cross-hub-ext → MCP-DZO`) вносит особенности:

- **Где проверяется токен.** Если Сервис 4 сам проверяет токен, его audience должен быть
  каноническим URI Сервиса 4. Промежуточные HTTP-прокси, которые не являются
  MCP-серверами, могут передавать такой токен без изменений.
- **Если прокси подменяет `Authorization`.** В [V1](README.md) Сервис 2 удаляет
  пользовательский `Authorization` и выставляет свой. По модели MCP это значит, что
  Сервис 2 сам выступает resource server для клиента, а к Сервису 4 идёт отдельным
  OAuth-клиентом со своим токеном (например, через Client Credentials). Пользовательский
  контекст тогда передаётся отдельно (`X-User-Id`, `X-Tenant-Id`) и Сервис 4 должен
  доверять этим заголовкам только от Сервиса 2.
- **Нельзя** пробрасывать в Сервис 4 токен, выданный для Сервиса 2: это token passthrough.
- **Discovery через прокси.** Если клиент должен сам проходить OAuth-поток, прокси должны
  пропускать `WWW-Authenticate` из `401`/`403` и well-known пути
  `/.well-known/oauth-protected-resource...`, а SOWA не должна валидировать их как MCP JSON-RPC.
- **Корпоративный сценарий.** Для подключения большого числа ДЗО ближе всего
  Enterprise-Managed Authorization (единый IdP и политика доступа к MCP-серверам) или
  Client Credentials между сервисами, если пользовательский токен до ДЗО не нужен.
