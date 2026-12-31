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

const GUIDES = {
  profile: ["Saves a set of limits and reply settings for this model.", "Start with Auto. Preview managed suggestions before applying them."],
  size: ["Picks a token limit for history, prompt and reply together.", "Try 8K for chat. Use Custom to enter an exact limit."],
  context: ["Longer conversations need more memory per request.", "Start at 8,192. Check the model limit and memory estimate before increasing it."],
  max_tokens: ["Caps one reply, including any thinking tokens.", "Try 1,024. Leave enough context for your prompt and chat history."],
  temperature: ["Higher values make replies more varied.", "Start at 0.7. Try 0.2 for more consistent answers."],
  top_p: ["Lower values rule out more unlikely words.", "Keep 0.95 while adjusting temperature. Change one at a time."],
  concurrency: ["How many requests can run at once. Each uses memory.", "Use 1 for solo chat. Try 2 if requests often wait."],
  gpu_layers: ["How much of the model llama.cpp puts on the GPU.", "Start at -1 (Auto). Use 0 for CPU only, or a positive count to limit GPU use."],
};

const RUNTIME_ADVICE = {
  threads: "Try one thread per physical core. Lower it if the desktop slows down.",
  threads_batch: "Start with the generation thread count. Increase it for slow prompts.",
  cpu_mask: "Use Auto unless you need to reserve particular cores.",
  cpu_moe: "Move a few layers at a time if GPU memory runs low. Leave GPU reserve on Auto.",
  batch: "Try 512 for long prompts. Keep it at least as large as the physical batch.",
  ubatch: "Try 128 if memory is tight. Do not exceed the logical batch.",
  kv_k: "Keep Auto for quality. Try q8_0 before q4_0 to save memory.",
  kv_v: "Keep Auto unless you can use flash attention with a smaller cache.",
  kv_bits: "Try 8 before 4 to preserve quality. Turn prefix caching off first.",
  kv_dtype: "Keep Auto unless the GPU supports FP8 and memory is tight.",
  kv_offload: "Keep Auto unless GPU memory is limiting conversation length.",
  flash_attention: "Leave on Auto or enable for a quantized value cache.",
  prefix_cache: "Enable for repeated instructions if memory allows. Leave off with MLX cache bits.",
  prompt_cache: "Enable when chats reuse the same instructions.",
  continuous_batching: "Enable if several requests often overlap.",
  mmap: "Keep Auto for local files. Compare load times before changing it.",
  mlock: "Leave on Auto unless the model fits comfortably in RAM.",
  cuda_graphs: "Keep Auto unless the server reports a graph error.",
  numa: "Keep Auto on single-socket computers.",
  gpu_reserve_mb: "Use with GPU layers at -1 and CPU expert layers on Auto. Leave room for other apps.",
  gpu_memory_percent: "Leave space for the desktop and other apps. Try 80% on a shared GPU.",
  reasoning_budget: "Keep below the reply limit to leave room for the answer.",
  speculative: "Try for repetitive tasks like editing code. Compare reply speed with Auto.",
};

let hideGuide;

function attachTip(label, input, name, help, recommendation) {
  const tip = el("span", { class: "local-tip", role: "tooltip", id: `${input.id}-tip`, hidden: true }, help,
    el("span", {}, el("strong", { text: "Recommended: " }), recommendation));
  const button = el("button", { type: "button", class: "local-help", text: "?", "aria-label": `Help for ${name}`,
    "aria-controls": tip.id, "aria-expanded": "false", "aria-describedby": tip.id });
  const group = el("span", { class: "local-guide" });
  label.replaceWith(group);
  group.append(label, button, tip);
  const described = [input.getAttribute("aria-describedby"), tip.id].filter(Boolean).join(" ");
  input.setAttribute("aria-describedby", described);

  let pinned = false;
  function close() {
    if (tip.hidden) return;
    pinned = false;
    tip.hidden = true;
    hideGuide = null;
    button.setAttribute("aria-expanded", "false");
    document.removeEventListener("keydown", escape, true);
    document.removeEventListener("pointerdown", outside, true);
  }
  function escape(event) {
    if (event.key !== "Escape" || tip.hidden) return;
    event.preventDefault();
    event.stopPropagation();
    close();
  }
  function outside(event) {
    if (!group.contains(event.target)) close();
  }
  function show() {
    if (!tip.hidden) return;
    hideGuide?.();
    hideGuide = close;
    tip.hidden = false;
    button.setAttribute("aria-expanded", "true");
    const { top, bottom } = group.getBoundingClientRect();
    const below = globalThis.innerHeight - bottom;
    tip.classList.toggle("above", below < tip.getBoundingClientRect().height && top > below);
    document.addEventListener("keydown", escape, true);
    document.addEventListener("pointerdown", outside, true);
  }
  button.addEventListener("focus", show);
  button.addEventListener("mouseenter", show);
  group.addEventListener("mouseleave", () => { if (!pinned && document.activeElement !== button) close(); });
  button.addEventListener("blur", close);
  button.addEventListener("keydown", escape);
  button.addEventListener("click", () => {
    if (pinned) close();
    else { show(); pinned = true; }
  });
}

// Wide ranges need usable stops near the low end. The exact input never snaps to them.
function sliderStops(key, min, max) {
  if (max - min <= 128) return null;
  const stops = [min];
  if (["gpu_layers", "cpu_moe", "threads", "threads_batch"].includes(key)) {
    for (let n = min + 1; n < max; n += n < 32 ? 1 : n < 128 ? 4 : 64) stops.push(n);
  } else {
    for (let n = 1; n < max; n *= 2) if (n > min) stops.push(n);
  }
  stops.push(max);
  return stops;
}

function attachSlider(input, key, name) {
  const optional = input.getAttribute("placeholder") === "Auto";
  const step = key === "temperature" || key === "top_p" ? 0.01 : 1;
  const min = Math.max(Number(input.getAttribute("min")), key === "top_p" ? step : -Infinity);
  const max = Number(input.getAttribute("max"));
  const stops = sliderStops(key, min, max);
  const start = stops ? Math.min(0, min) : min;
  const range = el("input", { class: "local-slider", id: `${input.id}-slider`, type: "range", step,
    min: optional ? start - 1 : start, max: stops ? start + stops.length - 1 : max,
    "aria-label": `${name} slider`, "aria-describedby": input.getAttribute("aria-describedby") });
  const pair = el("div", { class: "local-slider-pair" });
  input.replaceWith(pair);
  pair.append(input, range);

  function sync() {
    const value = Number(input.value);
    const empty = input.value === "";
    let position = Math.min(max, Math.max(min, value));
    if (stops) {
      const nearest = stops.reduce((best, n) => Math.abs(value - n) < Math.abs(value - best) ? n : best);
      position = start + stops.indexOf(nearest);
    }
    range.value = String(empty && optional ? start - 1 : position);
    range.disabled = input.disabled || Boolean(input.readOnly);
    range.hidden = input.hidden;
    const text = empty ? optional && !input.validity?.badInput ? "Auto" : "Enter a number"
      : key === "gpu_layers" && value === -1 ? "-1 (Auto)" : key === "gpu_layers" && value === 0 ? "0 (CPU only)" : input.value;
    range.setAttribute("aria-valuetext", text);
  }
  range.addEventListener("input", (event) => {
    event.stopPropagation();
    if (range.disabled || input.disabled || input.readOnly) return sync();
    const position = Number(range.value);
    input.value = optional && position < start ? "" : String(stops ? stops[position - start] : position);
    input.dispatchEvent(new event.constructor("input", { bubbles: true }));
  });
  input.addEventListener("input", sync);
  input.addEventListener("change", sync);
  sync();
  return sync;
}

/** Attach to a field or a wrapped checkbox. Call sync after restoring or disabling the exact input. */
export function addGuide(node, input, key, { help, recommendation, slider } = {}) {
  const label = node.querySelector("label");
  const name = label.textContent.trim();
  const [explanation, advice] = Object.hasOwn(GUIDES, key) ? GUIDES[key] : [];
  attachTip(label, input, name, help || explanation || name,
    recommendation || advice || RUNTIME_ADVICE[key] || "Leave on Auto unless you need to override the runtime.");
  if (slider && input.type === "number") return attachSlider(input, key, name);
  return () => {};
}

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
  const keys = ["mode", "preset", "model", "engine", "accelerator", "quant", "revision", "model_file", "vision", "projector",
    "runtime_id", "weights_id"];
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
  const profileField = field("Performance profile", profile).node;
  addGuide(profileField, profile, "profile");
  const profiles = el("div", { class: "local-stack" }, profileField, description, savedSummary, reuse);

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
  addGuide(length, size, "size");

  const controls = el("div", { class: "local-stack" });
  const reset = action("reset-tuning", "Reset runtime options to Auto", () => { setTuning({}); edit(); });
  const info = line();
  const tuning = el("div", { class: "local-stack" }, info, controls, reset);
  const rows = new Map();
  let target, schema, values, sourceEngine;

  function setTuning(settings, restored = false) {
    // An earlier model's schema cannot rule out overrides in a newly loaded draft.
    if (restored) sourceEngine = null;
    values = { ...settings };
    for (const [key, { input, sync }] of rows) {
      input.value = String(values[key] ?? "");
      sync();
    }
  }

  function draw(schema) {
    if (controls.querySelector('[aria-expanded="true"]')) hideGuide?.();
    rows.clear();
    const groups = new Map();
    for (const [key, spec] of Object.entries(schema)) {
      const { choices, label, help, type, min, max } = spec;
      const id = `local-tuning-${key}`;
      const select = choices?.length > 0;
      if (!select && (type !== "int" || !Number.isInteger(min) || !Number.isInteger(max) || min > max)) continue;
      const input = select ? el("select", { class: "select", id }, choice("", "Auto"),
        choices.map((value) => choice(value, value === "auto" ? "Explicit auto" : value)))
        : el("input", { id, type: "number", step: 1, class: "input num", min, max, placeholder: "Auto" });
      const item = field(label, input);
      input.value = String(values[key] ?? "");
      const sync = addGuide(item.node, input, key, { help, slider: !select && key !== "cpu_mask" && min < max });
      const category = ["threads", "threads_batch", "cpu_mask", "cpu_moe", "numa", "gpu_reserve_mb", "gpu_memory_percent", "cuda_graphs"].includes(key)
        ? "CPU and GPU" : ["batch", "ubatch", "continuous_batching", "speculative", "reasoning_budget", "flash_attention"].includes(key)
          ? "Batching and generation" : "Memory and cache";
      if (!groups.has(category)) groups.set(category, el("details", {}, el("summary", { text: category }), el("div", { class: "local-options" })));
      const group = groups.get(category);
      group.lastChild.append(item.node);
      rows.set(key, { input, item, spec, sync, group });
      input.addEventListener(select ? "change" : "input", () => {
        if (rows.get(key)?.input !== input) return;
        if (!input.value && !input.validity?.badInput) delete values[key];
        else if (type === "int") values[key] = input.value ? Number(input.value) : NaN;
        else values[key] = input.value;
        edit();
      });
    }
    controls.hidden = !rows.size;
    fill(controls, [...groups.values()]);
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
    setText(hint, allowed(limits?.safe) ? `Auto estimate: ${tokens(limits.safe)} tokens. Leave room for the reply.`
      : managed ? "Start with 8K for chat. Preview the plan to check Auto and the model maximum."
        : "Leave room for the prompt and reply within the server’s context limit.");
    if (!managed) return false;

    const identity = [config.engine, config.accelerator, config.preset, config.model, config.revision, config.model_file, config.quant,
      config.projector, config.gpu_layers, config.vision, config.runtime_id, config.weights_id];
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
    setText(info, [rows.size ? "Leave values on Auto unless you need to tune this runtime." : plan ? "No runtime options available." : "Preview the plan to see supported options.",
      missing.length && `Overrides not shown: ${missing.map((key) => `${key}: ${values[key]}`).join(", ")}.`,
      incompatible && "Reset the options to Auto or return to the previous runtime before continuing."].filter(Boolean).join(" "));
    info.className = incompatible ? "inline-error" : "panel-sub";
    let invalid = incompatible;
    for (const [key, { item, spec, sync, group }] of rows) {
      const value = values[key];
      let error;
      if (value != null) {
        if (spec.choices?.length && !spec.choices.some((choice) => String(choice) === String(value))) error = "Choose a listed value or Auto.";
        else if (spec.type === "int" && (!Number.isInteger(value) || value < spec.min || value > spec.max)) error = `Enter a whole number from ${spec.min} to ${spec.max}.`;
      }
      item.set(error);
      sync();
      if (error) {
        group.open = true;
        invalid = true;
      }
    }
    return invalid;
  }
  return { profiles, length, hint, tuning, show, setTuning, read: () => ({ ...values }) };
}
