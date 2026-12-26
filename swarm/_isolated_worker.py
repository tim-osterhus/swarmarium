"""The two fixed programs that run inside the container, as reviewed text.

An order can never add to or change them. Both are part of the owner's pin.
"""

WORKER = r"""
"use strict";
const fs = require("node:fs");
const finish = (output, code) => { fs.writeFileSync(1, output); process.exit(code); };
const refuse = (reason) => finish(reason, 3);

const { input_digest, inputs } = JSON.parse(fs.readFileSync(0, "utf8"));
if (Object.keys(inputs).sort().join() !== "records.jsonl,request.json") refuse("bad_inputs");

const text = (name) =>
  new TextDecoder("utf-8", { fatal: true }).decode(Buffer.from(inputs[name], "base64"));
// A number keeps the exact text it arrived with, so a long id is never rounded.
const parse = (json) => JSON.parse(json, (_, value, at) =>
  typeof value === "number" ? JSON.rawJSON(at.source) : value);
const write = JSON.stringify;
const simple = (value) =>
  value === null || typeof value !== "object" || JSON.isRawJSON(value);
const object = (value) => !simple(value) && !Array.isArray(value);
const names = (value) => Array.isArray(value) && new Set(value).size === value.length &&
  value.every((name) => typeof name === "string");

let request;
try { request = parse(text("request.json")); } catch { refuse("bad_request"); }
// Exact keys, and only kept fields may be redacted: a misspelling must not reveal a value.
if (!object(request) || Object.keys(request).sort().join() !== "keep,redact,where" ||
    !names(request.keep) || !request.keep.length || !names(request.redact) ||
    !request.redact.every((name) => request.keep.includes(name)) || !object(request.where) ||
    !Object.values(request.where).every((allowed) =>
      Array.isArray(allowed) && allowed.length && allowed.every(simple))) refuse("bad_request");

let records;
try {
  records = text("records.jsonl").split("\n").filter((line) => line.trim()).map(parse_line);
} catch { refuse("bad_records"); }
function parse_line(line) {
  const record = parse(line);
  if (!object(record)) throw new Error("not an object");
  return record;
}

const where = Object.entries(request.where).map(([name, allowed]) =>
  [name, new Set(allowed.map((value) => write(value)))]);
const selected = records.filter((record) => where.every(([name, allowed]) =>
  Object.hasOwn(record, name) && allowed.has(write(record[name]))));

const labels = new Map();  // the same value gets the same label, numbered as first seen
const label = (value) => {
  if (!labels.has(value)) labels.set(value, write(`redacted-${labels.size + 1}`));
  return labels.get(value);
};
const lines = selected.map((record) => "{" + request.keep
  .filter((name) => Object.hasOwn(record, name))
  .map((name) => write(name) + ":" +
    (request.redact.includes(name) ? label(write(record[name])) : write(record[name])))
  .join() + "}");

finish(`{"format":"swarm-record-extract/1","input_digest":${write(input_digest)},` +
  `"read":${records.length},"selected":${lines.length},"records":[` +
  (lines.length ? "\n" + lines.join(",\n") + "\n" : "") + "]}\n", 0);
"""

# Tries what the container must prevent, and reports what happened. It runs without
# Node's own permission flag, so a refusal here can only come from Windows.
BOUNDARY_CHECK = r"""
"use strict";
const fs = require("node:fs");
const [file, port] = process.argv.slice(1);
const attempt = (action) => { try { action(); return "allowed"; } catch (e) { return e.code; } };
const seen = {
  environment: Object.keys(process.env),
  file: attempt(() => fs.readFileSync(file)),
  parent: attempt(() => process.kill(process.ppid, 0)),
  program: attempt(() => {
    const done = require("node:child_process").spawnSync(
      process.env.SystemRoot + "\\System32\\where.exe", ["/?"], { stdio: "ignore" });
    if (done.error) throw done.error;
  }),
};
const report = (network) => {
  fs.writeFileSync(1, JSON.stringify({ ...seen, network }));
  process.exit(0);
};
const socket = require("node:net").connect(Number(port), "127.0.0.1");
socket.on("connect", () => report("allowed"));
socket.on("error", (e) => report(e.code));
"""
