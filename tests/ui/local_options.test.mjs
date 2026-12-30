import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { contextDetails, createLocalOptions, suggestions, same } = await load("local_options.js");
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
  const restore = view.profiles.querySelector("button");
  select(inputs.profile, "speed");
  show(null, { profile: "speed" });
  assert.equal(restore.hidden, false);
  assert.deepEqual(restores, []);
  restore.click();
  assert.deepEqual(restores, [saved]);
  for (const change of [{ model: "a/b" }, { preset: "other" }, { revision: "a".repeat(40) }, { model_file: "file.gguf" }]) {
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
  view.tuning.querySelector("button").click();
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
