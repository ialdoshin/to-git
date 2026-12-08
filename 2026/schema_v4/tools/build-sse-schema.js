#!/usr/bin/env node
// Собирает mcp-response-sse.json из mcp-response.json.
// Файл самодостаточный: без внешних $ref и со своим id, чтобы резолвер не путал его с mcp-response-v4.
// node tools/build-sse-schema.js          — перезаписать mcp-response-sse.json
// node tools/build-sse-schema.js --check  — выйти с ошибкой, если файл устарел

const fs = require("fs");
const path = require("path");

const dir = path.join(__dirname, "..");
const source = JSON.parse(fs.readFileSync(path.join(dir, "mcp-response.json"), "utf8"));
const target = path.join(dir, "mcp-response-sse.json");

const { $schema, id, title, definitions, ...message } = source;
const key = { "^.{1,256}$": {} };

const schema = {
  $schema,
  id: "mcp-response-sse-v4",
  title: "Кадр SSE с MCP-сообщением, v4",
  description:
    "То, что JsonValidation в поточной цепочке SOWA получает от EventSourceConverter (convertData: true): объект кадра {event, data, id?, retry?, comment?}, где data — уже разобранный JSON. Проверяется каждый кадр: финальное сообщение, notifications/progress, notifications/message (логи) или notifications/cancelled. Проходят и служебные кадры: только comment (keep-alive), только retry, id с пустым data (priming-событие). Файл собирается командой node tools/build-sse-schema.js, руками не править.",
  type: "object",
  maxProperties: 5,
  additionalProperties: false,
  properties: {
    event: {
      description: "Тип события SSE. Необязателен: если сервер не прислал строку event:, конвертер может его не ставить.",
      type: "string",
      minLength: 1,
      maxLength: 64
    },
    data: {
      description: "JSON из строк data: события: финальный ответ, уведомление или пустая строка у priming-события.",
      oneOf: [
        { $ref: "#/definitions/message" },
        { $ref: "#/definitions/progressNotification" },
        { $ref: "#/definitions/logNotification" },
        { $ref: "#/definitions/cancelledNotification" },
        { description: "Пустой data, например у priming-события с одним id.", type: "string", minLength: 0, maxLength: 0 }
      ]
    },
    id: {
      description: "id события SSE (строка id:). Не путать с JSON-RPC id внутри data. В профиле 2026 не используется, но может прийти.",
      type: "string",
      minLength: 0,
      maxLength: 256
    },
    retry: {
      description: "Поле retry: события, мс.",
      type: "integer",
      minimum: 0,
      maximum: 86400000
    },
    comment: {
      description: "Комментарий SSE, например keep-alive.",
      type: "string",
      minLength: 0,
      maxLength: 1024
    }
  },
  anyOf: [
    { description: "Событие с данными.", required: ["data"] },
    { description: "Кадр только с комментарием (keep-alive).", required: ["comment"] },
    { description: "Кадр только с интервалом переподключения.", required: ["retry"] }
  ],
  definitions: {
    ...definitions,
    message: { description: "Финальное JSON-RPC-сообщение, правила из mcp-response.json.", ...message },
    progressToken: {
      description: "Строка 1–128 или целое ±(2^53 − 1): progressToken и requestId.",
      anyOf: [
        { type: "string", minLength: 1, maxLength: 128 },
        { type: "integer", minimum: -9007199254740991, maximum: 9007199254740991 }
      ]
    },
    progressNotification: {
      description: "notifications/progress внутри SSE того же POST.",
      type: "object",
      maxProperties: 3,
      additionalProperties: false,
      required: ["jsonrpc", "method", "params"],
      properties: {
        jsonrpc: { enum: ["2.0"] },
        method: { enum: ["notifications/progress"] },
        params: {
          type: "object",
          maxProperties: 8,
          patternProperties: key,
          additionalProperties: false,
          required: ["progressToken", "progress"],
          properties: {
            progressToken: { $ref: "#/definitions/progressToken" },
            progress: { type: "number", minimum: 0, maximum: 9007199254740991 },
            total: { type: "number", minimum: 0, maximum: 9007199254740991 },
            message: { type: "string", minLength: 0, maxLength: 4096 },
            _meta: { $ref: "#/definitions/meta" }
          }
        }
      }
    },
    logNotification: {
      description: "notifications/message — лог сервера во время вызова. В 2026-07-28 сервер шлёт его, если клиент передал _meta.logLevel.",
      type: "object",
      maxProperties: 3,
      additionalProperties: false,
      required: ["jsonrpc", "method", "params"],
      properties: {
        jsonrpc: { enum: ["2.0"] },
        method: { enum: ["notifications/message"] },
        params: {
          type: "object",
          maxProperties: 8,
          patternProperties: key,
          additionalProperties: false,
          required: ["level", "data"],
          properties: {
            level: { enum: ["debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"] },
            logger: { type: "string", minLength: 0, maxLength: 256 },
            data: { $ref: "#/definitions/jsonValue" },
            _meta: { $ref: "#/definitions/meta" }
          }
        }
      }
    },
    cancelledNotification: {
      description: "notifications/cancelled — отмена запроса с указанным requestId.",
      type: "object",
      maxProperties: 3,
      additionalProperties: false,
      required: ["jsonrpc", "method", "params"],
      properties: {
        jsonrpc: { enum: ["2.0"] },
        method: { enum: ["notifications/cancelled"] },
        params: {
          type: "object",
          maxProperties: 8,
          patternProperties: key,
          additionalProperties: false,
          required: ["requestId"],
          properties: {
            requestId: { $ref: "#/definitions/progressToken" },
            reason: { type: "string", minLength: 0, maxLength: 4096 },
            _meta: { $ref: "#/definitions/meta" }
          }
        }
      }
    }
  }
};

const text = require("./format")(schema);
if (process.argv.includes("--check")) {
  const current = fs.existsSync(target) ? fs.readFileSync(target, "utf8") : "";
  if (current !== text) {
    console.log("mcp-response-sse.json устарел: запустите node tools/build-sse-schema.js");
    process.exit(1);
  }
  console.log("mcp-response-sse.json актуален");
} else {
  fs.writeFileSync(target, text);
  console.log("mcp-response-sse.json записан");
}
