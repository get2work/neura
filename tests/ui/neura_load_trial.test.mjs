import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalLab } = await load("local_lab.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const button = (node) => node?.querySelectorAll("button").find((item) => item.textContent === "Load settings");

function trial(letter, objective = "optimize") {
  const repo = `owner/${letter}`;
  return { id: letter.repeat(64), repo, at: 1700000000, objective, engine: "llama", accelerator: "vulkan", context: 8192,
    validated: true, stale: false, settings: { mode: "managed", engine: "llama", accelerator: "vulkan", model: repo,
      preset: "custom", context: 8192, concurrency: 1, gpu_layers: -1, tuning: { kv_k: "q8_0", kv_v: "q8_0" } },
    ...(objective === "optimize" ? { workload: 2, extended: true, model_index: 1, run_id: "1".repeat(32), target_context: 8192,
      metrics: { retained: true, verified_context: 8064, context_prompt_tokens: 8064, generation_tps: 25, repetitions: 3, parallel: 1,
        quality_version: 1, quality_total: 4, quality_passed: 3, quality_checks: { Arithmetic: false, "JSON structure": true, "Instruction following": true, "Lookup and logic": true } } }
      : { workload: 1, metrics: { generation_tps: 23, total_ms: 125, retained: null } }) };
}

function setup(t, options = {}) {
  const current = trial("a"), extra = { ...trial("b"), stale: true, model_index: 2 };
  const old = { ...trial("c"), stale: true, run_id: "2".repeat(32) };
  const single = { ...trial("d", "generation"), stale: true };
  const bench = { state: "complete", objective: "optimize", run_id: current.run_id, run_ids: [current.id, extra.id],
    results: [current, extra, old, single] };
  const data = { device_id: "desktop", state: "stopped", active: 0, queued: 0, config_stamp: "f".repeat(64), model_configs: [],
    settings: { mode: "managed", context: 8192 }, benchmark: bench };
  const owner = { dirty: false, calls: [], posts: [], load() {} };
  const { node, update } = createLocalLab({ dirty: () => owner.dirty, post: (...args) => owner.posts.push(args), refresh() {},
    remote: false, onLoadTrial(row) { owner.calls.push(row); return owner.load(); }, ...options });
  document.body.append(node);
  t.after(() => { document.body.focus(); node.remove(); assert.deepEqual(owner.posts, []); });
  const show = () => { const next = structuredClone(data); update(next); return next.benchmark.results; };
  show();
  const history = node.querySelector(".lab-history");
  const comparison = node.querySelector(".model-comparison");
  const item = (row) => history.querySelector(`details[data-id="${row.id}"]`)?.closest(".lab-trial");
  const action = (row) => button(item(row));
  const column = (row) => button(comparison.querySelector(`th[data-id="${row.id}"]`));
  return { node, data, bench, current, extra, old, single, owner, show, update, history, comparison, action, item, column };
}

test("stale, queued and earlier settings load as drafts from history or comparison, including partial checks and no observed KV", async (t) => {
  const { data, owner, show, old, current, extra, single, action, item, column, history, comparison } = setup(t);
  for (const row of [old, current, extra, single]) {
    const load = action(row);
    assert.ok(!load.disabled && !load.closest("details[data-id]"));
    assert.ok(load.getAttribute("aria-label").includes(row.repo));
  }
  assert.match(history.textContent, /requested settings.*draft/i);
  assert.match(comparison.textContent, /draft.*sav.*start/i);
  assert.ok(column(current) && column(extra));
  data.telemetry = { cpu_percent: 22 };
  const latest = show();
  for (const [control, index] of [[action(single), 3], [column(extra), 1], [action(old), 2]]) {
    control.click();
    assert.equal(owner.calls.at(-1), latest[index]);
    await idle();
  }
  const input = item(old).querySelector("input");
  input.checked = true;
  input.dispatchEvent(new Event("change"));
  history.querySelectorAll("button").find((item) => item.textContent === "Compare selected").click();
  column(old).click();
  assert.equal(owner.calls.at(-1), latest[2]);
  assert.equal(owner.calls.length, 4);
  assert.ok(!document.querySelector("dialog"));
});

test("completed single objectives need elapsed time, and context also needs verified retrieval", (t) => {
  const { single, action, show } = setup(t);
  for (const objective of ["prompt", "throughput", "quality", "model", "power", "sustained"]) {
    single.objective = objective;
    show();
    assert.ok(action(single), objective);
  }
  single.objective = "context";
  show();
  assert.ok(!action(single));
  Object.assign(single.metrics, { retained: true, verified_context: 8064 });
  show();
  assert.ok(action(single));
  single.metrics.verified_context = 8193;
  show();
  assert.ok(!action(single));
});

test("screens, missing or conflicting evidence, failed runs and MCP never offer Load settings", (t) => {
  const { current, single, action, column, show, bench } = setup(t);
  assert.ok(action(current) && column(current) && action(single));
  const baseline = structuredClone(current);
  for (const change of [{ validated: false }, { reason: "Not tested" }, { context: 16384 }, { settings: {} }, { objective: "mcp" },
    { objective: "other" }, { accelerator: 1 }, { settings: { ...current.settings, mode: "external" } }, { settings: { ...current.settings, tuning: [] } },
    ...[{ screening: true }, { retained: false }, { verified_context: null }, { miss_tokens: 45 }, { quality_passed: 0 }, { quality_passed: 4 },
      { generation_tps: 0 }, { quality_checks: null }].map((values) => ({ metrics: { ...current.metrics, ...values } }))]) {
    bench.results[0] = { ...baseline, ...change };
    show();
    assert.ok(!action(current) && !column(current), JSON.stringify(change));
  }
  bench.results[0] = current;
  bench.results.push(structuredClone(current));
  single.metrics.total_ms = 0;
  show();
  assert.ok(!action(current) && !column(current) && !action(single));
  bench.results.pop();
  current.id = "bad";
  show();
  assert.ok(!action(current));
});

test("only a direct dashboard with a valid stamp, model configs and a callback offers drafts", (t) => {
  for (const options of [{ remote: true }, { onLoadTrial: null }]) assert.ok(!button(setup(t, options).node));
  const { data, show, action, extra, owner, node } = setup(t);
  const saved = action(extra);
  for (const [key, value] of [["config_stamp", ""], ["config_stamp", "x".repeat(64)], ["model_configs", null], ["model_configs", {}]]) {
    const previous = data[key];
    data[key] = value;
    show();
    assert.ok(!button(node));
    data[key] = previous;
    show();
  }
  saved.dispatchEvent(new Event("click"));
  assert.equal(owner.calls.length, 0);
});

test("busy and unsaved states block both actions, including synthetic clicks and edits before the poll", (t) => {
  const { data, bench, owner, show, current, action, column } = setup(t);
  owner.dirty = true;
  action(current).click();
  owner.dirty = false;
  for (const [target, key, value] of [[owner, "dirty", true], [data, "state", "starting"], [data, "active", 1], [data, "queued", 1],
    [bench, "busy", true], [bench, "state", "running"], [bench, "state", "cancelling"], [bench, "state", "unavailable"]]) {
    const previous = target[key];
    target[key] = value;
    show();
    for (const control of [action(current), column(current)]) {
      assert.ok(control.disabled, key);
      control.dispatchEvent(new Event("click"));
    }
    target[key] = previous;
  }
  show();
  assert.ok(!column(current).disabled);
  assert.equal(owner.calls.length, 0);
});

test("redraw preserves keyboard focus by trial and discards events from replaced, disconnected and former-host controls", (t) => {
  const { data, bench, owner, update, show, current, action, column, node } = setup(t);
  for (const find of [action, column]) {
    const before = find(current);
    before.focus();
    current.metrics.generation_tps++;
    show();
    assert.equal(document.activeElement, find(current));
    before.dispatchEvent(new Event("click"));
  }
  for (const change of [() => data.device_id = "another", () => data.config_stamp = "b".repeat(64), () => update(null)]) {
    const controls = [action(current), column(current)];
    change();
    show();
    for (const control of controls) control.dispatchEvent(new Event("click"));
  }
  const control = column(current);
  bench.results.shift();
  show();
  control.dispatchEvent(new Event("click"));
  node.remove();
  button(node).click();
  assert.equal(owner.calls.length, 0);
});

test("one pending draft across both views; errors stay near its actions and never expose raw details or follow a host switch", async (t) => {
  const { data, owner, show, current, extra, action, item, column, node } = setup(t);
  let reject;
  owner.load = () => new Promise((_, fail) => { reject = fail; });
  action(current).click();
  show();
  assert.ok(column(extra).disabled && action(current).disabled);
  assert.match(item(current).textContent, /Loading/);
  column(extra).dispatchEvent(new Event("click"));
  assert.equal(owner.calls.length, 1);
  reject(new Error("private/path"));
  await idle();
  assert.match(item(current).textContent, /could not load/i);
  assert.doesNotMatch(node.textContent, /private|Loading/);
  assert.ok(!column(current).disabled);
  column(current).click();
  data.device_id = "laptop";
  show();
  reject(new Error("private/path"));
  await idle();
  assert.doesNotMatch(node.textContent, /private|Loading|could not load/i);
  assert.equal(owner.calls.length, 2);
});
