import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { loadDashboard } from "./assets.mjs";

const idle = () => new Promise((resolve) => setImmediate(resolve));
const byId = (id) => document.getElementById(id);
const press = async (id) => { byId(id).click(); await idle(); };
const change = (value) => {
  byId("qwen-concurrency").value = value;
  byId("qwen-concurrency").dispatchEvent(new Event("input"));
};

test("Providers from a fresh load: cached Qwen data, limits and restart protection", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval", "Date"], now: Date.now() });
  globalThis.history = { replaceState(_state, _title, hash) { location.hash = hash; } };
  t.after(() => { delete globalThis.history; });
  const control = { id: "first", restart: { possible: true }, waiting: [{ key: "A", label: "test", pending: "1" }], put_back: [], running_requests: 0, signing_in: [], after: { moves: false, url: "http://localhost/ui" } };
  const settings = { qwen_concurrency: 0 };
  const qwen = { id: "qwen", auth: "ready", enabled: true, models: ["qwen-max"], plan: "Plus", usage: { kind: "measured", tokens: 40 },
    timing: { requests: 2, failed: 1, avg_ms: 1500, last_ms: 2000 }, errors: [{ at: 123, status: 401, code: "signed_out" }] };
  const data = { providers: [qwen], settings };
  const snapshots = [];
  const unavailable = (message) => Response.json({ error: { message } }, { status: 503 });
  const responses = { session: { token: "test" }, usage: { updated_at: new Date().toISOString() }, control,
    get providers() { return snapshots.shift() ?? data; },
    "requests?limit=200": { requests: [{ provider: "qwen", endpoint: "/v1/chat/completions", status: 200, duration_ms: 2000, usage: { kind: "measured" }, tokens: { completion: 20 } }] } };
  const calls = await loadDashboard(t, responses, "#providers");
  const posts = () => fetch.mock.calls.filter(({ arguments: [, opts] }) => opts.method === "POST").map(({ arguments: [url, opts] }) => [url, JSON.parse(opts.body), opts.headers["X-QP-Token"]]);
  assert.ok(calls.some(([, url]) => url === "/ui/api/providers"));
  assert.deepEqual(posts(), []);
  const card = byId("provider-qwen");
  assert.match(card.textContent, /Plus.*40.*measured/i);
  assert.equal(card.querySelector(".badge").textContent, "Signed in");
  assert.match(byId("panel-providers").textContent, /Requests2Failed1.*10 tok\/s.*401 signed_out/);
  assert.equal(byId("qwen-concurrency").value, "0");
  for (const value of ["", "-1", "3.5", "65"]) {
    change(value);
    assert.equal(byId("providers-save").disabled, true);
    assert.match(byId("qwen-concurrency-err").textContent, /whole number/);
  }
  change("64");
  await press("providers-refresh");
  assert.equal(byId("qwen-concurrency").value, "64");
  byId("banner-restart").querySelectorAll("button").find((item) => item.textContent === "Restart now").click();
  await idle();
  assert.match(document.querySelector("dialog").textContent, /Providers/);
  document.querySelector("dialog").close();
  for (const value of [64, 0]) {
    change(String(value));
    settings.qwen_concurrency = value;
    await press("providers-save");
    assert.deepEqual(posts().at(-1), ["/ui/api/providers", { qwen_concurrency: value }, "test"]);
    assert.ok(byId("providers-save").disabled);
  }
  change("3");
  settings.qwen_concurrency = 1;
  qwen.concurrency = { active: 1, limit: 1 };
  snapshots.push(unavailable("Saving limits failed"));
  await press("providers-save");
  assert.deepEqual(posts().at(-1), ["/ui/api/providers", { qwen_concurrency: 3 }, "test"]);
  assert.match(byId("panel-providers").textContent, /Saving limits failed/);
  assert.match(card.textContent, /1 \/ 1/);
  assert.equal(byId("qwen-concurrency").value, "3");
  assert.equal(byId("providers-save").disabled, false);
  byId("panel-providers").querySelectorAll("button").find((button) => button.textContent === "Discard changes").click();
  assert.equal(byId("qwen-concurrency").value, "1");
  change("3");
  snapshots.push(unavailable("Saving limits failed"), unavailable("Status unavailable"));
  await press("providers-save");
  assert.match(byId("panel-providers").textContent, /could not confirm/i);
  assert.ok(byId("providers-save").disabled);
  await press("providers-refresh");
  assert.equal(byId("providers-save").disabled, false);
  assert.equal(byId("qwen-concurrency").value, "3");
  assert.equal(posts().length, 4);
  responses.models = { models: [{ id: "qwen-max" }] };
  card.querySelector(".kv .btn-link").click();
  await idle();
  assert.equal(location.hash, "#models");
  assert.match(byId("panel-models").querySelector("tbody").textContent, /qwen-max/);
  snapshots.push(Response.json({}, { status: 404 }));
  await press("tab-providers");
  assert.match(byId("panel-providers").textContent, /update the proxy/i);
});
