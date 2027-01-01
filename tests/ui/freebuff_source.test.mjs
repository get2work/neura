// Freebuff as a source of requests and models: under its own name in Requests, Models and the limits, never as Qwen.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const idle = () => new Promise((resolve) => setImmediate(resolve));
const byId = (id) => document.getElementById(id);

test("a Freebuff model has none of Qwen's limits", async () => {
  const { baseOf, limitFor, rowLimit } = await load("limits.js");
  const { sourceOf } = await load("provider_data.js");
  assert.equal(baseOf("freebuff/chat@docs"), null);
  assert.equal(limitFor("freebuff/chat", [{ model: "freebuff/chat" }]), null);
  assert.equal(rowLimit({ provider: "freebuff", model: "freebuff/chat", error: "model_quota_exhausted: x" }), null);
  assert.deepEqual([{ model: "freebuff/chat@dev:local" }, { provider: "freebuff", model: "chat" }, { model: "local/tiny" }, { model: "qwen4-max@freebuff" }, {}].map(sourceOf),
    ["freebuff", "freebuff", "local", "qwen", "qwen"]);
});

test("Requests, Models and Chat", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval", "Date"], now: Date.now() });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  const qwen = { id: "1", model: "qwen4-max", provider: "qwen", backend: "web", status: 200 };
  const requests = [qwen];
  const responses = { session: { token: "test" }, usage: { updated_at: new Date().toISOString() }, "requests?limit=200": { requests },
    models: { models: [{ id: "qwen4-max" }], fallback: { valid: true } } };
  await loadDashboard(t, responses, "#requests");
  const panel = byId("panel-requests");
  const quick = panel.querySelector("[data-value='freebuff']");
  assert.equal(quick.hidden, true, "no filter for it without a request");

  requests.push({ id: "2", provider: "freebuff", backend: "web", model: "freebuff/chat@docs", model_used: "fbc/deepseek-flash-slow", project: "docs", chat: "reused", account: "freebuff",
    endpoint: "/v1/chat/completions", status: 200, stream: true, duration_ms: 900, timing: { total_ms: 900, first_byte_ms: 90, waiting_ms: 40, bytes: 10, stalls: 1 } });
  t.mock.timers.tick(5000);
  await idle();
  assert.equal(quick.hidden, false);
  quick.click();
  const rows = panel.querySelectorAll(".row-click").filter((row) => !row.hidden);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].querySelector(".route-badge").textContent, "freebuff");
  assert.match(rows[0].textContent, /docs.*reused/);
  assert.doesNotMatch(panel.querySelector(".summary-text").textContent, /captcha|web chat/);
  rows[0].querySelector("button").click();
  const detail = panel.querySelector(".detail").textContent;
  assert.match(detail, /RouteFreebuff/);
  assert.doesNotMatch(detail, /Qwen|chat\.qwen\.ai|[Cc]aptcha|Account|Stall guard/);
  panel.querySelector("[data-value='web']").click();
  assert.deepEqual(panel.querySelectorAll(".row-click").filter((row) => !row.hidden).map((row) => /qwen4-max/.test(row.textContent)), [true]);

  byId("tab-models").click();
  await idle();
  const filter = byId("models-provider");
  assert.deepEqual(filter.options.map((option) => option.textContent), ["All providers", "Qwen", "Local"]);
  responses.models = { models: [{ id: "qwen4-max" }, { id: "freebuff/chat" }, { id: "freebuff/chat@docs", project: "docs" }], fallback: { valid: true } };
  byId("panel-models").querySelector("button").click();
  await idle();
  const listed = (value) => {
    filter.value = value;
    filter.dispatchEvent(new Event("change"));
    return byId("panel-models").querySelectorAll("tbody tr").filter((tr) => !tr.hidden).map((tr) => tr.textContent);
  };
  assert.equal(filter.options.at(-1).textContent, "Freebuff");
  assert.equal(listed("freebuff").length, 2);
  assert.match(listed("freebuff")[1], /freebuff\/chat@docsdocs.*Freebuff/);
  assert.equal(listed("qwen").length, 1);

  responses.models = { data: [{ id: "qwen4-max" }, { id: "freebuff/chat", owned_by: "freebuff" }] };
  byId("tab-chat").click();
  await idle();
  assert.deepEqual(byId("chat-model").options.map((option) => option.value), ["qwen4-max"]);
});
