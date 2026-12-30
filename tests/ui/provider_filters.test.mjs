import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const idle = () => new Promise((resolve) => setImmediate(resolve));
const byId = (id) => document.getElementById(id);

test("only a valid literal project suffix can hide a local name", async () => {
  const { isLocal } = await load("provider_data.js");
  for (const id of ["qwen4-max@dev:local", "qwen/series/model-fast@dev:local", "qwen@my project:local", "qwen@" + "🙂".repeat(144) + ":local"]) {
    assert.equal(isLocal(id), false, id);
  }
  for (const id of ["local/tiny@dev:local", "qwen/local/tiny@dev:local", "code/%6cocal%2Ftiny@dev:local", "qwen4-max@dev/local/tiny",
    "qwen4-max@dev%2Flocal%2Ftiny", "qwen4-max%40dev:local", "@dev:local", "  @dev:local", "qwen@dev@x:local",
    "qwen@ dev:local", "qwen@dev:local ", "qwen@dev..:local", "qwen@dev%:local", "qwen@dev\u0080:local",
    "\u001c@dev:local", "code/%C2%85local/tiny", "qwen@%FF%2Flocal/tiny", "qwen@" + "x".repeat(145) + ":local"]) {
    assert.equal(isLocal(id), true, id);
  }
});

test("Requests keeps Qwen usage, timing and late errors; Models loads independently", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval", "Date"], now: Date.now() });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  const requests = [{ id: "1", model: "qwen@docs", backend: "web", status: 200 },
    { id: "2", model: "code/coder", backend: "code", status: 200, stream: true, timing: { tool_calls: 3, total_ms: 500, first_byte_ms: 490, answer_chars: 45 }, endpoint: "/v1/chat/completions", usage: { kind: "measured", tokens: 18 }, tokens: { completion: 5, prompt: 13 }, duration_ms: 500 }];
  const local = { id: "local/qwen4-35b-a3b", provider: "local", source: "local", context: 8192, max_output: 1024, capabilities: ["stream", "tools", "vision"] };
  requests.push({ id: "3", provider: "local", model: local.id, endpoint: "/v1/chat/completions", status: 200, stream: true,
    timing: { waiting_ms: 4, total_ms: 200, first_byte_ms: 18, bytes: 45, answer_chars: 18 },
    duration_ms: 200, tokens: { prompt: 20, completion: 5 }, usage: { kind: "measured" } });
  const responses = { session: { token: "test" }, usage: { updated_at: new Date().toISOString() }, "requests?limit=200": { requests },
    models: Response.json({ error: { message: "Cannot list Qwen" } }, { status: 503 }) };
  const calls = await loadDashboard(t, responses, "#requests");
  const search = byId("panel-requests").querySelector("input");
  search.value = "code";
  search.dispatchEvent(new Event("input"));
  const visible = document.querySelectorAll(".row-click").filter((row) => !row.hidden);
  assert.equal(visible.length, 1);
  visible[0].querySelector("button").click();
  assert.match(document.querySelector(".detail").textContent, /Qwen Code.*measured.*10 tok\/s/i);
  assert.match(document.querySelector(".detail").textContent, /Tool calls3/);
  Object.assign(requests[1], { error_status: 429, error: "provider_busy", status: 200 });
  t.mock.timers.tick(5000);
  await idle();
  assert.match(visible[0].textContent, /stream 429/);
  assert.match(document.querySelector(".detail").textContent, /Status200.*Error status429/);
  assert.doesNotMatch(document.querySelector(".detail").textContent, /tok\/s/);
  Object.assign(requests[1], { error_status: 401, status: 401, stream: false });
  t.mock.timers.tick(5000);
  await idle();
  assert.match(visible[0].textContent, /401/);
  assert.doesNotMatch(visible[0].textContent, /stream 401/);
  const quick = (name) => byId("panel-requests").querySelector(`[data-value='${name}']`).click();
  const shown = () => document.querySelectorAll(".row-click").filter((row) => !row.hidden);
  search.value = "";
  quick("web");
  assert.equal(shown().length, 1);
  assert.match(shown()[0].textContent, /qwen@docs/);
  quick("local");
  assert.equal(shown().length, 1);
  assert.match(shown()[0].textContent, /local\/qwen4/);
  shown()[0].querySelector("button").click();
  const detail = () => document.querySelectorAll(".detail").find((row) => !row.hidden).textContent;
  assert.match(detail(), /Stateless.*Local inference.*measured.*25 tok\/s/i);
  assert.doesNotMatch(detail(), /captcha|web stream|Qwen|chat.qwen.ai/);
  assert.doesNotMatch(document.querySelector(".summary-text").textContent, /web chat|captcha/);
  Object.assign(requests[2], { error_status: 429, error: "model_quota_exhausted: busy" });
  t.mock.timers.tick(5000);
  await idle();
  assert.match(shown()[0].textContent, /stream 429/);
  assert.doesNotMatch(detail(), /Qwen|Model limit|tok\/s/);
  byId("tab-models").click();
  await idle();
  assert.match(byId("panel-models").textContent, /Cannot list Qwen/);
  responses.models = { models: [{ id: "qwen3-max" }, local], fallback: { valid: true } };
  byId("panel-models").querySelector("button").click();
  await idle();
  const filter = byId("models-provider");
  const rows = (value) => {
    filter.value = value;
    filter.dispatchEvent(new Event("change"));
    return byId("panel-models").querySelectorAll("tbody tr").filter((tr) => !tr.hidden).map((tr) => tr.textContent);
  };
  assert.equal(rows("local").length, 1);
  assert.match(rows("local")[0], /local\/qwen4-35b-a3b.*8k.*1k.*Local.*vision/);
  assert.equal(rows("qwen").length, 1);
  assert.match(rows("qwen")[0], /qwen3-max/);
  assert.ok(!calls.some(([, url]) => url === "/ui/api/providers"));
  assert.match(byId("panel-mcp").textContent, /qwen_agent.*qwen3-max/);
  assert.match(byId("panel-mcp").textContent, /local\/.*ask_qwen.*qwen_agent.*selected model/);
  assert.ok(byId("panel-settings").querySelector("[href='#providers']"));

  responses["logs?limit=500"] = { lines: [{ seq: 1, provider: "local", message: "ok" }, { seq: 2, provider: "qwen", message: "done" }] };
  byId("tab-logs").click();
  await idle();
  t.mock.timers.tick(1);
  const logs = byId("panel-logs");
  assert.match(logs.querySelector(".log-view").textContent, /\[local\] ok.*\[qwen\] done/);
  logs.querySelector("input").value = "local";
  logs.querySelector("input").dispatchEvent(new Event("input"));
  t.mock.timers.tick(150);
  assert.equal(logs.querySelectorAll(".log-line").length, 1);
  assert.match(logs.querySelector(".log-msg").textContent, /\[local\] ok/);

  const project = "qwen4-max@dev:local";
  responses.models = { data: [project, "local/tiny@dev:local", "qwen4-max@dev%2Flocal%2Ftiny"].map((id) => ({ id })) };
  byId("tab-chat").click();
  await idle();
  assert.equal(byId("chat-provider").value, "qwen");
  assert.deepEqual(byId("chat-model").options.map((opt) => opt.value), [project]);
  assert.equal(byId("chat-model").value, project);
  assert.equal(byId("chat-model").querySelector("optgroup").getAttribute("label"), "Project dev:local");
});
