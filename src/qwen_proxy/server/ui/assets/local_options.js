// The server supplies the supported controls. A preview never changes the draft.
import { field } from "./dialog.js";
import { el, fill, fmtInt, setText } from "./dom.js";

const PROFILES = {
  auto: ["Auto", "Suggest settings for this model and computer."],
  balanced: ["Balanced", "Balance response time, conversation length and memory use."],
  speed: ["Faster replies", "Prioritize a quick response to one conversation."],
  quality: ["Higher quality", "Favor precision, even if the model needs more memory."],
  context: ["Long conversations", "Leave room for longer documents and chat history."],
  throughput: ["More simultaneous chats", "Favor serving several requests together over the speed of one reply."],
  power: ["Lower power use", "Favor lighter settings. Replies may take longer."],
  custom: ["Custom", "Choose your own settings in Advanced tuning."],
};
const PROFILE_KEYS = ["context", "max_tokens", "concurrency", "gpu_layers", "temperature", "top_p", "tuning",
  "timeout", "queue_timeout", "prompt_timeout", "first_token_timeout", "idle_timeout"];
const WINDOWS = [8192, 16384, 32768, 65536, 131072, 262144, 524288, 1048576];
const CONTEXT = {
  native: "Model maximum", engine: "Runtime limit", configured: "Requested", effective: "Effective",
  safe: "Estimated safe size", verified: "Verified", used: "Used", remaining: "Remaining",
};
const choice = (value, text) => el("option", { value: String(value), text });
const line = (text) => el("p", { class: "panel-sub", text });
const action = (id, text, onclick) => el("button", { id: `local-${id}`, class: "btn btn-small", type: "button", text, onclick });
const pairs = (entries) => entries.map(([label, text]) => [el("dt", { text: label }), el("dd", { class: "num", text })]);
const tokens = (value) => Number.isInteger(value) ? fmtInt(value) : "Unknown";
const allowed = (value) => Number.isInteger(value) && value >= 512 && value <= 16777216;

export function contextDetails(context) {
  if (!context) return null;
  const { configured, safe, effective, verified } = context;
  return el("div", { class: "local-context" }, el("strong", { class: "small", text: "Conversation length (tokens)" }),
    el("dl", { class: "kv" }, pairs(Object.entries(CONTEXT).map(([key, label]) => [label, tokens(context[key])]))),
    Number.isInteger(effective) && effective < configured ? line("The runtime limit is below your request. Your setting has not been reduced.") : null,
    Number.isInteger(safe) && safe < configured ? line("Your request exceeds the estimated safe size.") : null,
    verified == null ? line("Not verified. An estimate does not guarantee the model will load.") : null);
}

export function createRuntimeDetails() {
  const facts = el("dl", { class: "kv" });
  const node = el("details", {}, el("summary", { text: "Requested and effective settings" }),
    line("Only values reported by the running server are shown as effective."), facts);
  let previous;
  function update({ requested = {}, effective = {}, plan, revision }) {
    const keys = new Set([...Object.keys(requested), ...Object.keys(effective)]);
    node.hidden = !keys.size && !revision;
    const rows = [...keys].map((key) => [plan?.tuning_schema?.[key]?.label ?? key.replaceAll("_", " "),
      `${requested[key] ?? "Auto"} → ${effective[key] ?? "Not reported"}`]);
    if (revision) rows.push(["Loaded revision", revision]);
    if (!same(previous, rows)) fill(facts, pairs(rows));
    previous = rows;
  }
  return { node, update };
}

export function same(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  return Object.keys(a).length === Object.keys(b).length && Object.keys(a).every((key) => Object.hasOwn(b, key) && same(a[key], b[key]));
}

export function suggestions(plan, config) {
  const suggested = plan?.suggested ?? {};
  const values = {};
  const details = [];
  function difference(label, old, value) {
    if (old !== value) details.push(`${label}: ${old ?? "Auto"} → ${value ?? "Auto"}`);
  }
  for (const [key, label] of Object.entries({ context: "Context", quant: "Quantization", concurrency: "Concurrent requests" })) {
    if (!Object.hasOwn(suggested, key) || suggested[key] === config[key]) continue;
    values[key] = suggested[key];
    difference(label, config[key] || "Preset", values[key] || "Preset");
  }
  const tuning = { ...config.tuning };
  for (const [key, value] of Object.entries(suggested.tuning ?? {})) {
    if (!Object.hasOwn(plan.tuning_schema ?? {}, key)) continue;
    difference(plan.tuning_schema[key].label, tuning[key], value);
    tuning[key] = value;
  }
  if (!same(config.tuning ?? {}, tuning)) values.tuning = tuning;
  return { values, details };
}

function savedProfile(config, snapshot) {
  const stored = snapshot.profiles?.[config.profile];
  if (!stored || config.mode === "off" || (stored.profile && stored.profile !== config.profile)) return null;
  const keys = ["mode", "preset", "model", "engine", "accelerator", "quant", "revision", "model_file", "vision", "projector"];
  if (config.preset === "custom") keys.push("alias");
  if (config.mode === "external") keys.push("url");
  if (keys.some((key) => snapshot.settings[key] !== config[key] || (Object.hasOwn(stored, key) && stored[key] !== config[key]))) return null;
  const restored = { ...config };
  for (const key of PROFILE_KEYS) if (Object.hasOwn(stored, key)) restored[key] = stored[key];
  return restored;
}

export function createLocalOptions(inputs, edit, restore) {
  const profile = inputs.profile = el("select", { id: "local-profile", class: "select", onchange: edit },
    Object.entries(PROFILES).map(([id, [label]]) => choice(id, label)));
  const description = line();
  const savedSummary = line();
  let stored = null;
  const reuse = action("restore-profile", "Restore saved profile", () => {
    if (stored && !reuse.hidden) restore(stored);
  });
  const profiles = el("div", { class: "local-stack" }, field("Performance profile", profile).node, description, savedSummary, reuse);

  const automatic = choice("auto", "Auto");
  const maximum = choice("native", "Model maximum");
  let limits;
  const size = el("select", { id: "local-size", class: "select", onchange() {
    const value = size.value === "native" ? limits?.native : size.value === "auto" ? limits?.safe : Number(size.value);
    if (allowed(value)) {
      inputs.context.value = String(value);
      edit();
    } else size.value = "custom";
    inputs.context.focus();
  } }, WINDOWS.map((value) => choice(value, value === 1048576 ? "1M (1,048,576)" : `${value / 1024}K`)), maximum, automatic, choice("custom", "Custom"));
  const hint = line();
  const length = field("Conversation length", size).node;

  const controls = el("div", { class: "local-options" });
  const reset = action("reset-tuning", "Reset runtime options to Auto", () => { setTuning({}); edit(); });
  const info = line();
  const tuning = el("div", { class: "local-stack" }, el("strong", { class: "small", text: "Runtime options" }), info, controls, reset);
  const rows = new Map();
  let target, schema, values, sourceEngine;

  function setTuning(settings) {
    values = { ...settings };
    for (const [key, { input }] of rows) input.value = String(values[key] ?? "");
  }

  function draw(schema) {
    rows.clear();
    fill(controls, Object.entries(schema).map(([key, spec]) => {
      const { choices, label, help, type, min, max } = spec;
      const id = `local-tuning-${key}`;
      const select = choices?.length > 0;
      const input = select ? el("select", { class: "select", id }, choice("", "Auto"),
        choices.map((value) => choice(value, value === "auto" ? "Explicit auto" : value)))
        : el("input", { id, type: "number", step: 1, class: "input num", min, max, placeholder: "Auto" });
      const item = field(label, input, help);
      rows.set(key, { input, item, spec });
      input.value = String(values[key] ?? "");
      input.addEventListener(select ? "change" : "input", () => {
        if (!input.value && !input.validity?.badInput) delete values[key];
        else if (type === "int") values[key] = input.value ? Number(input.value) : NaN;
        else values[key] = input.value;
        edit();
      });
      return item.node;
    }));
  }

  function show(config, snapshot, plan) {
    const managed = config.mode === "managed";
    tuning.hidden = !managed;
    stored = savedProfile(config, snapshot);
    savedSummary.hidden = reuse.hidden = !stored || same(stored, config);
    if (!reuse.hidden) {
      const overrides = Object.entries(stored.tuning).map(([key, value]) => `${key.replaceAll("_", " ")}: ${value}`);
      setText(savedSummary, `Saved for this model: ${tokens(stored.context)} tokens · ${stored.concurrency} concurrent · ${overrides.join(" · ") || "Auto runtime options"}. Restoring replaces draft limits and tuning.`);
    }
    const hintProfile = PROFILES[profile.value]?.[1] ?? "Choose a performance profile.";
    setText(description, managed ? hintProfile + (profile.value === "custom" ? "" : " Preview the plan to see suggestions.")
      : "Save limits and reply settings under this profile. The external server controls its own performance.");
    if (document.activeElement !== size || size.value !== "custom") {
      size.value = WINDOWS.includes(config.context) ? String(config.context) : "custom";
    }
    limits = plan?.context;
    maximum.disabled = !allowed(limits?.native);
    automatic.disabled = !allowed(limits?.safe);
    setText(maximum, maximum.disabled ? "Model maximum" : `Model maximum (${tokens(limits.native)})`);
    setText(automatic, automatic.disabled ? "Auto" : `Auto (${tokens(limits.safe)} estimated)`);
    setText(hint, "Context includes the prompt, conversation history and reply." + (managed && !limits ? " Preview the plan to check Auto and the model maximum." : ""));
    if (!managed) return false;

    const identity = [config.engine, config.accelerator, config.preset, config.model, config.revision, config.model_file, config.quant,
      config.projector, config.gpu_layers, config.vision];
    if (plan) sourceEngine = plan.candidates?.[0]?.engine ?? config.engine;
    if (plan || !same(target, identity)) {
      target = identity;
      const next = plan?.tuning_schema ?? {};
      if (!same(schema, next)) {
        schema = next;
        draw(schema);
      }
    }
    const missing = Object.keys(values).filter((key) => !rows.has(key));
    reset.hidden = !Object.keys(values).length;
    const incompatible = missing.length > 0 && Boolean(plan || sourceEngine && config.engine !== "auto" && sourceEngine !== config.engine);
    setText(info, [rows.size ? "Leave a value blank for Auto." : plan ? "No runtime options available." : "Preview the plan to see supported options.",
      missing.length && `Overrides not shown: ${missing.join(", ")}.`,
      incompatible && "Reset the options to Auto or return to the previous runtime before continuing."].filter(Boolean).join(" "));
    info.className = incompatible ? "inline-error" : "panel-sub";
    let invalid = incompatible;
    for (const [key, { item, spec }] of rows) {
      const value = values[key];
      let error;
      if (value != null) {
        if (spec.choices?.length && !spec.choices.some((choice) => String(choice) === String(value))) error = "Choose a listed value or Auto.";
        else if (spec.type === "int" && (!Number.isInteger(value) || value < spec.min || value > spec.max)) error = `Enter a whole number from ${spec.min} to ${spec.max}.`;
      }
      item.set(error);
      if (error) invalid = true;
    }
    return invalid;
  }
  return { profiles, length, hint, tuning, show, setTuning, read: () => ({ ...values }) };
}
