import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalLab } = await load("local_lab.js");
const { fmtFull, fmtInt } = await load("dom.js");

function trial(id, at, generation, latency) {
  return { id, at, objective: "optimize", repo: "owner/model", quant: "Q4_K_M", engine: "llama", accelerator: "vulkan",
    context: 8192, run_id: "run", model_index: 1, validated: true, stale: false,
    settings: { context: 8192, gpu_layers: -1, tuning: { kv_k: "q8_0", kv_v: "q4_0", batch: 512, ubatch: 128 } },
    metrics: { quality_version: 1, quality_total: 4, quality_passed: 3, quality_checks: { order: true, math: false, json: true, recall: true },
      retained: true, verified_context: 8000, generation_tps: generation, ttft_ms: latency, observed_gpu_layers: 0 } };
}

function setup(t, results) {
  const bench = { objective: "optimize", state: "complete", results, run_id: "run", run_ids: results.filter((r) => r.run_id === "run").map((r) => r.id) };
  const data = { benchmark: bench, device_id: "first", settings: { mode: "managed", context: 8192, model: "owner/model" },
    engine: "llama", accelerator: "vulkan", active: 0, queued: 0, verified: true, state: "ready" };
  const posts = [];
  const { node, update } = createLocalLab({ dirty: () => false, refresh() {}, post: async (path) => posts.push(path) });
  document.body.append(node);
  t.after(() => { node.remove(); document.body.focus(); assert.deepEqual(posts, []); });
  const show = () => update(structuredClone(data));
  show();
  const history = node.querySelector(".lab-history");
  const detail = (id) => history.querySelector(`details[data-id="${id}"]`);
  const ids = () => history.querySelectorAll("details[data-id]").map((item) => item.dataset.id);
  const input = (id) => detail(id).closest(".lab-trial").querySelector("input");
  const select = (name, value) => change(history.querySelectorAll("select").find((item) => item.getAttribute("aria-label").startsWith(name)), value);
  const button = (name) => history.querySelectorAll("button").find((item) => item.textContent === name);
  return { node, data, bench, show, history, detail, ids, input, button, select };
}

function change(control, value) {
  if (control.type === "checkbox") control.checked = value;
  else control.value = value;
  control.dispatchEvent(new Event("change", { bubbles: true }));
}

test("metric order is opt-in, direction-aware and stable with no invented scores or winner", (t) => {
  const { history, ids, select, detail, bench } = setup(t, [trial("a", 100, 51, 12), trial("b", 102, 40, 0), trial("c", 101, 51, null)]);
  assert.deepEqual(ids(), ["b", "c", "a"]);
  select("Sort", "metric");
  assert.deepEqual(ids(), ["c", "a", "b"]);
  assert.match(history.textContent, /Higher is better/);
  select("Compare", "ttft_ms");
  assert.deepEqual(ids(), ["b", "a", "c"]);
  assert.match(history.textContent, /Lower is better/);
  assert.deepEqual(history.querySelectorAll("meter").map((meter) => [meter.value, meter.getAttribute("max")]), [[0, "12"], [12, "12"]]);
  assert.equal(detail("c").querySelector(".lab-score strong").textContent, "Unavailable");
  assert.equal(history.querySelector("[style]"), null);
  assert.doesNotMatch(history.textContent, /Recommended|Winner/);
  assert.deepEqual(bench.results.map((row) => row.id), ["a", "b", "c"]);
});

test("history keeps requested and observed settings, verification, reused time and grouped checks distinct", (t) => {
  const row = trial("ref", 1700000000, 12, 1200);
  row.baseline = row.stale = true;
  row.revision = "<img>";
  Object.assign(row.metrics, { observed_kv_k: "f16", observed_kv_v: "f16", reused_at: 1600000000, peak_gpu_shared_gb: null });
  const { detail, history } = setup(t, [row]);
  const summary = detail("ref").querySelector("summary").textContent;
  assert.match(summary, /Baseline.*3\/4 checks passed.*Q4_K_M.*Actual KV f16\/f16.*Actual GPU layers: 0.*Batch 512\/128.*Stale.*Compare only/);
  assert.ok(!summary.includes(row.repo));
  assert.ok(history.querySelector(".panel-sub").textContent.includes(row.repo));
  assert.ok(summary.includes(fmtFull(row.at)));
  assert.ok(summary.includes(`${fmtInt(row.context)} tokens`));
  const expanded = detail("ref").querySelector(".history-detail").textContent;
  assert.match(expanded, /<img>.*GPU layers: Auto.*kv k: q8_0.*kv v: q4_0.*Reused from.*Peak shared GPU memory: Unavailable.*math: Fail/);
  assert.ok(expanded.includes(fmtFull(row.metrics.reused_at)));
  assert.equal(history.querySelector("img"), null);
  assert.ok(history.querySelectorAll(".history-facts").length >= 3);
});

test("filters preserve picks and open details, including across a changing run, but not a device switch", (t) => {
  const screen = trial("s", 3, 150, 12);
  screen.metrics.screening = true;
  screen.context = 4096;
  const old = { ...trial("old", 1, 400, 7), stale: true, run_id: "past" };
  const { data, history, bench, detail, select, ids, input, show, button } = setup(t, [old, screen, trial("a", 4, 9, 20)]);
  assert.match(history.textContent, /Different context windows/);
  change(input("s"), true);
  detail("s").open = true;
  select("Filter", "final");
  assert.deepEqual(ids(), ["a", "old"]);
  assert.match(history.textContent, /1 hidden by filter/);
  select("Filter", "history");
  assert.deepEqual(ids(), ["old"]);
  select("Filter", "screen");
  assert.deepEqual(ids(), ["s"]);
  assert.ok(detail("s").open && input("s").checked);
  select("Filter", "run");
  assert.deepEqual(ids(), ["a", "s"]);
  input("s").focus();
  bench.results.unshift(trial("new", 5, 80, 8));
  bench.run_ids.push("new");
  show();
  assert.deepEqual(ids(), ["new", "a", "s"]);
  assert.equal(document.activeElement, input("s"));
  assert.ok(detail("s").open && input("s").checked);
  data.device_id = "second";
  show();
  assert.deepEqual(ids(), ["new", "a", "s", "old"]);
  assert.ok(!input("s").checked && !detail("s").open && button("Compare selected").disabled);
});

test("Compare selected sends up to four optimizer trials to the comparison, not to the host", (t) => {
  const rows = ["a", "b", "c", "d", "e"].map((id, i) => trial(id, i, 12 + i, i));
  const { node, history, input, button, show } = setup(t, rows);
  const send = button("Compare selected");
  assert.ok(send.disabled);
  const picks = ["a", "d", "c", "b"];
  for (const id of picks) change(input(id), true);
  assert.ok(input("e").disabled);
  change(input("e"), true);
  assert.ok(!input("e").checked);
  assert.match(history.textContent, /4 of 4 optimizer trials selected/);
  send.click();
  const columns = () => node.querySelectorAll(".model-comparison thead th[data-id]").map((cell) => cell.dataset.id);
  assert.deepEqual(columns(), picks);
  rows.shift();
  show();
  assert.ok(!input("e").disabled);
  assert.match(history.textContent, /3 of 4 optimizer trials selected/);
  button("Clear selection").click();
  assert.ok(send.disabled && !input("b").checked);
  change(input("e"), true);
  send.click();
  assert.deepEqual(columns(), ["e"]);
  assert.ok(!document.querySelector("dialog"));
});

test("Quick's first screen and final keep manual columns and checks until removal or a different run", (t) => {
  const rows = ["a", "b"].map((id) => ({ ...trial(id, 1, 12, 20), run_id: "past" }));
  const { bench, input, button, node, show } = setup(t, rows);
  bench.state = "running";
  show();
  change(input("b"), true);
  change(input("a"), true);
  button("Compare selected").click();
  const columns = () => node.querySelectorAll(".model-comparison thead th[data-id]").map((cell) => cell.dataset.id);
  for (const id of ["screen", "final"]) {
    const row = trial(id, 2, 15, 10);
    row.metrics.screening = id === "screen";
    bench.run_ids.push(id);
    rows.unshift(row);
    show();
    assert.deepEqual(columns(), ["b", "a"]);
    assert.ok(input("a").checked && input("b").checked);
  }
  rows.pop();
  show();
  assert.deepEqual(columns(), ["a"]);
  bench.run_id = "next";
  bench.run_ids = [];
  show();
  assert.deepEqual(columns(), []);
  assert.ok(!input("a").checked && button("Compare selected").disabled);
});

test("Quick ordinals follow execution within each model and phase across history, picker and columns", (t) => {
  const rows = [];
  for (const model of [1, 2]) {
    for (const screening of [true, false]) {
      for (let index = 1; index <= (screening ? 6 : 2); index++) {
        const id = `${model}-${screening ? "screen" : "final"}-${index}`;
        const row = trial(id, rows.length, index, 10);
        row.repo = `owner/${model}-very-long-repeated-model-name-and-suffix`;
        row.model_index = model;
        row.baseline = index === 1;
        row.metrics.screening = screening;
        rows.push(row);
      }
    }
  }
  const { input, detail, select, button, node, show } = setup(t, rows);
  rows.reverse();
  show();
  select("Sort", "metric");
  select("Filter", "final");
  const picks = [["1-final-1", "Trial 1 · Baseline"], ["1-final-2", "Trial 2"], ["2-final-2", "Trial 2"]];
  for (const [id] of picks) change(input(id), true);
  select("Filter", "screen");
  picks.push(["2-screen-6", "Preliminary screen 6"]);
  change(input("2-screen-6"), true);
  select("Filter", "all");
  button("Compare selected").click();
  const comparison = node.querySelector(".model-comparison");
  for (const [id, label] of picks) {
    const row = rows.find((item) => item.id === id);
    const summary = detail(id).querySelector("summary");
    const title = summary.querySelector(".history-title strong").textContent;
    assert.ok(title.startsWith(label), title);
    if (!row.baseline) assert.match(title, /KV.*q8_0\/q4_0.*Batch 512\/128/);
    assert.ok(!summary.textContent.includes(row.repo));
    assert.ok(summary.textContent.includes(`Model ${row.model_index}`));
    assert.ok(input(id).getAttribute("aria-label").includes(row.repo));
    assert.ok(detail(id).querySelector(".history-detail").textContent.includes(row.repo));
    const header = comparison.querySelector(`th[data-id="${id}"]`).textContent;
    assert.ok(header.includes(label) && header.includes(`Model ${row.model_index}`));
    assert.ok(comparison.querySelectorAll("input").find((item) => item.value === id).closest("label").textContent.includes(label));
  }
});

test("no current run, no metrics or older non-optimizer rows don't offer phantom comparisons", (t) => {
  const { bench, detail, input, select, ids, history, show } = setup(t, [{ id: "legacy", objective: "generation" },
    { id: "empty", objective: "optimize", metrics: {}, validated: false }]);
  delete bench.run_id;
  delete bench.run_ids;
  show();
  assert.ok(!input("legacy") && !input("empty"));
  assert.match(detail("legacy").textContent, /Unverified.*Unavailable.*No measurements reported/);
  assert.match(detail("empty").textContent, /Retained: Not tested/);
  assert.doesNotMatch(history.textContent, /undefined|NaN|Infinity|Recommended/);
  select("Filter", "run");
  assert.deepEqual(ids(), []);
  assert.match(history.textContent, /No results match/);
  select("Filter", "history");
  assert.deepEqual(ids(), ["legacy", "empty"]);
});

test("conflicting trial IDs and missing identifiers cannot select another result", (t) => {
  const { history, button, input, bench, show } = setup(t, [trial("a", 3, 8, 40), trial("b", 4, 8, 40)]);
  const old = input("a");
  change(old, true);
  bench.results.push(trial("a", 2, 20, 15), trial(" ", 1, 50, 2));
  show();
  change(old, true);
  assert.deepEqual(history.querySelectorAll("input").map((item) => item.value), ["b"]);
  assert.ok(button("Compare selected").disabled);
});

test("a poll doesn't reset the list's scroll when the user is reading further down", (t) => {
  const { history, show, bench } = setup(t, [trial("a", 5, 12, 9)]);
  const list = history.querySelector(".lab-list");
  list.scrollTop = 120;
  bench.results.push(trial("b", 4, 5, 8));
  show();
  assert.equal(list.scrollTop, 120);
});
