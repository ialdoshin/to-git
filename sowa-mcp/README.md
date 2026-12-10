# sowa-mcp

MCP-сервер для отладки **Platform V SOWA**. С его помощью ассистент (Cursor, Claude, MCP Inspector и т. п.) может смотреть логи, настройки профилей и всё, что с ними связано.

- **Только чтение.** Ни один инструмент ничего не меняет, не запускает процессы и не вызывает `sowa-config`.
- **Один файл** `sowa_mcp.py` на стандартной библиотеке Python 3.6+. Ставить pip-пакеты не нужно, файл можно просто скопировать на сову.
- **Протоколы:** MCP 2026-07-28 без состояния, а для клиентов, которые ещё не перешли на него, 2025-11-25 и более старые версии.
- **Транспорты:** stdio и Streamable HTTP.

## Запуск

### 1. Положить файл на сову

Нужен только `sowa_mcp.py`. Его можно положить куда угодно, например в домашний каталог.

```bash
scp sowa_mcp.py user@sowa-host:~/sowa_mcp.py
ssh user@sowa-host
```

Если `scp` недоступен, содержимое файла можно вставить через `cat > ~/sowa_mcp.py` и завершить ввод по `Ctrl+D`.

### 2. Проверить Python

Нужен Python 3.6 или новее. Подойдёт любой из этих вариантов:

```bash
python3 --version
/usr/libexec/platform-python --version   # RHEL / SberLinux 8: есть всегда, даже если python3 не установлен
```

Дальше в примерах используется `python3`. Если его нет, подставьте `/usr/libexec/platform-python`.

### 3. Проверить на месте

```bash
python3 ~/sowa_mcp.py --version
python3 ~/sowa_mcp.py --self-test        # тест во временном каталоге, должен закончиться строкой ALL OK
```

Затем посмотрите, что сервер видит на этой сове. Это обычный запрос по stdio, ничего на сове не меняется:

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"cli","version":"1"}}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"sowa_overview","arguments":{}}}' \
  | python3 ~/sowa_mcp.py
```

В ответе будут найденные корни, профили и логи. Если какого-то каталога не хватает, добавьте его через `--extra-root /путь`.

### 4. От какого пользователя запускать

Серверу нужны только права на чтение каталогов совы (`/sowa`, `/sowalogs`, `sowacfg` и т. д.). Права на запись не нужны.
- Удобнее всего запускать от пользователя, у которого уже есть доступ к логам, например `sowacfg` или служебной учётной записи из группы, владеющей `/sowalogs`.
- Запускать от root не обязательно. Если каких-то прав не хватает, сервер просто не увидит эти файлы и сообщит `Permission denied` для конкретного пути.

```bash
id                                 # в каких вы группах
ls -ld /sowa /sowalogs /sowarun    # кому принадлежат каталоги
```

### 5. Выбрать способ подключения

#### Вариант А: stdio через ssh (рекомендуется)

Ничего не нужно держать запущенным и не нужно открывать порты. Клиент сам заходит по ssh и запускает сервер на время сессии. Нужен вход по ssh-ключу без пароля, потому что клиент не умеет вводить пароль.

Сначала проверьте, что вход работает без вопросов:

```bash
ssh -o BatchMode=yes user@sowa-host python3 ~/sowa_mcp.py --version
```

Cursor (`~/.cursor/mcp.json` или `.cursor/mcp.json` в проекте):

```json
{
  "mcpServers": {
    "sowa": {
      "command": "ssh",
      "args": ["-T", "-o", "BatchMode=yes", "user@sowa-host",
               "python3", "/home/user/sowa_mcp.py"]
    }
  }
}
```

Claude Code:

```bash
claude mcp add sowa -- ssh -T -o BatchMode=yes user@sowa-host python3 /home/user/sowa_mcp.py
```

Claude Desktop (`claude_desktop_config.json`): тот же блок `mcpServers`, что и для Cursor.

Параметры сервера дописываются в конец команды, например `"--extra-root", "/data/proxies", "--no-status"`.

Если вход идёт через jump-хост, добавьте `-J user@bastion` в `args` или настройте `ProxyJump` в `~/.ssh/config`.

#### Вариант Б: HTTP через ssh-туннель

Сервер работает на сове постоянно и слушает только `127.0.0.1`. Снаружи порт не виден, а доступ идёт через туннель.

На сове:

```bash
SOWA_MCP_TOKEN='длинный-случайный-токен' python3 ~/sowa_mcp.py --http --port 8765
```

На своей машине:

```bash
ssh -N -L 8765:127.0.0.1:8765 user@sowa-host
```

В клиенте:

```json
{
  "mcpServers": {
    "sowa": {
      "url": "http://127.0.0.1:8765/mcp",
      "headers": { "Authorization": "Bearer длинный-случайный-токен" }
    }
  }
}
```

#### Вариант В: HTTP напрямую по сети

Используйте его, только если туннель невозможен. Обязательно задайте токен и откройте порт только для нужных адресов.

```bash
SOWA_MCP_TOKEN='длинный-случайный-токен' python3 ~/sowa_mcp.py --http --host 0.0.0.0 --port 8765
```

Адрес для клиента: `http://sowa-host:8765/mcp`, заголовок `Authorization: Bearer <токен>`. Токен лучше передавать через переменную окружения: аргумент `--token` виден другим пользователям в `ps`.

Трафик при этом не шифруется: TLS сервер не поддерживает, так как не использует сторонних библиотек. Поэтому в общей сети лучше вариант Б.

### 6. Держать HTTP-сервер запущенным

Самый простой способ — в tmux или screen:

```bash
tmux new -s sowa-mcp
SOWA_MCP_TOKEN='...' python3 ~/sowa_mcp.py --http --port 8765
# отсоединиться: Ctrl+B, затем D; вернуться: tmux attach -t sowa-mcp
```

Или через nohup:

```bash
SOWA_MCP_TOKEN='...' nohup python3 ~/sowa_mcp.py --http --port 8765 >> ~/sowa_mcp.log 2>&1 &
```

Или пользовательским сервисом systemd. Для этого нужен `loginctl enable-linger` или помощь администратора. Файл `~/.config/systemd/user/sowa-mcp.service`:

```ini
[Unit]
Description=sowa-mcp (read-only MCP server for SOWA)

[Service]
Environment=SOWA_MCP_TOKEN=длинный-случайный-токен
ExecStart=/usr/bin/python3 %h/sowa_mcp.py --http --port 8765
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now sowa-mcp
journalctl --user -u sowa-mcp -f
```

Сервер пишет журнал запросов в stderr. Ответы по протоколу идут только в stdout, в stdio-режиме журнал их не засоряет.

### 7. Проверить HTTP-сервер curl'ом

```bash
TOKEN='длинный-случайный-токен'

# старый протокол (2025-11-25)
curl -s http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}'

# MCP 2026-07-28: вызов инструмента
curl -s http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: tools/call' -H 'Mcp-Name: list_profiles' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"list_profiles","arguments":{},"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}'
```

Без токена или с неверным токеном сервер отвечает `401`.

Для ручной проверки удобен MCP Inspector: `npx @modelcontextprotocol/inspector`. В нём выберите транспорт Streamable HTTP, адрес `http://127.0.0.1:8765/mcp` и заголовок `Authorization`. Если Inspector подключается напрямую из браузера, а не через свой прокси, запустите сервер с `--allow-origin http://localhost:6274`.

### 8. Если что-то не так

| Симптом | Что сделать |
|---|---|
| `python3: command not found` | Запустите через `/usr/libexec/platform-python`. |
| Клиент «висит» при подключении по ssh | Проверьте `ssh -o BatchMode=yes user@host true`: вход должен идти по ключу, без пароля и без вопроса о fingerprint. |
| В выводе по stdio посторонний текст, клиент ругается на JSON | Это `.bashrc` или `motd` пишет в stdout при входе. Уберите вывод для неинтерактивных сессий или вызовите `bash --noprofile --norc -c '...'`. |
| `Address already in use` | Порт занят, укажите другой `--port`. |
| `401` | Токен в клиенте не совпадает с `SOWA_MCP_TOKEN`. |
| `403` | Запрос пришёл с заголовком `Origin` из браузера. Разрешите его через `--allow-origin`. |
| Профиль не найден | Посмотрите `sowa_overview`: какие корни найдены и не стоит ли пометка `TRUNCATED`. Добавьте каталог через `--extra-root`, при необходимости увеличьте `--max-depth` или `--max-index-files`. |
| `Permission denied` для файла | Пользователю, от которого запущен сервер, не хватает прав на чтение этого пути. |
| `profile_status` не отвечает | У профиля нет сокета статуса. Передайте `port` его статус-сервиса или отключите инструмент через `--no-status`. |

## Инструменты

| Инструмент | Что делает |
|---|---|
| `sowa_overview` | Общая картина: каталоги совы, найденные профили, общие логи, `profiles.yml` и `settings.yml`, версия. С него удобно начинать. |
| `list_profiles` | Список профилей: как найден каждый, его конфиги, каталоги, логи, сокеты, pid-файлы. |
| `profile_info` | Всё по одному профилю, плюс выжимка конфига и найденные проблемы. |
| `get_profile_config` | Конфиг профиля как есть или в JSON с раскрытыми `!include`. |
| `check_profile_yaml` | Проверка любого YAML на типичные ошибки конфига. |
| `log_error_summary` | Сводка по error-логам: уровни, сгруппированные ошибки, срабатывания ModSecurity по id правила. |
| `access_log_stats` | Статистика access-логов: коды ответов, URL, клиенты, методы. |
| `search_logs` | Поиск по регулярному выражению по логам профиля или по любому каталогу, начиная с самых свежих файлов. |
| `tail_file` | Последние N строк файла. |
| `find_request` | Вся история одного запроса по id: EVH-стадии, аудит ModSecurity, строки в логах. |
| `list_directory` | Содержимое каталога: тип, размер, время изменения, права. Без пути показывает разрешённые корни. |
| `read_file` | Чтение файла, поддерживаются `.gz`, смещение и лимит. |
| `find_files` | Поиск файлов по имени, содержимому или времени изменения. |
| `profile_status` | `GET /status` или `/status/prometheus` у профиля через его unix-сокет или локальный порт. |

Подробнее о трёх инструментах:
- **`profile_info`** показывает файлы и конфиги профиля, его логи, каталоги EVH, pid-файлы (с отметкой, жив ли процесс) и сокет статуса. Выжимка конфига включает сервисы, порты, URL, upstream-группы и валидаторы.
- **`check_profile_yaml`** и `profile_info` находят типичные ошибки:
  - отсутствует файл схемы или сертификата;
  - `upstream_group_id` ссылается на несуществующую группу;
  - один порт заняли два сервиса;
  - сломан `!include`.
- **`find_request`** выводит EVH-логи в порядке прохождения запроса: `client_request` → `upstream_request` → `upstream_response` → `client_response`. Затем идёт запись аудита ModSecurity и все строки с этим id в access- и error-логах.

## Как находятся профили и логи

Пути не нужно указывать, и вложенность каталогов не зашита в код. Все каталоги совы индексируются одинаково, на любую глубину.

**Корни.** Это каталоги из параметров (`--cfg-root`, `--logs-root`, `--sowa-root`, `--run-root`, `--install-root`, `--extra-root`). Кроме них, автоматически добавляются все существующие:
- `/sowa*`, `/opt/sowa*`, `/usr/local/sowa*`, `/etc/sowa*`;
- `/var/log/sowa*`, `/var/lib/sowa*`, `/run/sowa*`;
- `/home/sowa*`, `/data/sowa*`;
- домашние каталоги пользователей, чьё имя начинается на `sowa`.

**По каким признакам сервер распознаёт файлы:**
- **Конфиг профиля** — любой YAML, в корне которого есть строка `profile: <имя>`.
- **Сгенерированный профиль** — каталог `<имя>/system/sowa.conf`.
- **Каталог профиля** — любой каталог с именем профиля.
- **Логи профиля:**
  - каталоги с именем профиля, внутри которых есть логи;
  - файлы вида `<профиль>_*.log`, `<профиль>-*.log`;
  - профили без конфига угадываются по каталогам со структурой логов SOWA (`system/`, `services/`) и по каталогам верхнего уровня в каталогах логов, например в `/sowalogs`.
- **Общие логи**, не привязанные к профилю (например `sowa-config.log`), показываются в `sowa_overview`.
- **Каталоги отдельных запросов** (EVH-стадии, `*_mds`, каталоги больше 2000 файлов) только подсчитываются, обычный поиск в них не заходит. Для них есть `find_request`.

Индекс кэшируется на 30 секунд. Параметр `refresh: true` в `sowa_overview` и `list_profiles` пересобирает его сразу.

## Безопасность

- Читать можно только внутри корней. Пути проверяются через `realpath`, поэтому симлинки и `..` наружу не выводят.
- Закрытые ключи и секреты не отдаются:
  - каталоги `cert/private`;
  - любой файл с PEM-блоком `PRIVATE KEY`;
  - файлы по маскам `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `*.p8`, `*.der`, `*secret*`, `*passwd*`, `*.vault` и т. д.

  Дополнительные маски задаются через `--deny`.
- Пароли, токены и заголовки `Authorization` в выводе заменяются на `***`. Отключается флагом `--no-redact`.
- Объём сканирования (`--max-scan-mb`) и размер ответа (`--max-output-chars`) ограничены.
- HTTP:
  - только POST;
  - Bearer-токен (`--token` или `SOWA_MCP_TOKEN`);
  - проверка заголовка `Origin` (`--allow-origin`);
  - по умолчанию сервер слушает только `127.0.0.1`.
- Сеть используется только в `profile_status`, и только для локального `GET`. Отключается флагом `--no-status`.

## Параметры

| Параметр | Переменная окружения | По умолчанию |
|---|---|---|
| `--http` | | stdio |
| `--host`, `--port`, `--path` | `SOWA_MCP_HOST`, `SOWA_MCP_PORT`, `SOWA_MCP_PATH` | `127.0.0.1`, `8765`, `/mcp` |
| `--token` | `SOWA_MCP_TOKEN` | нет |
| `--allow-origin` (можно несколько) | | запросы с заголовком `Origin` отклоняются (403), без него — принимаются |
| `--cfg-root` (можно несколько) | `SOWA_CFG_ROOTS` (через `:`) | домашний каталог `sowacfg`, `/sowacfg` |
| `--logs-root` (можно несколько) | `SOWA_LOGS_ROOTS` (через `:`) | `/sowalogs` |
| `--sowa-root` | `SOWA_ROOT` | `/sowa` |
| `--run-root` | `SOWA_RUN_ROOT` | `/sowarun` |
| `--install-root` | `SOWA_INSTALL_ROOT` | `/usr/local/sowa` |
| `--extra-root` (можно несколько) | `SOWA_MCP_EXTRA_ROOTS` (через `:`) | нет |
| `--no-auto-roots` | | автопоиск включён |
| `--max-depth` | `SOWA_MCP_MAX_DEPTH` | `16` |
| `--max-index-files` | | `300000` |
| `--deny` (можно несколько) | | |
| `--no-redact`, `--no-status` | | выключены |
| `--max-output-chars`, `--max-scan-mb` | | `200000`, `256` |
| `--self-test`, `--version` | | |

## Проверка

- `python3 sowa_mcp.py --self-test` — встроенный тест: протокол, защита путей и ключей, маскировка, разбор YAML и `!include`, поиск профилей при произвольной вложенности, `find_request`.
- Совместимость с Python 3.6 проверена статически через vermin.
- Подключение проверено официальным MCP SDK по stdio и HTTP, по протоколам 2026-07-28 и 2025-11-25.
