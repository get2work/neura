import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { addGuide, contextDetails, createLocalOptions, suggestions, same } = await load("local_options.js");
const { field } = await load("dialog.js");
const { el } = await load("dom.js");
const schema = {
  kv_bits: { type: "int", min: 4, max: 8, choices: ["4", "8"], label: "Cache bits", help: "Lower precision uses less memory." },
  prefix_cache: { type: "select", min: null, max: null, choices: ["on", "off"], label: "Prefix cache", help: "Reuse prompts." },
};

function select(input, value) {
  input.value = String(value);
  input.dispatchEvent(new Event(input.tagName === "SELECT" ? "change" : "input"));
}

function setup() {
  const settings = { mode: "managed", preset: "muse", model: "", profile: "auto", engine: "mlx", context: 8192, tuning: {} };
  const inputs = { context: document.createElement("input") };
  inputs.context.value = "8192";
  const edits = [];
  const restores = [];
  const view = createLocalOptions(inputs, () => edits.push(inputs.context.value), (stored) => restores.push(stored));
  view.setTuning(settings.tuning);
  inputs.profile.value = settings.profile;
  const snapshot = { settings, profiles: {} };
  const show = (plan, changes = {}) => view.show({ ...settings, ...changes }, snapshot, plan);
  show();
  return { view, show, snapshot, inputs, edits, restores };
}

test("Context choices are exact, Auto and Model maximum need a current, usable plan", () => {
  const { view, show, inputs, edits } = setup();
  const size = view.length.querySelector("select");
  const lookup = (id) => size.options.find((option) => option.value === id);
  assert.equal(size.value, "8192");
  for (const key of ["auto", "native"]) {
    assert.ok(lookup(key).disabled);
    select(size, key);
  }
  assert.deepEqual(edits, []);
  for (let n = 8192; n <= 1048576; n *= 2) {
    assert.ok(lookup(String(n)));
    select(size, n);
    assert.equal(inputs.context.value, String(n));
  }
  show({ context: { safe: 16384, native: 999999 } });
  assert.equal(inputs.context.value, "1048576", "preview does not reduce a large request");
  assert.ok(!lookup("auto").disabled && !lookup("native").disabled);
  select(size, "native");
  assert.equal(inputs.context.value, "999999");
  select(size, "custom");
  assert.equal(document.activeElement, inputs.context);
  select(size, "auto");
  assert.equal(inputs.context.value, "16384");
  show({ context: { safe: null, native: 16777217 } });
  assert.ok(lookup("auto").disabled && lookup("native").disabled);
});

test("Context facts keep unknowns, zero usage, safe estimate and actual verification distinct", () => {
  const context = { native: 1048576, engine: null, configured: 65536, effective: 16384, safe: 8192, verified: null, used: 0, remaining: null };
  const list = contextDetails(context);
  assert.match(list.textContent, /Runtime limitUnknown.*Effective.*Estimated safe size.*VerifiedUnknownUsed0RemainingUnknown/);
  assert.match(list.textContent, /not been reduced.*Not verified/);
  const checked = contextDetails({ ...context, verified: 512 });
  assert.match(checked.textContent, /Verified512/);
  assert.doesNotMatch(checked.textContent, /Not verified/);
});

test("A profile needs an explicit restore for the same saved model", () => {
  const { view, show, inputs, snapshot, restores } = setup();
  assert.deepEqual(inputs.profile.options.map((option) => option.value), ["auto", "balanced", "speed", "quality", "context", "throughput", "power", "custom"]);
  const saved = snapshot.profiles.speed = { ...snapshot.settings, profile: "speed", context: 32768 };
  const restore = view.profiles.querySelector("#local-restore-profile");
  select(inputs.profile, "speed");
  show(null, { profile: "speed" });
  assert.equal(restore.hidden, false);
  assert.deepEqual(restores, []);
  restore.click();
  assert.deepEqual(restores, [saved]);
  for (const change of [{ model: "a/b" }, { preset: "other" }, { revision: "a".repeat(40) }, { model_file: "file.gguf" },
    { runtime_id: "another-runtime" }, { weights_id: "another-file" }]) {
    show(null, { profile: "speed", ...change });
    assert.ok(restore.hidden);
    restore.click();
  }
  saved.model = "other/repo";
  show(null, { profile: "speed" });
  restore.click();
  assert.equal(restores.length, 1);
});

test("Schema fields are typed and stable across edits; Auto omits the option entirely", () => {
  const { view, show } = setup();
  const bits = () => view.tuning.querySelector("#local-tuning-kv_bits");
  assert.equal(bits(), null);
  show({ tuning_schema: schema });
  const input = bits();
  assert.deepEqual(input.options.map((option) => option.value), ["", "4", "8"]);
  assert.match(view.tuning.textContent, /Lower precision uses less memory/);
  select(input, 8);
  select(view.tuning.querySelector("#local-tuning-prefix_cache"), "off");
  assert.deepEqual(view.read(), { kv_bits: 8, prefix_cache: "off" });
  input.focus();
  assert.equal(show(), false);
  assert.equal(show({ tuning_schema: structuredClone(schema) }), false);
  assert.equal(bits(), input);
  assert.equal(document.activeElement, input);
  select(input, 6);
  assert.ok(show());
  select(input, "");
  assert.equal(show(), false);
  assert.deepEqual(view.read(), { prefix_cache: "off" });
  show(null, { engine: "llama" });
  assert.equal(bits(), null);
  view.tuning.querySelector("#local-reset-tuning").click();
  assert.deepEqual(view.read(), {});
  const threads = { type: "int", min: 1, max: 512, choices: [], label: "Threads" };
  show({ tuning_schema: { threads } }, { engine: "llama" });
  const number = view.tuning.querySelector("input");
  select(number, 0);
  assert.ok(show(null, { engine: "llama" }));
  assert.equal(number.getAttribute("aria-invalid"), "true");
  select(number, 512);
  assert.equal(show(null, { engine: "llama" }), false);
  assert.deepEqual(view.read(), { threads: 512 });
});

test("Suggestions disclose reductions and cannot set unrelated options or erase an unmentioned override", () => {
  const config = { context: 1048576, quant: "Q8_0", tuning: { prefix_cache: "off", kv_bits: 8 } };
  const suggested = { context: 8192, quant: "Q4_K_M", memory_override: true, tuning: { kv_bits: 4, unsupported: 3 } };
  const { values, details } = suggestions({ suggested, tuning_schema: schema }, config);
  assert.deepEqual(values, { context: 8192, quant: "Q4_K_M", tuning: { prefix_cache: "off", kv_bits: 4 } });
  assert.deepEqual(details, ["Context: 1048576 → 8192", "Quantization: Q8_0 → Q4_K_M", "Cache bits: 8 → 4"]);
  assert.ok(same(config, { ...config, tuning: { kv_bits: 8, prefix_cache: "off" } }));
  assert.ok(!same(config, { ...config, tuning: { kv_bits: 8 } }));
  assert.equal(config.context, 1048576);
});

function numeric(key, value, min, max) {
  const input = el("input", { type: "number", id: `local-${key}`, value, min, max });
  const { node } = field(key, input, "Existing hint");
  const sync = addGuide(node, input, key, { slider: true });
  return { input, node, sync, range: node.querySelector('input[type="range"]') };
}

test("Guides preserve the label, hint and error and support hover, focus, Escape and tap", () => {
  const { node, input, range } = numeric("temperature", "0.7", 0, 2);
  const tip = node.querySelector('[role="tooltip"]');
  const button = node.querySelector("button");
  assert.equal(node.querySelector("label").getAttribute("for"), input.id);
  assert.equal(button.type, "button");
  assert.equal(button.getAttribute("aria-controls"), tip.id);
  assert.match(button.getAttribute("aria-label"), /temperature/);
  assert.equal(input.getAttribute("aria-describedby"), `${input.id}-hint ${input.id}-err ${tip.id}`);
  assert.equal(range.getAttribute("aria-describedby"), input.getAttribute("aria-describedby"));
  assert.match(tip.textContent, /Recommended: .*0\.7/);
  assert.ok(tip.hidden);
  button.dispatchEvent(new Event("mouseenter"));
  assert.ok(!tip.hidden);
  button.parentNode.dispatchEvent(new Event("mouseleave"));
  assert.ok(tip.hidden);
  button.dispatchEvent(new Event("focus"));
  assert.equal(button.getAttribute("aria-expanded"), "true");
  const escape = new Event("keydown", { key: "Escape" });
  button.dispatchEvent(escape);
  assert.ok(escape.defaultPrevented && tip.hidden);
  button.dispatchEvent(new Event("focus"));
  button.click();
  assert.ok(!tip.hidden);
  button.click();
  assert.equal(button.getAttribute("aria-expanded"), "false");
  button.click();
  document.dispatchEvent(new Event("pointerdown"));
  assert.ok(tip.hidden);
});

test("Checkbox help sits outside the label and accepts caller-provided advice", () => {
  const input = el("input", { type: "checkbox", id: "local-tools" });
  const label = el("label", {}, input, "Tool calls");
  const node = el("div", {}, label);
  addGuide(node, input, "tools", { help: "Example", recommendation: "Review first." })();
  assert.equal(label.querySelector("button"), null);
  assert.equal(node.querySelector("input"), input);
  assert.match(node.textContent, /Example.*Recommended: Review first/);
});

test("Range edits bubble once through the exact input; sync never rewrites or submits a draft", () => {
  const { node, input, range, sync } = numeric("top_p", "0.92591", 0, 1);
  const edits = [];
  node.addEventListener("input", (event) => edits.push([event.target.id, event.target.value]));
  assert.equal(range.getAttribute("min"), "0.01");
  assert.equal(range.getAttribute("aria-valuetext"), "0.92591");
  assert.equal(input.value, "0.92591");
  range.value = "0.86";
  range.dispatchEvent(new Event("input", { bubbles: true }));
  range.dispatchEvent(new Event("change", { bubbles: true }));
  assert.deepEqual(edits, [[input.id, "0.86"]]);
  input.value = "0.867891";
  input.disabled = true;
  sync();
  assert.equal(range.disabled, true);
  select(range, 1);
  assert.equal(input.value, "0.867891");
  input.disabled = false;
  sync();
  assert.equal(range.disabled, false);
  select(input, "");
  assert.equal(input.value, "");
  assert.equal(edits.length, 1);
  const slots = numeric("concurrency", "1", 1, 16);
  select(slots.input, 6);
  assert.equal(slots.range.value, "6");
  select(slots.range, 8);
  assert.equal(slots.input.value, "8");
});

test("Stepped sliders reach presets and full limits while preserving custom token counts and GPU placement", () => {
  for (const [key, min, max] of [["context", 512, 16777216], ["max_tokens", 1, 1048576]]) {
    const { input, range, sync } = numeric(key, "8192", min, max);
    const first = Number(range.getAttribute("min"));
    const last = Number(range.getAttribute("max"));
    assert.ok(last - first < 100);
    select(range, first);
    assert.equal(Number(input.value), min);
    select(range, last);
    assert.equal(Number(input.value), max);
    select(input, 1048576);
    const preset = range.value;
    input.value = "999999";
    sync();
    assert.equal(range.getAttribute("aria-valuetext"), "999999");
    assert.equal(input.value, "999999");
    select(range, preset);
    assert.equal(input.value, "1048576");
  }
  const { input, range } = numeric("gpu_layers", "-1", -1, 999);
  assert.match(range.getAttribute("aria-valuetext"), /Auto/);
  select(range, 0);
  assert.equal(input.value, "0");
  assert.match(range.getAttribute("aria-valuetext"), /CPU/);
  select(range, 24);
  assert.equal(input.value, "24");
  select(range, range.getAttribute("max"));
  assert.equal(input.value, "999");
});

test("Supported runtime options are folded, guided and synced across Auto, restores and schema changes", () => {
  const { view, show, edits } = setup();
  const threads = { type: "int", label: "Threads", min: 1, max: 512, choices: [], help: "Generation threads." };
  const tuning_schema = { ...schema, threads, cpu_mask: { ...threads, max: 4294967295 }, unknown: { type: "unsupported" } };
  show({ tuning_schema, context: { safe: 16384 } });
  assert.match(view.hint.textContent, /Auto estimate/);
  for (const node of [view.profiles, view.length]) assert.match(node.querySelector('[role="tooltip"]').textContent, /Recommended:/);
  const groups = view.tuning.querySelectorAll("details");
  assert.equal(groups.length, 2);
  assert.ok(groups.every((group) => !group.open));
  assert.equal(view.tuning.querySelectorAll('input[type="range"]').length, 1);
  assert.equal(view.tuning.querySelector("#local-tuning-unknown"), null);
  const range = view.tuning.querySelector('input[type="range"]');
  const exact = view.tuning.querySelector("#local-tuning-threads");
  assert.match(exact.closest(".field").textContent, /Generation threads.*Recommended: .*core/);
  assert.equal(range.getAttribute("aria-valuetext"), "Auto");
  view.setTuning({ threads: 257 });
  assert.equal(range.getAttribute("aria-valuetext"), "257");
  assert.deepEqual(edits, []);
  select(range, range.getAttribute("min"));
  assert.deepEqual(view.read(), {});
  assert.equal(exact.value, "");
  select(range, range.getAttribute("max"));
  assert.deepEqual(view.read(), { threads: 512 });
  select(exact, 0);
  assert.ok(show());
  assert.ok(exact.closest("details").open);
  view.tuning.querySelector("#local-reset-tuning").click();
  assert.equal(range.getAttribute("aria-valuetext"), "Auto");
  show({ tuning_schema: schema });
  assert.equal(view.tuning.querySelector('input[type="range"]'), null);
  select(range, 4);
  assert.deepEqual(view.read(), {});
  show(null, { runtime_id: "another-runtime" });
  assert.equal(view.tuning.querySelector("select"), null);
});
