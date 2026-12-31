import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createComparison } = await load("model_comparison.js");
const { fmtInt } = await load("dom.js");
const columns = (node) => node.querySelectorAll("thead th[data-id]").map((item) => item.dataset.id);
const selected = (node) => node.querySelectorAll("input").filter((item) => item.checked).map((item) => item.value);
const button = (node, label) => node.querySelectorAll("button").find((b) => !b.hidden && b.textContent === label);
const cells = (node, metric) => node.querySelector(`tr[data-metric="${metric}"]`).querySelectorAll("td");

function trial(id, rate = 400, kv = "q8_0") {
  return { id, objective: "optimize", repo: "owner/very-long-model-name-with-repeated-words-and-suffix", version: "v123",
    hardware: "machine", engine: "llama", accelerator: "vulkan", quant: "Q4_K_M", revision: "main", model_index: 1,
    run_id: "now", validated: true, stale: false, baseline: id === "base", workload: 2, context: 65536, target_context: 65536,
    settings: { gpu_layers: -1, concurrency: 1, tuning: { kv_k: kv, kv_v: kv, batch: 512 } },
    metrics: { quality_version: 1, quality_total: 4, quality_passed: 4, quality_checks: { order: true, logic: true, math: true, json: true },
      verified_context: 65408, retained: true, generation_tps: 20, context_priority: true, context_input_tps: rate, context_ttft_ms: 2000,
      peak_ram_gb: 8, peak_vram_gb: 0, context_cpu_avg_percent: 0, context_cpu_samples: 2, observed_kv_k: kv, observed_kv_v: kv } };
}

test("one model keeps its automatic result and can show the top challenger against the baseline", () => {
  const { node, update } = createComparison();
  const base = trial("base", 400, "f16"), fast = trial("fast", 600), second = trial("second", 500);
  fast.metrics.context_ttft_ms = 1500;
  fast.settings.tuning.batch = 2048;
  second.metrics.generation_tps = 40;
  const show = () => update([fast, second, base], ["base", "second", "fast"]);
  show();
  assert.deepEqual(columns(node), ["fast"]);
  button(node, "Compare top vs baseline").click();
  assert.deepEqual(columns(node), ["base", "fast"]);
  assert.deepEqual(selected(node), ["fast", "base"]);
  const headers = node.querySelector("thead").textContent;
  assert.match(headers, /Baseline.*KV f16\/f16.*Trial 3.*KV q8_0\/q8_0/);
  assert.ok(!headers.includes(base.repo));
  assert.ok(node.textContent.includes(base.repo));
  assert.match(node.textContent, /vs baseline \(A\)/);
  const [slow, quick] = cells(node, "context_input_tps");
  assert.equal(slow.querySelector("meter").value, 400);
  assert.equal(slow.querySelector("meter").getAttribute("max"), "600");
  assert.match(quick.textContent, /600 tok\/s.*\+50%/);
  assert.ok(quick.querySelector(".metric-best"));
  const [, latency] = cells(node, "context_ttft_ms");
  assert.match(latency.textContent, /1.50 s.*−25%/);
  assert.ok(latency.querySelector(".metric-best"));
  assert.match(latency.parentNode.textContent, /Lower is better/);
  assert.match(node.textContent, /Configuration differences.*batch.*512/i);
  assert.match(node.textContent, /Host CPU mean0% \(2 samples\).*Workload version22.*Check version11/);
  assert.ok(!node.querySelector("[style]"));
  button(node, "Use batch results").click();
  assert.deepEqual(columns(node), ["fast"]);
  base.metrics.context_input_tps = 700;
  show();
  button(node, "Compare top vs baseline").click();
  assert.deepEqual(columns(node), ["base", "fast"], "if baseline ranks first, show next eligible trial");
  base.stale = true;
  show();
  assert.ok(!button(node, "Compare top vs baseline"));
  assert.ok(!node.querySelector(".metric-best"));
});

test("history handoff is atomic, ordered and bounded; ambiguous or expired IDs never select another row", (t) => {
  const { node, update, compare } = createComparison();
  const other = ["second", "third", "fourth", "fifth"].map((id) => trial(id));
  const rows = [trial("first"), ...other];
  const panel = document.createElement("details");
  document.body.append(panel);
  panel.append(node);
  t.after(() => { document.body.focus(); panel.remove(); });
  update([...rows, structuredClone(rows[0]), trial("conflict"), trial("conflict", 600), { ...trial("mcp"), objective: "mcp" }], ["first", "first"]);
  assert.equal(node.querySelectorAll("input").length, 5);
  const ids = ["third", "second", "fourth", "first"];
  assert.equal(compare(ids), true);
  ids.reverse();
  assert.deepEqual(columns(node), ["third", "second", "fourth", "first"]);
  assert.ok(node.querySelectorAll("input").at(-1).disabled);
  assert.ok(panel.open && node.contains(document.activeElement));
  for (const invalid of [null, "fifth", [], [""], ["fifth", "first", "second", "third", "fourth"], ["fifth", "fifth"],
    ["mcp"], ["conflict"], ["first", "expired"], [" fifth"], [1], Array(1)]) {
    assert.equal(compare(invalid), false);
    assert.deepEqual(columns(node), ["third", "second", "fourth", "first"]);
  }
  assert.equal(compare(["fifth"]), true);
  update(rows.slice(0, 4), ["first"]);
  assert.equal(compare(["fifth"]), false);
  assert.deepEqual(columns(node), []);
  assert.deepEqual(selected(node), []);
});

test("manual selection and keyboard focus survive polling, not a new run or host", (t) => {
  const { node, configure, update, compare } = createComparison();
  document.body.append(node);
  t.after(() => { document.body.focus(); node.remove(); });
  const a = trial("a"), b = trial("b"), c = trial("c", 500);
  const benchmark = { run_ids: ["a", "b"], run_id: "now", results: [b, a] };
  const host = { device_id: "here", settings: {}, benchmark };
  const show = () => { update(structuredClone(benchmark.results), benchmark.run_ids); configure(host, false, false); };
  show();
  const picker = node.querySelector("details");
  picker.open = true;
  const input = picker.querySelector("input");
  input.checked = true;
  input.focus();
  input.dispatchEvent(new Event("change"));
  benchmark.run_ids.push("c");
  benchmark.results.unshift(c);
  show();
  assert.deepEqual(columns(node), ["a", "b"]);
  assert.ok(picker.open && picker.contains(document.activeElement));
  assert.equal(document.activeElement.value, "b");
  host.device_id = "away";
  show();
  assert.deepEqual(columns(node), ["c"]);
  assert.ok(!picker.open);
  compare(["b"]);
  benchmark.run_id = "later";
  show();
  assert.deepEqual(columns(node), ["c"]);
});

test("the run, not its first result, scopes manual history comparisons without configure", () => {
  const { node, update, compare } = createComparison();
  const old = [trial("a"), trial("b")];
  const screen = { ...trial("screen"), run_id: "quick" };
  screen.metrics.screening = true;
  update(old, [], "quick");
  assert.ok(compare(["b", "a"]));
  update([screen, ...old], [screen.id], "quick");
  assert.deepEqual(columns(node), ["b", "a"]);
  update(old, [], "quick");
  assert.deepEqual(columns(node), ["b", "a"]);
  update(old, [], "next");
  assert.deepEqual(columns(node), []);
  assert.deepEqual(selected(node), []);
});

test("compatible history has neutral deltas even with a later baseline; absent data, zero and ties are not wins", () => {
  const { node, update, compare } = createComparison();
  const old = { ...trial("old", 200, "f16"), stale: true, run_id: "past" }, base = trial("base");
  old.metrics.peak_vram_gb = 1;
  old.metrics.context_ttft_ms = null;
  update([base, old], ["base"]);
  assert.equal(compare(["old", "base"]), true);
  assert.match(node.textContent, /vs baseline \(B\)/);
  assert.match(cells(node, "context_input_tps")[0].textContent, /−50%/);
  assert.match(cells(node, "context_ttft_ms")[0].textContent, /Unavailable/);
  assert.doesNotMatch(node.textContent, /NaN|Infinity|Ranked by|Best trial/);
  assert.ok(!node.querySelector(".metric-best"));
  base.baseline = false;
  update([base, old], ["base"]);
  assert.match(node.textContent, /vs first selection \(A\)/);
  assert.match(cells(node, "context_input_tps")[1].textContent, /\+100%/);
  old.stale = false;
  old.run_id = base.run_id;
  update([base, old], ["base", "old"]);
  assert.ok(!cells(node, "generation_tps")[0].querySelector(".metric-best"));
  assert.ok(!cells(node, "context_ttft_ms")[1].querySelector(".metric-best"));
});

test("mismatch keeps raw values but suppresses comparisons and explains the constraint", () => {
  const { node, update, compare } = createComparison();
  const base = trial("base");
  for (const [change, why] of [[{ hardware: "gpu2" }, /hardware/], [{ version: "v456" }, /runtime/],
    [{ context: 131072 }, /different context windows/], [{ workload: 3 }, /workload/],
    [{ metrics: { ...base.metrics, screening: true } }, /preliminary screens/]]) {
    update([base, { ...trial("other", 1200), ...change }], ["base", "other"]);
    assert.equal(compare(["base", "other"]), true);
    assert.match(node.textContent, why);
    assert.ok(node.textContent.includes(fmtInt(base.context)));
    assert.ok(!node.querySelector("meter, .metric-delta, .metric-best"));
    assert.doesNotMatch(node.textContent, /Ranked by|Best trial/);
  }
});

test("automatic comparisons cap at four and keep stale or mixed runs neutral", () => {
  const { node, update } = createComparison();
  const rows = [1, 2, 3, 4, 5].map((i) => ({ ...trial(`t${i}`, 500 - i), model_index: i, repo: `model/${i}` }));
  const show = () => update(rows, rows.map((row) => row.id));
  show();
  assert.deepEqual(columns(node), ["t1", "t2", "t3", "t4"]);
  assert.equal(selected(node).length, 4);
  assert.equal(node.querySelectorAll('thead th[scope="col"]').length, 5);
  assert.ok(node.querySelector('tbody th[scope="row"]'));
  assert.ok(node.querySelector('tbody th[scope="rowgroup"]'));
  assert.ok(node.querySelector(".metric-best"));
  for (const change of [{ run_id: "past" }, { run_id: "now", stale: true }]) {
    Object.assign(rows[0], change);
    show();
    assert.ok(node.querySelector(".metric-delta"));
    assert.ok(!node.querySelector(".metric-best"));
    assert.doesNotMatch(node.textContent, /Ranked by|Best trial/);
    assert.match(node.textContent, /reference only/);
  }
});
