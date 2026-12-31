import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createComparison } = await load("model_comparison.js");
const { fmtInt } = await load("dom.js");
const idle = () => new Promise((resolve) => setImmediate(resolve));
const ids = (node) => node.querySelectorAll("input").map((input) => input.value);
const columns = (node) => node.querySelectorAll("thead th[data-id]").map((cell) => cell.dataset.id);
const readings = (node, key) => node.querySelectorAll(`tr[data-metric="${key}"] td strong`).map((item) => item.textContent);
const find = (node, label) => node.querySelectorAll("button").find((button) => button.textContent === label);

function check(input, checked = true) {
  input.checked = checked;
  input.dispatchEvent(new Event("change", { bubbles: true }));
}

function model(letter, source = "managed", repo = `owner/${letter}`) {
  const id = letter.repeat(32);
  return { id, source, repo, revision: "new", engine: "llama", quant: "Q4_K_M", complete: true, usable: true,
    settings: { engine: "llama", model: repo, model_file: `${letter}.gguf`, weights_id: source === "managed" ? "" : id } };
}

function snapshot() {
  return { settings: { mode: "managed", engine: "auto", preset: "active", context: 8192, max_tokens: 1024, tuning: {} },
    presets: [{ id: "active", models: { llama: "owner/a" }, quant: "Q4_K_M" }], config_stamp: "a".repeat(64),
    state: "ready", engine: "llama", verified: true, revision: "new", active: 0, queued: 0,
    benchmark: { state: "idle", results: [] }, device_id: "desktop", hardware: {},
    inventory: [model("a"), model("b"), model("c", "huggingface"), model("d", "folder"), model("e")] };
}

test("only complete, usable weights for the verified engine, excluding the active selection and ambiguous IDs", () => {
  const { queue, configure, selected } = createComparison();
  const data = snapshot();
  const extra = model("f", "managed", "OWNER/A");
  for (const fields of [{ complete: false }, { usable: false }, { stale: true }, { engine: "mlx" }, { id: "invalid" },
    { id: "F".repeat(32) }, { source: "network" }, { repo: "owner/a" }]) {
    data.inventory = [{ ...extra, ...fields }];
    configure(data, false, false);
    assert.deepEqual(ids(queue), []);
    assert.match(queue.textContent, /No other complete/);
  }
  data.settings.revision = "new";
  const alternate = { ...extra, revision: "older" };
  data.inventory = [alternate, model("e"), model("e")];
  configure(data, false, false);
  assert.deepEqual(ids(queue), [extra.id]);
  data.settings.revision = "";
  data.revision = null;
  configure(data, false, false);
  assert.deepEqual(ids(queue), [], "no active revision means any revision may be active");
  alternate.quant = "Q8_0";
  configure(data, false, false);
  assert.deepEqual(ids(queue), [extra.id]);
  data.settings.weights_id = extra.id;
  configure(data, false, false);
  assert.deepEqual(ids(queue), []);
  for (const changed of [{ verified: false }, { state: "starting" }, { engine: "auto" }, { settings: { mode: "external" } }]) {
    configure({ ...snapshot(), ...changed }, false, false);
    assert.ok(queue.hidden);
    assert.deepEqual(selected(), []);
  }
});

test("a resolved worker revision does not pin the saved model for comparison", () => {
  const { queue, configure, selected } = createComparison();
  const data = snapshot();
  const alternate = { ...model("f", "managed", "OWNER/A"), revision: "older" };
  data.inventory = [alternate];
  data.settings.revision = data.revision;
  configure(data, false, false);
  check(queue.querySelector("input"));
  assert.deepEqual(selected(), [alternate.id]);
  data.settings.revision = "";
  configure(data, false, false);
  assert.deepEqual(ids(queue), []);
  assert.deepEqual(selected(), []);
  delete data.settings.revision;
  configure(data, true, false);
  assert.deepEqual(ids(queue), []);
  data.settings.model_file = "another.gguf";
  configure(data, true, false);
  assert.deepEqual(ids(queue), [alternate.id]);
});

test("queue cards shorten revisions without hiding differences or changing identifiers", () => {
  const { queue, configure, selected } = createComparison();
  const data = snapshot();
  const revisions = ["a".repeat(39) + "1", "a".repeat(39) + "2", "a".repeat(8) + "3" + "a".repeat(30) + "1", "b".repeat(40), "new"];
  data.inventory = revisions.map((revision, index) => ({ ...model("b"), id: String(index).repeat(32), revision }));
  configure(data, false, false);
  const details = queue.querySelectorAll("small");
  assert.equal(new Set(details.map((detail) => detail.textContent)).size, revisions.length);
  for (const [i, revision] of revisions.entries()) {
    if (revision.length > 12) {
      assert.ok(details[i].textContent.includes(revision.slice(0, 8)));
      assert.ok(!details[i].textContent.includes(revision));
      assert.ok(details[i].title.includes(revision));
    } else assert.ok(details[i].textContent.includes(revision));
  }
  check(queue.querySelectorAll("input")[1]);
  assert.deepEqual(selected(), [data.inventory[1].id]);
});

test("remote queues allow only managed caches and never a pinned host", () => {
  const { queue, configure, selected } = createComparison();
  const data = snapshot();
  configure(data, true, false);
  assert.deepEqual(ids(queue), [model("b").id, model("e").id]);
  check(queue.querySelector("input"));
  assert.deepEqual(selected(), [model("b").id]);
  for (const key of ["runtime_id", "weights_id"]) {
    configure({ ...data, settings: { ...data.settings, [key]: model("a").id } }, true, false);
    assert.ok(queue.hidden);
    assert.deepEqual(ids(queue), []);
    assert.deepEqual(selected(), []);
  }
});

test("queue preserves order and focus across polls and disabled periods, caps at three, drops stale IDs and resets with settings or host", (t) => {
  const { queue, configure, selected } = createComparison();
  document.body.append(queue);
  t.after(() => { document.body.focus(); queue.remove(); });
  const data = snapshot();
  const show = (disabled = false) => configure(structuredClone(data), false, disabled);
  show();
  assert.match(queue.textContent, /active model runs first.*restores the active model.*No downloads.*not saved automatically/);
  const [b, c, d, e] = queue.querySelectorAll("input");
  check(d);
  check(b);
  check(c);
  assert.ok(e.disabled);
  check(e);
  assert.deepEqual(selected(), [d.value, b.value, c.value]);
  assert.equal(e.checked, false);
  check(b, false);
  assert.equal(e.disabled, false);
  d.focus();
  data.telemetry = { cpu_percent: 42 };
  show();
  assert.equal(queue.querySelectorAll("input")[2], document.activeElement);
  show(true);
  assert.ok(d.disabled);
  check(d, false);
  assert.deepEqual(selected(), [d.value, c.value]);
  data.inventory.splice(2, 1);
  show();
  check(c);
  assert.deepEqual(selected(), [d.value]);
  for (const change of [() => { data.settings.tuning.batch_size = 128; }, () => { data.device_id = "another"; },
    () => { data.config_stamp = "b".repeat(64); }]) {
    check(queue.querySelector("input"));
    assert.ok(selected().length);
    change();
    show();
    assert.deepEqual(selected(), []);
  }
});

function trial(id, repo, passed, speed, run = "batch") {
  return { id, repo, objective: "optimize", run_id: run, context: 8192, target_context: 8192, revision: "rev1", quant: "Q4_K_M",
    engine: "llama", version: "b123", validated: true, stale: false, settings: { tuning: { flash_attention: "on" } },
    metrics: { quality_version: 1, quality_total: 4, quality_passed: passed,
      quality_checks: { "Instruction following": passed >= 1, "JSON structure": passed >= 2, Arithmetic: passed >= 3, "Lookup and logic": passed >= 4 },
      retained: true, verified_context: 7991, ttft_ms: 475, generation_tps: speed, peak_ram_gb: 7.5, peak_vram_gb: 0 } };
}

test("best per model in this batch only, checks outrank speed, stale extra models are compare-only", () => {
  const { node, update } = createComparison();
  const extra = { ...trial("two", "B", 4, 18), stale: true };
  const other = { ...trial("three", "A", 4, 20), revision: "rev2", baseline: true };
  const rows = [trial("old", "A", 4, 99, "past"), trial("tie", "A", 3, 24), trial("slow", "A", 3, 17), other, trial("fast", "A", 2, 25),
    extra, trial("first", "A", 3, 24), { ...trial("invalid", "A", 4, 200), validated: false },
    { ...trial("parallel", "A", 4, 150), settings: { concurrency: 4 } }];
  update(rows, ["slow", "fast", "first", "tie", "invalid", "parallel", "two", "three"]);
  assert.equal(node.hidden, false);
  assert.deepEqual(columns(node), ["three", "two", "first"]);
  const text = node.querySelector("table").textContent;
  assert.match(text, /Baseline.*Stale · compare only.*4\/44\/43\/4/);
  assert.match(text, /Median speed.*First token/);
  assert.deepEqual(readings(node, "generation_tps"), ["20 tok/s", "18 tok/s", "24 tok/s"]);
  assert.deepEqual(readings(node, "ttft_ms"), ["475 ms", "475 ms", "475 ms"]);
  assert.ok(text.includes(`Target window${fmtInt(8192)} tokens`));
  assert.ok(text.includes(`Retained prompt${fmtInt(7991)} tokens`));
  assert.match(text, /Peak RAM.*7.5 GiB.*Peak VRAM.*Lookup and logicPassPassFail.*llama · b123.*rev2.*flash attention: on/);
  assert.deepEqual(readings(node, "peak_vram_gb"), ["0 GiB", "0 GiB", "0 GiB"]);
  assert.match(node.textContent, /Ranked by checks passed.*do not measure overall quality.*3 short runs/);
  assert.doesNotMatch(text, /99 tok|200 tok|25 tok|17 tok/);
});

test("Long input breaks ties after checks, before median speed, only with complete eligible timings", () => {
  const { node, update } = createComparison();
  function timed(id, repo, rate, speed, passed = 4) {
    const row = trial(id, repo, passed, speed);
    row.context = row.target_context = 32768;
    Object.assign(row.metrics, { verified_context: 32640, context_input_tps: rate, context_priority: true });
    return row;
  }
  const fast = timed("fast", "A", 408, 40);
  const long = timed("long", "A", 816, 20);
  Object.assign(long.metrics, { context_ttft_ms: 40000, observed_gpu_layers: 0 });
  fast.metrics.context_prompt_tps = 9999;
  const other = timed("other", "B", 544, 35);
  const extra = timed("extra", "A", 816, 15);
  const rows = [fast, long, extra, other, timed("error", "A", 1200, 50, 3),
    { ...timed("skipped", "A", null, 60), validated: false }, { ...timed("short", "A", 2000, 50), context: 65536 }];
  const show = () => update([...rows].reverse(), rows.map((row) => row.id));
  show();
  assert.deepEqual(columns(node), ["long", "other"]);
  assert.match(node.textContent, /Ranked by checks passed, then long.*median/);
  const table = node.querySelector("table").textContent;
  assert.match(table, /Long input/);
  assert.deepEqual(readings(node, "context_input_tps"), ["816 tok/s", "544 tok/s"]);
  assert.ok(table.includes("First token (long)40.0 sUnavailable"));
  assert.match(table, /Actual GPU layers0Unavailable/);
  assert.doesNotMatch(table, /Long prompt \(engine\)/);
  for (const invalid of [null, 0, -1, "816", true]) {
    extra.metrics.context_input_tps = invalid;
    show();
    assert.ok(columns(node).includes("fast"), "one missing timing restores median ranking for all trials of A");
  }
  extra.metrics.context_input_tps = 816;
  extra.metrics.context_priority = false;
  show();
  assert.ok(columns(node).includes("fast"));
  assert.ok(node.querySelector("table").textContent.includes(`Long prompt (engine)Unavailable${fmtInt(9999)} tok/s`));
  extra.metrics.context_priority = true;
  other.metrics.context_priority = false;
  show();
  assert.deepEqual(columns(node), ["other", "long"], "per-model selection precedes cross-model fallback");
  assert.match(node.textContent, /Ranked by checks passed, then median/);
  other.metrics.context_priority = true;
  other.context = 65536;
  other.metrics.context_input_tps = 2000;
  show();
  assert.deepEqual(columns(node), ["long", "other"]);
  assert.match(node.textContent, /Not directly comparable:/);
  assert.doesNotMatch(node.textContent, /Ranked by/);
  other.metrics.verified_context = "32640";
  update([other], [other.id]);
  assert.match(node.querySelector("thead").textContent, /Not tested/);
});

test("only validated extras in a fresh, comparable execution get neutral labels in both views", () => {
  const { node, update } = createComparison();
  const active = { ...trial("a", "A", 3, 24), model_index: 1 };
  const extra = { ...trial("b", "B", 4, 18), stale: true, model_index: 2, revision: "f".repeat(40) };
  const third = { ...trial("c", "C", 2, 20), stale: true, model_index: 3 };
  const rows = [active, extra, third];
  const show = () => update(rows, ["a", "b", "c"]);
  show();
  assert.deepEqual(columns(node), ["b", "a", "c"]);
  assert.equal(node.querySelectorAll("thead .badge-outline").length, 2);
  assert.match(node.querySelector("thead").textContent, /Compare only.*Compare only/);
  assert.match(node.querySelector("details").textContent, /Compare only.*Compare only/);
  assert.doesNotMatch(node.textContent, /Stale/);
  assert.ok(node.querySelectorAll("tbody td").some((cell) => cell.textContent === extra.revision));
  for (const [row, key, value] of [[active, "stale", true], [extra, "validated", false], [extra, "run_id", "past"],
    [extra, "context", 16384]]) {
    const before = row[key];
    row[key] = value;
    show();
    assert.match(node.querySelector('th[data-id="b"]').textContent, /Stale · compare only/, key);
    row[key] = before;
  }
  update(rows, ["a", "c"]);
  check(node.querySelectorAll("input")[1]);
  assert.match(node.querySelector('th[data-id="b"]').textContent, /Earlier trial.*Stale · compare only/);
});

test("different concurrency and test versions never rank a faster model first", () => {
  const { node, update } = createComparison();
  const active = { ...trial("a", "A", 3, 24), workload: 2, model_index: 1 };
  const extra = { ...trial("b", "B", 4, 30), workload: 2, stale: true, model_index: 2 };
  active.settings.concurrency = extra.settings.concurrency = 1;
  active.metrics.parallel = extra.metrics.parallel = 1;
  for (const [obj, key, value] of [[extra.settings, "concurrency", 2], [extra.metrics, "parallel", 2],
    [extra, "workload", 3], [extra.metrics, "quality_version", 2]]) {
    const before = obj[key];
    obj[key] = value;
    update([active, extra], ["a", "b"]);
    assert.deepEqual(columns(node), ["a", "b"], key);
    assert.match(node.textContent, /Not directly comparable:/, key);
    assert.doesNotMatch(node.textContent, /Ranked by|Best trial/, key);
    assert.match(node.querySelector('th[data-id="b"]').textContent, /Stale · compare only/, key);
    obj[key] = before;
  }
});

test("different fits, missing values and zero passes remain visible without naming a winner", () => {
  const { node, update } = createComparison();
  const fit = { ...trial("fit", "B", 4, 30), context: 4096, find_fit: true };
  Object.assign(fit.metrics, { verified_context: 3960, peak_vram_gb: null });
  const rows = [trial("full", "A", 2, 15), fit];
  update(rows, ["full", "fit"]);
  assert.deepEqual(columns(node), ["full", "fit"]);
  assert.match(node.textContent, /Not directly comparable: .*different context windows/);
  assert.doesNotMatch(node.textContent, /winner|Ranked by/);
  const text = node.querySelector("table").textContent;
  assert.ok(text.includes(`Tested window${fmtInt(8192)} tokens${fmtInt(4096)} tokens`));
  assert.match(text, /Peak VRAM0 GiBUnavailable/);
  update([rows[0], { ...trial("failed", "<img>", 0, 50), validated: false, reason: "No checks passed" }], ["full", "failed"]);
  assert.match(node.querySelector("table").textContent, /<img>.*Unverified.*0\/4.*No checks passed/);
  assert.equal(node.querySelector("img"), null);
  assert.match(node.textContent, /Not directly comparable: .*did not validate/);
});

test("a skipped window is not a failed prompt retrieval", () => {
  const { node, update } = createComparison();
  const skipped = { ...trial("skip", "A", 0, null), validated: false,
    reason: "Not tested: the memory estimate is missing or exceeds the available budget.",
    metrics: { retained: false, verified_context: null, generation_tps: null } };
  const failed = { ...skipped, id: "fail", repo: "B", reason: "The model did not verify retrieval at the calibrated prompt length.",
    metrics: { ...skipped.metrics, context_prompt_tokens: 8000 } };
  for (const count of [undefined, null, 0]) {
    skipped.metrics.context_prompt_tokens = count;
    update([skipped, failed], ["skip", "fail"]);
    const text = node.querySelector("table").textContent;
    assert.ok(text.includes(`Tested windowNot tested${fmtInt(8192)} tokens`), text);
    assert.ok(text.includes(`Retained promptNot testedNot retained · ${fmtInt(8000)} tokens tested`), text);
    assert.ok(text.includes(skipped.reason) && text.includes(failed.reason));
    assert.match(node.querySelector("details").textContent, /Not tested/);
  }
});

test("measured optimizer history only, custom selection survives polls but not removal or a new batch", () => {
  const { node, update } = createComparison();
  const old = { ...trial("old", "A", 2, 20, "past"), stale: true };
  const rows = [trial("current", "B", 4, 10), old];
  const irrelevant = [{ ...old, objective: "generation" }, { ...old, metrics: {} }];
  update(irrelevant);
  assert.ok(node.hidden);
  update([...rows, ...irrelevant], ["current"]);
  assert.deepEqual(ids(node), ["current", "old"]);
  assert.deepEqual(columns(node), ["current"]);
  const picker = node.querySelector("details");
  picker.open = true;
  check(node.querySelectorAll("input")[1]);
  update(structuredClone(rows), ["current"]);
  assert.ok(picker.open);
  assert.deepEqual(columns(node), ["current", "old"]);
  assert.match(node.querySelector("table").textContent, /Earlier trial.*Stale/);
  find(node, "Use batch results").click();
  assert.deepEqual(columns(node), ["current"]);
  check(node.querySelectorAll("input")[1]);
  update([rows[0]], ["current"]);
  assert.deepEqual(columns(node), ["current"]);
  update(rows, ["old"]);
  assert.deepEqual(columns(node), ["old"]);
  update(rows, []);
  assert.deepEqual(columns(node), []);
  assert.match(node.textContent, /Choose measured trials/);
  check(node.querySelector("input"));
  assert.deepEqual(columns(node), ["current"]);
  update(null);
  assert.ok(node.hidden);
});

test("the lab confirms the chosen queue, rechecks inventory, and sends only extra IDs", async (t) => {
  const { createLocalLab } = await load("local_lab.js");
  const posts = [];
  const { node, update } = createLocalLab({ dirty: () => false, refresh: () => {}, remote: false,
    post: async (path, body, options) => { if (options.shouldSend()) posts.push([path, body]); } });
  document.body.append(node);
  t.after(() => { document.querySelector("dialog")?.close(); node.remove(); });
  const data = snapshot();
  const answer = async (label) => { find(document.querySelector("dialog"), label).click(); await idle(); };
  update(data);
  check(node.querySelector(".model-queue input"));
  find(node, "Optimize for context").click();
  assert.match(document.querySelector("dialog").textContent, /owner\/b/);
  await answer("Run benchmark");
  data.inventory.splice(1, 1);
  update(data);
  await answer("Run extended trial");
  assert.deepEqual(posts, []);
  check(node.querySelector(".model-queue input"));
  find(node, "Optimize for context").click();
  await answer("Run benchmark");
  await answer("Run extended trial");
  assert.deepEqual(posts, [["/local/benchmark", { objective: "optimize", confirm: true, extended: true,
    target_context: data.settings.context, config_stamp: data.config_stamp, model_ids: [model("c").id] }]]);
  data.benchmark = { state: "complete", objective: "optimize", run_ids: ["test"], results: [trial("test", "A", 4, 10)] };
  update(data);
  assert.deepEqual(columns(node), ["test"]);
});

test("lab history sends exactly the checked optimizer trials to the comparison without changing the queue", async (t) => {
  const { createLocalLab } = await load("local_lab.js");
  const { node, update } = createLocalLab({ dirty: () => false, refresh: () => {}, remote: false,
    post: () => assert.fail("Comparing saved trials must not send a request") });
  document.body.append(node);
  t.after(() => { document.body.focus(); node.remove(); });
  const data = snapshot();
  data.benchmark = { state: "complete", objective: "optimize", run_id: "batch", run_ids: ["base", "fast"],
    results: [trial("fast", "A", 4, 30), { ...trial("base", "A", 4, 20), baseline: true }] };
  update(data);
  const history = node.querySelector(".lab-history");
  const comparison = node.querySelector(".model-comparison");
  const inputs = history.querySelectorAll("input");
  check(inputs.find((input) => input.value === "fast"));
  check(inputs.find((input) => input.value === "base"));
  find(history, "Compare selected").click();
  assert.deepEqual(columns(comparison), ["fast", "base"]);
  assert.match(comparison.textContent, /vs baseline \(B\)/);
  assert.ok(comparison.contains(document.activeElement));
  assert.ok(node.querySelectorAll(".model-queue input").every((input) => !input.checked));
});
