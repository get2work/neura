// Real dashboard modules and events, with the DOM stand-in and no network.
import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load, loadDashboard } from "./assets.mjs";

const { createStatus } = await load("status.js");
const { el, fmtTime } = await load("dom.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const server = { base_url: "https://proxy.example/api/v1", version: "1.2" };
const mcp = "http://[::1]:8264/mcp";
const mlx = { mode: "external", state: "ready", model: "Qwen3.5-4B-4bit", attempts: 7, repaired: 5, rejected: 1, last_ms: 123 };
const mode = "QWEN_PROXY_MLX_MODE";

function overview() {
  const panel = el("section");
  const status = createStatus(panel, { refresh() {} });
  const update = (health, info = server) => status.update({ health, server: info });
  return { panel, update, status };
}

function clipboard(t) {
  const copied = [];
  navigator.clipboard = { writeText: async (text) => copied.push(text) };
  t.after(() => delete navigator.clipboard);
  return copied;
}

test("API and Models keep the public path, MCP uses only the reported local URL", async (t) => {
  const copied = clipboard(t);
  const { panel, update } = overview();
  update({ mcp_url: mcp });
  const buttons = () => panel.querySelectorAll(".connections .copy-btn");
  const first = buttons();
  for (const button of first) button.click();
  await idle();
  assert.deepEqual(copied, [server.base_url, `${server.base_url}/models`, mcp]);
  update({ mcp_url: mcp });
  assert.equal(buttons()[2], first[2], "a poll preserves the focused button");
  update({ mcp_url: null });
  assert.equal(buttons().length, 2);
  assert.ok(!panel.textContent.includes(mcp));
  update({}, {});
  assert.equal(buttons().length, 0);
  assert.ok(!panel.textContent.includes("undefined"));
});

test("clipboard refusal leaves a selectable URL, not a stale field after the proxy changes", async () => {
  const { panel, update } = overview();
  update({ mcp_url: mcp });
  panel.querySelectorAll(".connections .copy-btn")[2].click();
  await idle();
  assert.equal(panel.querySelector(".copy-fallback").value, mcp);
  update({});
  assert.equal(panel.querySelector(".copy-fallback"), null);
});

test("MLX reports counts, zero latency and state changes, and clears stale errors and model data", () => {
  const { panel, update } = overview();
  update({ mlx });
  const section = panel.querySelector(".assistance");
  assert.match(section.textContent, /Ready/);
  assert.ok(section.textContent.includes(mlx.model));
  assert.equal(section.querySelector(".mlx-runtime").textContent, "External · OpenAI compatible");
  assert.match(section.textContent, /Local repair attempts7/);
  assert.match(section.textContent, /5 repaired · 1 suggestion rejected/);
  assert.match(section.textContent, /Last local inference \(repair or review\)123 ms/);
  update({ mlx: { ...mlx, mode: "managed", state: "starting", version: "1.3", auto_update: true, attempts: 0, repaired: 0, rejected: 0, last_ms: null } });
  assert.match(section.textContent, /Starting/);
  assert.equal(section.querySelector(".mlx-runtime").textContent, "Managed · MLX-VLM · 1.3 · Weekly updates");
  assert.doesNotMatch(section.textContent, /123 ms|0 ms|5 repaired|suggestion rejected/);
  update({ mlx: { ...mlx, state: "unavailable", error: "<img> offline" } });
  assert.equal(section.querySelector("img"), null);
  assert.match(section.textContent, /Unavailable/);
  assert.match(section.textContent, /<img> offline/);
  update({ mlx: { ...mlx, state: "busy", last_ms: 0 } });
  assert.match(section.textContent, /Busy/);
  assert.match(section.textContent, /0 ms/);
  assert.doesNotMatch(section.textContent, /offline/);
  update({});
  assert.ok(!section.textContent.includes(mlx.model));
  assert.ok(section.hidden || /not reported/i.test(section.textContent));
});

test("a flagged review can take 512 ms with normal calls returned and no repair attempts", () => {
  const { panel, update } = overview();
  update({ tool_calls: 23, mlx: { ...mlx, attempts: 0, repaired: 0, rejected: 0, last_ms: 512,
    review: "suspicious", reviews: 1, flagged: 1, last_verdict: "tool_leak" } });
  const section = panel.querySelector(".assistance");
  assert.match(section.textContent, /Tool calls returned23/);
  assert.match(section.textContent, /Web \+ Code since startup.*not executions/);
  assert.match(section.textContent, /Normal calls skip local repair/);
  assert.match(section.textContent, /Local repair attemptsNone yet/);
  assert.match(section.textContent, /Last local inference \(repair or review\)512 ms/);
  assert.match(section.textContent, /Suspicious replies · 1 review · 1 flagged · last: tool leak/);
  assert.match(section.textContent, /Flags don’t confirm repairs/);
  assert.doesNotMatch(section.textContent, /0 of 0|[Rr]ejected|Last call/);
});

test("returned calls stay visible with assistance off and disappear on legacy status, not at zero", () => {
  const { panel, update } = overview();
  const section = panel.querySelector(".assistance");
  const calls = section.querySelector(".assistance-calls");
  const off = { state: "off", mode: "off" };
  update({ mlx: off, tool_calls: 14 });
  assert.equal(calls.hidden, false);
  assert.match(calls.textContent, /Tool calls returned14/);
  assert.equal(section.querySelector(".mlx-metrics").hidden, true);
  update({ mlx: off, tool_calls: 0 });
  assert.equal(calls.hidden, false);
  assert.match(calls.textContent, /Tool calls returned0/);
  update({ mlx });
  assert.equal(calls.hidden, true);
  assert.equal(calls.querySelector("dd").textContent, "");
  assert.equal(section.querySelector(".mlx-metrics").hidden, false);
  assert.match(section.textContent, /Local repair attempts7/);
  update({ tool_calls: 21 });
  assert.equal(calls.hidden, false);
  assert.match(calls.textContent, /Tool calls returned21/);
  assert.match(section.textContent, /Not reported/);
});

test("review is separate from repairs, and missing review data removes prior counts", () => {
  const { panel, update } = overview();
  const summary = panel.querySelector(".mlx-review");
  update({ mlx: { ...mlx, review: "off", reviews: 0, flagged: 0 } });
  assert.equal(summary.textContent, "Review: Off");
  update({ mlx: { ...mlx, review: "suspicious", reviews: 3, flagged: 2, last_verdict: "simulated_result" } });
  assert.match(summary.textContent, /Suspicious replies · 3 reviews · 2 flagged · last: simulated result/);
  update({ mlx: { ...mlx, review: "all", reviews: 1, flagged: 0, last_verdict: "clean" } });
  assert.match(summary.textContent, /buffered.*1 review · 0 flagged · last: clean/);
  update({ mlx });
  assert.equal(summary.textContent, "");
});

test("recent activity has distinct empty, error, single and multiple request states", () => {
  const { panel, status } = overview();
  const chart = panel.querySelector(".act-chart");
  const note = panel.querySelector(".act-note");
  const request = { endpoint: "/v1/chat/completions", status: 200, timing: { total_ms: 300, first_byte_ms: 120 } };
  status.activity([]);
  assert.match(note.textContent, /No completed/);
  assert.equal(panel.querySelector(".act-figures").hidden, true);
  status.activity(null);
  assert.match(note.textContent, /Could not/);
  status.activity([request]);
  assert.equal(chart.hidden, true);
  assert.equal(panel.querySelector(".act-figures").hidden, false);
  status.activity([request, { ...request, status: 500 }]);
  assert.equal(chart.hidden, false);
  assert.match(panel.querySelector(".act-figures").textContent, /1 of 2/);
});

function turn(total_ms, first_byte_ms, t) {
  return { endpoint: "/v1/chat/completions", status: 200, timing: { total_ms, first_byte_ms }, t, project: "private" };
}

function graph(panel) {
  const svg = panel.querySelector(".act-chart .spark");
  const overlay = panel.querySelector(".act-overlay");
  const tip = panel.querySelector(".act-tip");
  svg.getBoundingClientRect = () => ({ left: 100, width: 640 });
  overlay.style.setProperty = (name, value) => { overlay.style[name] = value; };
  const send = (type, init) => svg.dispatchEvent(new Event(type, init));
  return { svg, overlay, tip, send };
}

test("nearest timed turn follows the stretched chart, including a stationary pointer across polls", () => {
  const { panel, status } = overview();
  const t = "2026-07-08T12:34:56Z";
  status.activity([turn(62000, 0), turn(null, 900), turn(1200, null, "private"), turn(340, 100, t)]);
  assert.match(panel.querySelector(".act-note").textContent, /3 turns/);
  assert.match(panel.querySelector(".act-figures").textContent, /Median total1.20 sMedian first byte50 ms/);
  const { svg, overlay, tip, send } = graph(panel);
  assert.equal(svg.querySelector("title"), null);
  assert.equal(overlay.hidden, true);
  send("pointermove", { clientX: 100 });
  assert.equal(overlay.hidden, false);
  assert.ok(tip.textContent.includes(fmtTime(t)));
  assert.match(tip.textContent, /Total340 msFirst byte100 ms/);
  assert.equal(overlay.style["--x"], "0.625%");
  send("pointermove", { clientX: 263 });
  assert.match(tip.textContent, /Request 2 of 3Total1.20 sFirst byten\/a/);
  assert.equal(overlay.style["--x"], "50%");
  send("pointermove", { clientX: 740 });
  assert.match(tip.textContent, /Total1 min 2 sFirst byte0 ms/);
  assert.equal(overlay.style["--x"], "99.375%");
  assert.ok(Math.abs(parseFloat(overlay.style["--y"]) - 12) < 0.1);
  status.activity([turn(510, 80), turn(1000, 30)]);
  assert.match(tip.textContent, /Total510 msFirst byte80 ms/);
  assert.doesNotMatch(panel.querySelector(".act-chart").textContent, /private/);
  document.dispatchEvent(new Event("keydown", { key: "Escape" }));
  assert.equal(overlay.hidden, true);
  send("pointermove", { clientX: 110 });
  send("pointerleave");
  assert.equal(overlay.hidden, true);
});

test("keyboard and touch inspect the chart and dismiss without leaving a stale selection", () => {
  const { panel, status } = overview();
  status.activity([turn(2000), turn(0)]);
  const { svg, overlay, tip, send } = graph(panel);
  assert.equal(svg.tabIndex, 0);
  send("focus");
  assert.equal(overlay.hidden, false);
  assert.match(tip.textContent, /Total2.00 s/);
  assert.equal(send("keydown", { key: "ArrowLeft" }), false);
  assert.match(svg.getAttribute("aria-valuetext"), /Total 0 ms/);
  send("keydown", { key: "ArrowRight" });
  assert.match(tip.textContent, /Total2.00 s/);
  send("blur");
  assert.equal(overlay.hidden, true);
  send("pointerdown", { clientX: 110, pointerType: "touch" });
  send("pointerleave", { pointerType: "touch" });
  assert.equal(overlay.hidden, false);
  assert.match(tip.textContent, /Total0 msFirst byten\/a/);
  document.dispatchEvent(new Event("pointerdown"));
  assert.equal(overlay.hidden, true);
  send("focus");
  status.activity([turn(50), turn(-1), turn(Infinity)]);
  assert.equal(overlay.hidden, true);
  assert.equal(panel.querySelector(".act-chart").hidden, true);
  assert.equal(svg.getAttribute("aria-valuetext"), null);
});

test("Off leads to the setup in Settings, without a command, and a poll leaves the button alone", () => {
  const panel = el("section");
  const opened = [];
  const status = createStatus(panel, { refresh() {}, openSettings: (name) => opened.push(name) });
  const off = { health: { mlx: { mode: "off", state: "off" } }, server };
  status.update(off);
  const setup = panel.querySelector(".assistance").querySelectorAll("button").find((node) => node.textContent === "Set up a local model");
  assert.equal(setup.hidden, false);
  setup.click();
  assert.deepEqual(opened, ["Local assistance"]);
  status.update(off);
  assert.ok(panel.contains(setup));
  assert.doesNotMatch(panel.querySelector(".assistance").textContent, /(?:neura|qwen-proxy) config|terminal/);
  status.update({ health: { mlx }, server });
  assert.equal(setup.hidden, true);
});

test("page heartbeat feeds both tabs; Settings opens at the locked mode of an older server even with a previous filter", async (t) => {
  const groups = [{ name: "Local assistance", settings: [
    { key: mode, label: "MLX mode", locked: true, value: "off", default: "off", restart: true },
    { key: "QWEN_PROXY_MLX_TIMEOUT", label: "Timeout", input: "number", value: "4", default: "4" },
    { key: "QWEN_PROXY_MLX_REVIEW", label: "Review", locked: true, value: "off", default: "off", restart: true },
    { key: "QWEN_PROXY_MLX_AUTO_UPDATE", label: "Updates", kind: "bool", locked: true, value: false, default: false, restart: true },
    { key: "QWEN_PROXY_MLX_URL", label: "URL", locked: true, value: "", default: "", restart: true },
    { key: "QWEN_PROXY_MLX_MODEL_ID", label: "Model ID", locked: true, value: "", default: "", restart: true },
  ] }];
  const responses = {
    session: { token: "stub" }, status: { server, health: { mlx, mcp_url: mcp, tool_calls: 36 } }, usage: { updated_at: new Date().toISOString() },
    settings: { groups }, mcp: { servers: [] }, "requests?limit=60": { requests: [turn(800, 130), turn(400, 50)] },
  };
  const calls = await loadDashboard(t, responses);
  const $ = (id) => document.getElementById(id);
  assert.equal(calls.filter(([, path]) => path === "/ui/api/status").length, 1);
  assert.equal($("panel-status").querySelector(".panel-sub").textContent, "Centralized Intelligence Network");
  assert.match($("panel-status").querySelector(".assistance").textContent, /Tool calls returned36/);
  const chart = graph($("panel-status"));
  chart.send("pointermove", { clientX: 700 });
  assert.match(chart.tip.textContent, /Total800 msFirst byte130 ms/);
  const incoming = $("panel-mcp").querySelector(".mcp-incoming");
  assert.ok(incoming.textContent.includes(mcp));
  assert.match(incoming.textContent, /ask_qwen/);
  assert.match($("panel-mcp").textContent, /Downstream servers/);
  const copied = clipboard(t);
  incoming.querySelector(".copy-btn").click();
  assert.deepEqual(copied, [mcp]);
  const settings = $("panel-settings");
  const search = settings.querySelector(".input-search");
  search.value = "Timeout";
  $("panel-status").querySelector(".assistance .btn-link").click();
  assert.equal(location.hash, "settings/models");
  location.hash = "#settings/models";
  window.dispatchEvent(new Event("hashchange"));
  await idle();
  assert.equal(settings.hidden, false);
  assert.equal(chart.overlay.hidden, true);
  assert.equal(search.value, "");
  assert.match(document.activeElement.textContent, /^Local assistance/);
  const locked = settings.querySelector(".setting");
  assert.equal(locked.hidden, false);
  assert.equal(locked.querySelector("select, input"), null);
  assert.ok(locked.textContent.includes(`neura config set ${mode} VALUE`));
  assert.equal(settings.querySelector(".setup"), null, "that server has no routes for the setup");
  search.value = "not found";
  search.dispatchEvent(new Event("input"));
  assert.equal(locked.hidden, true);
  settings.querySelector(".state .btn").click();
  assert.equal(locked.hidden, false);
  responses.status.health.mcp_url = null;
  location.hash = "#mcp";
  window.dispatchEvent(new Event("hashchange"));
  await idle();
  assert.equal(incoming.querySelector(".copy-btn"), null);
  assert.match(incoming.textContent, /loopback/);
  assert.match($("panel-mcp").textContent, /No downstream servers configured/);
  responses["requests?limit=200"] = responses["requests?limit=60"];
  location.hash = "#requests";
  window.dispatchEvent(new Event("hashchange"));
  await idle();
  const summary = $("panel-requests").querySelector(".spark-inline");
  assert.equal(summary.getAttribute("role"), "img");
  assert.equal(summary.tabIndex, -1);
  assert.match(summary.querySelector("title").textContent, /2 shown requests/);
  assert.deepEqual(calls.filter(([method]) => method !== "GET"), []);
});
