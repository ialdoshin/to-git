#!/usr/bin/env node
// Правила v4:
// 1. у каждого объявленного поля есть явные границы;
// 2. только ключевые слова draft-04 — RapidJSON молча игнорирует более новые.
// Без зависимостей: node tools/lint-constraints.js mcp-request.json mcp-response.json mcp-response-sse.json

const fs = require("fs");

const RULES = {
  string: ["minLength", "maxLength"],
  integer: ["minimum", "maximum"],
  number: ["minimum", "maximum"],
  array: ["minItems", "maxItems", "items"],
  object: ["maxProperties"],
  boolean: [],
  null: []
};

const NOT_IN_DRAFT_04 = [
  "const", "propertyNames", "if", "then", "else", "contains", "$id",
  "exclusiveMinimum", "exclusiveMaximum", "dependentRequired", "dependentSchemas",
  "unevaluatedProperties", "unevaluatedItems", "prefixItems", "$defs"
];

function lintFile(file) {
  const root = JSON.parse(fs.readFileSync(file, "utf8"));
  const problems = [];
  const seenRefs = new Set();

  (function keywords(node, at) {
    if (Array.isArray(node)) return node.forEach((n, i) => keywords(n, `${at}/${i}`));
    if (!node || typeof node !== "object") return;
    for (const [k, v] of Object.entries(node)) {
      const isFieldName = /\/(properties|patternProperties|definitions|dependencies)$/.test(at);
      if (!isFieldName && NOT_IN_DRAFT_04.includes(k)) {
        if (!(k.startsWith("exclusive") && typeof v === "boolean")) problems.push(`${at}: ключевое слово ${k} не из draft-04`);
      }
      keywords(v, `${at}/${k}`);
    }
  })(root, "#");

  if (root.$schema !== "http://json-schema.org/draft-04/schema#") problems.push(`#: $schema не draft-04`);

  const resolve = (ref) => {
    if (!ref.startsWith("#/")) throw new Error(`${file}: внешний $ref не поддерживается: ${ref}`);
    return ref.slice(2).split("/").reduce((node, key) => node[key.replace(/~1/g, "/").replace(/~0/g, "~")], root);
  };

  function value(schema, at) {
    if (schema === true || schema === false) {
      problems.push(`${at}: булева схема без ограничений`);
      return;
    }
    if (schema.$ref) {
      if (!seenRefs.has(schema.$ref)) {
        seenRefs.add(schema.$ref);
        value(resolve(schema.$ref), schema.$ref);
      }
      return;
    }
    if ("enum" in schema) return;
    if (!("type" in schema) && (schema.anyOf || schema.oneOf)) {
      (schema.anyOf || schema.oneOf).forEach((s, i) => value(s, `${at}/anyOf/${i}`));
      return;
    }
    if (typeof schema.type !== "string") {
      problems.push(`${at}: нет одного явного type или enum`);
      return;
    }
    const need = RULES[schema.type];
    if (!need) {
      problems.push(`${at}: неизвестный type ${schema.type}`);
      return;
    }
    for (const k of need) if (!(k in schema)) problems.push(`${at}: type ${schema.type} без ${k}`);
    if (schema.type === "object" && schema.additionalProperties !== false) {
      problems.push(`${at}: object без additionalProperties: false (имена ключей не ограничены)`);
    }
    if (schema.type === "array" && schema.items) value(schema.items, `${at}/items`);
    members(schema, at);
  }

  function members(schema, at) {
    for (const [k, s] of Object.entries(schema.properties || {})) value(s, `${at}/properties/${k}`);
    for (const key of ["oneOf", "anyOf", "allOf"]) {
      if ("type" in schema || key === "allOf") (schema[key] || []).forEach((s, i) => members(s, `${at}/${key}/${i}`));
    }
  }

  value(root, file);
  return problems;
}

let failed = false;
for (const f of process.argv.slice(2)) {
  const problems = lintFile(f);
  if (problems.length) {
    failed = true;
    console.log(`${f}: ${problems.length} нарушений`);
    problems.forEach((p) => console.log(`  ${p}`));
  } else {
    console.log(`${f}: draft-04, все объявленные поля ограничены`);
  }
}
process.exit(failed ? 1 : 0);
