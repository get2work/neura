// One local chat model. A status read never contacts the model server or starts a worker.
import { get as dashboardGet, post as dashboardPost } from "./api.js";
import { ask } from "./asking.js";
import { field } from "./dialog.js";
import { el, fill, fmtTime, poller, setBadge, setText, stateBox } from "./dom.js";
import { icon } from "./icons.js";
import { createLocalDevices } from "./local_devices.js";
import { createLocalLab } from "./local_lab.js";
import { contextDetails, createLocalOptions, createRuntimeDetails, same, suggestions } from "./local_options.js";
import { createLocalPerformance } from "./local_performance.js";
import { choiceList, outcome } from "./setup_parts.js";

const MODES = { off: "Off", external: "Connect", managed: "Managed" };
const ENGINES = { auto: "Auto", mlx: "MLX", llama: "llama.cpp", vllm: "vLLM" };
const ACCELERATORS = { auto: "Auto", cuda: "CUDA", vulkan: "Vulkan", metal: "Metal", rocm: "ROCm", cpu: "CPU" };
const STATES = { downloading: "Downloading", off: "Off", external: "External", starting: "Starting", ready: "Ready", stopped: "Stopped", error: "Error", stopping: "Stopping" };
const LIMITS = {
  context: ["Context (tokens)", 512, 16777216], max_tokens: ["Max output (tokens)", 1, 1048576],
  temperature: ["Temperature", 0, 2], top_p: ["Top P", 0, 1], timeout: ["Total request (seconds)", 1, 604800],
  queue_timeout: ["Queue (seconds)", 0, 3600], prompt_timeout: ["Prompt (seconds)", 1, 604800],
  first_token_timeout: ["First token (seconds)", 1, 604800], idle_timeout: ["Idle (seconds)", 1, 604800],
  download_timeout: ["Download (seconds)", 60, 86400], install_timeout: ["Install (seconds)", 60, 14400],
  startup_timeout: ["Startup (seconds)", 5, 1800], load_timeout: ["Load model (seconds)", 30, 21600],
  upgrade_timeout: ["Upgrade (seconds)", 30, 21600],
  concurrency: ["Concurrent requests", 1, 16], gpu_layers: ["GPU layers", -1, 999],
};
const DOWNLOAD = "Starting may install a private runtime (including numbered upstream llama.cpp builds, even prereleases) and download tens of GB of model weights. Check disk space, memory, data costs and model license terms first.";
const option = (value, text) => el("option", { value, text });
const button = (id, text, onclick, primary = false) => el("button", { id: `local-${id}`, type: "button", class: primary ? "btn btn-primary" : "btn", text, onclick });
const note = (text) => el("p", { class: "panel-sub", text });
const row = (...nodes) => el("div", { class: "local-row" }, nodes);
const MANAGED_TIMERS = ["download_timeout", "install_timeout", "startup_timeout", "load_timeout", "upgrade_timeout"];
const PROJECTORS = ["auto", "bf16", "f16", "f32", "q8_0", "q5_k_m", "q4_k_m"];

function validFile(name) {
  return name.length <= 512 && /\.gguf$/i.test(name) && name.split("/").every((part) =>
    /^\w[\w.+-]{0,179}$/.test(part) && !part.endsWith(".") && !part.includes("..") && !/^(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|$)/i.test(part));
}

function validAddress(value) {
  const match = /^https?:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::(\d{1,5}))?(?:\/v1(?:\/chat\/completions)?)?\/?$/i.exec(value);
  return match && (!match[1] || (+match[1] > 0 && +match[1] <= 65535));
}

const ACTIONS = { installable: "Install and start", repair_required: "Repair and start", update_required: "Update and start" };
const STATUS_TEXT = { ready: "Installed", installable: "Installable", update_required: "Update required", repair_required: "Repair required",
  incompatible: "Incompatible", unavailable: "Unavailable" };
const FIX = {
  local_disk: "Free space on the proxy host before retrying.",
  local_memory: "Reduce context or concurrency, or choose smaller weights.",
  local_accelerator: "Check the driver or choose another accelerator.",
  local_architecture: "Update the runtime or choose another model.",
  local_format: "Check the repository format and quantization.",
  local_build: "Update or repair this runtime.",
  local_validation: "Check model capabilities, then retry the smoke test by starting again.",
};

function candidate(plan, config) {
  return plan?.candidates.find((item) => (config.engine === "auto" || config.engine === item.engine)
    && (config.accelerator === "auto" || config.accelerator === item.accelerator) && item.eligible);
}

function launchAction(item) {
  if (item?.installed && item.status === "installable") return null;
  return ACTIONS[item?.status];
}

function fallbackOffer(fallback) {
  if (typeof fallback?.offer !== "string" || !fallback.offer) return null;
  const { engine, accelerator, repo, offer } = fallback;
  return { engine, accelerator, repo, offer };
}

function question(action, config, stopping, plan, fallback) {
  const override = config.memory_override ? "Memory checks overridden: this may exhaust memory and freeze the host. " : "";
  const selected = candidate(plan, config);
  const setup = selected ? `Planned: ${target(selected)}.` : "No eligible runtime. You can save these settings but cannot start yet.";
  const review = [setup, `Context: ${config.context} tokens.`, config.quant && `Quantization: ${config.quant}.`,
    config.model_file && `File: ${config.model_file}.`, config.revision && `Revision: ${config.revision}.`,
    config.projector !== "auto" && `Vision projector: ${config.projector}.`, ...(plan?.warnings ?? []), override + DOWNLOAD].filter(Boolean).join(" ");
  if (action === "fallback") return ["Start the alternative server?", `Use ${target(fallback)} instead? This may download different weights. ${override}${DOWNLOAD}`, "Use alternative"];
  if (action === "start") return ["Start the local server?", review, launchAction(selected) || "Download and start"];
  if (action === "update") return ["Update and start?", `This updates the runtime and starts the saved model, replacing any running server. ${review}`, "Update and start"];
  if (action !== "save") return null;
  const stop = stopping ? "Saving stops the current managed server. " : "";
  if (config.mode !== "managed") return stopping ? ["Stop and save?", stop, "Stop and save"] : null;
  const start = config.autostart ? "The server will start automatically when the proxy next starts." : "Start the server separately after saving.";
  const updates = config.auto_update ? "On launch, the proxy can automatically download runtime updates up to once a week." : "Automatic runtime updates are off.";
  return ["Save managed setup?", `${stop}Saving alone downloads nothing. ${start} ${updates} ${review}`, "Save setup"];
}

const target = ({ engine, accelerator, repo }) => [ENGINES[engine] || engine, ACCELERATORS[accelerator] || accelerator, repo].filter(Boolean).join(" · ");

function gib(value, label) {
  if (!Number.isFinite(value)) return "";
  const amount = value > 0 && value < 0.01 ? "<0.01" : +value.toFixed(2);
  return `${amount} GiB ${label}`;
}

function architecture(info) {
  if (!info) return "";
  return [info.attention, info.heads && `${info.heads} heads (${info.kv_heads} KV)`,
    info.full_layers && `${info.full_layers} full layers`, info.sliding_layers && `${info.sliding_layers} sliding layers (window ${info.sliding_window})`,
    info.linear_layers && `${info.linear_layers} linear layers`, info.experts && `${info.active_experts} of ${info.experts} experts active`].filter(Boolean).join(" · ");
}

function createPlan(applySuggestion) {
  const heading = el("h3", { tabindex: "-1" });
  const warnings = el("div", { class: "local-stack small" });
  const breakdown = note();
  const context = el("div");
  const suggestion = note();
  const apply = button("apply", "Apply suggestions", applySuggestion);
  const list = el("div", { class: "local-stack" });
  const node = el("section", { class: "card local-stack local-plan", hidden: true }, heading, warnings,
    breakdown, context, el("div", { class: "toolbar" }, suggestion, apply), list);
  let previous;
  function show(plan, dirty, blocked, config) {
    node.hidden = !plan;
    if (!plan) return;
    setText(heading, dirty ? "Setup preview" : "Server plan");
    const { details } = suggestions(plan, config);
    apply.hidden = apply.disabled = !details.length;
    setText(suggestion, details.length ? `Suggested changes to your draft:\n${details.join("\n")}` : "");
    suggestion.parentNode.hidden = !details.length;
    const key = JSON.stringify([plan, blocked]);
    if (previous === key) return;
    previous = key;
    const { candidates, breakdown: costs } = plan;
    context.hidden = !plan.context;
    fill(context, contextDetails(plan.context));
    setText(breakdown, [gib(costs.weights_gb, "weights"), gib(costs.kv_cache_gb, "context cache"), gib(costs.buffers_gb, "buffers"),
      costs.vision_gb && gib(costs.vision_gb, "vision"), costs.index_gb && gib(costs.index_gb, "index"),
      costs.recurrent_gb && gib(costs.recurrent_gb, "recurrent state"), gib(costs.os_reserve_gb, "OS reserve")].filter(Boolean).join(" · "));
    breakdown.hidden = !breakdown.textContent;
    fill(warnings, blocked ? el("strong", { class: "inline-error", text: "No eligible runtime. Review the requirements below before starting." }) : null,
      plan.warnings.map((text) => el("span", { text })));
    warnings.hidden = !warnings.childElementCount;
    const focused = list.contains(document.activeElement) ? document.activeElement.closest("details")?.dataset.id : null;
    const open = new Set([...list.querySelectorAll("details")].filter((entry) => entry.open).map((entry) => entry.dataset.id));
    fill(list, candidates.map((item) => {
      const id = `${item.engine}-${item.accelerator}`;
      const facts = [["Installed", item.installed], ["Installable", item.installable], ["Compatible", item.compatible],
        ["Recommended", item.recommended], ["Running", item.running], ["Verified", item.verified]];
      const reason = [item.reason, item.minimum && `Minimum: ${item.minimum}`, item.format, architecture(item.architecture), item.repo].filter(Boolean).join("\n");
      const installed = item.status === "installable" && item.installed;
      const status = item.verified ? "Verified" : installed ? "Installed" : STATUS_TEXT[item.status] || (item.eligible ? "Eligible" : "Blocked");
      const memory = [gib(item.weights_gb, "weights"), gib(item.estimated_gb, "estimated"), gib(item.available_gb, "available")].filter(Boolean).join(" · ");
      const allocation = item.allocation ?? {};
      const placement = [gib(allocation.ram_gb, allocation.shared ? "shared RAM" : "RAM"),
        gib(allocation.gpu_gb, allocation.shared ? "of that on GPU" : "on GPU"),
        Number.isInteger(allocation.gpu_layers) && `${allocation.gpu_layers} GPU layers`].filter(Boolean).join(" · ");
      return el("details", { "data-id": id, open: open.has(id) },
        el("summary", { text: `${target({ engine: item.engine, accelerator: item.accelerator })} · ${status}${item.recommended ? " · Recommended" : ""}` }),
        el("dl", { class: "kv" }, facts.map(([name, value]) => [el("dt", { text: name }), el("dd", { text: value == null ? "Unknown" : value ? "Yes" : "No" })])),
        note(reason), note(memory), placement && note(`Estimated: ${placement}`));
    }));
    if (focused) [...list.children].find((entry) => entry.dataset.id === focused)?.querySelector("summary").focus({ preventScroll: true });
  }
  return { node, heading, show };
}

export function createLocalInference(panel) {
  let data = null;
  let mode, preset;
  let busy = false;
  let asking = false;
  let stale = false;
  let revision = 0;
  let previewed = null;
  const state = stateBox();
  const refreshStatus = () => watch.now();
  const hasDraft = () => Boolean(data && !same(draft(), data.settings));
  const devices = createLocalDevices({ refresh: refreshStatus, dirty: hasDraft, get: dashboardGet, post: dashboardPost });
  const { get } = devices;
  // Local requests use the dashboard API directly. Remote requests use the device relay.
  const remote = get !== dashboardGet;
  const destination = () => remote ? devices.node.querySelector(".device-target strong")?.textContent : "This proxy";
  let host;
  function post(path, body, options = {}) {
    const here = () => watch.active && host && host === destination();
    if (!here()) throw new Error("The setup device changed. Reload before making changes.");
    return devices.post(path, body, { ...options, retryToken: false, shouldSend: () => here() && (!options.shouldSend || options.shouldSend()) });
  }
  const lab = createLocalLab({ refresh: refreshStatus, dirty: () => busy || stale || hasDraft(), post });
  let labBlocked;
  const actual = createRuntimeDetails();
  const performance = createLocalPerformance();
  performance.node.tabIndex = -1;
  const jump = el("button", { class: "btn-link", type: "button", text: "View performance", onclick() {
    performance.node.focus({ preventScroll: true });
    performance.node.scrollIntoView({ block: "start" });
  } });
  const updated = el("span", { class: "muted small" });
  const refresh = button("refresh", "Refresh status", () => watch.now());
  const status = el("span");
  const current = el("strong", { class: "mono" });
  const activity = note();
  const message = el("div", { role: "status", class: "small" });
  const failures = el("ul", { class: "dialog-list small" });
  const start = button("start", "Start server", () => submit("start"), true);
  const stop = button("stop", "Stop server", () => submit("stop"));
  const update = button("update", "Update and start", () => submit("update"));
  const fallback = button("fallback", "Review alternative", () => submit("fallback"));
  const alternative = note();
  const actions = el("div", { class: "toolbar" }, start, stop, update, fallback);
  const chat = el("div", { class: "small" }, "Select this model in ", el("a", { class: "btn-link", href: "#chat", text: "Chat" }), ".");
  const result = outcome();
  const server = el("section", { class: "card local-stack local-server" },
    el("div", { class: "toolbar" }, el("h3", { text: "Current server" }), status), current, activity, message, failures, alternative, actions, result.node, chat, actual.node);
  const device = el("strong", { class: "small" });
  const capacity = el("span", { class: "num small" });
  const recommendation = note();
  const caution = note();
  const detection = note();
  const hostNote = note("Detection runs on the proxy host, not in this browser. For remote access, run the proxy on your inference host and use SSH or WireGuard. This does not verify an external server.");
  const hardware = el("section", { class: "card local-stack local-hardware" },
    el("div", { class: "toolbar" }, icon("local"), el("h3", { text: "Proxy host" })), device, capacity, recommendation, caution,
    el("details", {}, el("summary", { text: "Detection details" }), detection, hostNote));

  const changes = outcome();
  const discovery = outcome();
  const modes = Object.entries(MODES).map(([id, label]) => el("button", { class: "seg-btn", id: `local-${id}`, type: "button", text: label,
    hidden: remote && id === "external", disabled: remote && id === "external",
    onclick() { mode = id; edit(); } }));
  const help = note();
  const picker = choiceList("local-preset", "Model", (id) => {
    mode = "managed";
    if (preset !== id) {
      preset = id;
      inputs.repository.value = inputs.quant.value = inputs.revision.value = inputs.model_file.value = "";
      inputs.projector.value = "auto";
      inputs.vision.checked = inputs.memory_override.checked = false;
    }
    edit();
  });
  const inputs = {};
  const fields = {};
  const options = createLocalOptions(inputs, edit, (stored) => {
    restore(stored);
    edit();
    inputs.profile.focus();
    changes.say("Saved profile loaded into the draft. Review before saving.");
  });
  function entry(key, name, hint, props = {}) {
    const control = inputs[key] = el("input", { id: `local-${key}`, class: "input mono", autocomplete: "off", spellcheck: "false", oninput: edit, ...props });
    fields[key] = field(name, control, hint);
    return fields[key].node;
  }
  function check(key, label) {
    inputs[key] = el("input", { id: `local-${key}`, type: "checkbox", onchange: edit });
    return el("label", { class: "check" }, inputs[key], label);
  }
  for (const [key, [name, min, max]] of Object.entries(LIMITS)) {
    const hint = key === "gpu_layers" ? "−1 for automatic, 0 for CPU only." : key === "queue_timeout" ? "0 means do not wait for a free slot." : null;
    entry(key, name, hint,
      { class: "input num", type: "number", min, max, step: key === "temperature" || key === "top_p" ? "any" : 1 });
  }
  const url = entry("url", "Server URL", "Loopback on the proxy computer only. No API keys or credentials.", { type: "url", placeholder: "http://127.0.0.1:1234/v1" });
  const find = button("check", "Find models", () => submit("check"));
  const found = el("select", { class: "select", id: "local-found", "aria-label": "Models on the server", hidden: true, onchange() {
    if (found.value) { inputs.model.value = found.value; edit(); }
  } });
  const external = el("div", { class: "local-stack" }, url, el("div", { class: "toolbar" }, find, found), discovery.node,
    entry("model", "Exact server model ID", "Choose a result above or type the ID reported by your server."));
  inputs.engine = el("select", { class: "select", id: "local-engine", onchange: edit }, Object.entries(ENGINES).map(([id, text]) => option(id, text)));
  fields.engine = field("Runtime", inputs.engine);
  inputs.accelerator = el("select", { class: "select", id: "local-accelerator", onchange: edit }, Object.entries(ACCELERATORS).map(([id, text]) => option(id, text)));
  const runtime = row(fields.engine.node, field("Accelerator", inputs.accelerator).node);
  const repository = entry("repository", "Hugging Face repository", null, { placeholder: "owner/model" });
  const alias = entry("alias", "Model alias", "After local/ in Chat and the API. Use lowercase letters, digits and hyphens.");
  const budget = note();
  const route = el("span", { class: "mono small" });
  const vision = check("vision", "Allow pictures");
  const picture = el("span", { class: "inline-note", text: "Only if the model and runtime support vision." });
  const automation = el("div", { class: "local-stack" }, check("autostart", "Start when the proxy starts"),
    check("auto_update", "Update the runtime on launch (at most weekly)"));
  const quants = el("datalist", { id: "local-quants" });
  inputs.projector = el("select", { class: "select", id: "local-projector", onchange: edit },
    PROJECTORS.map((id) => option(id, id === "auto" ? "Auto" : id.toUpperCase())));
  fields.projector = field("Vision projector precision", inputs.projector);
  const gguf = el("div", { class: "local-stack" }, row(entry("quant", "GGUF quantization", "Blank uses the preset.", { list: quants.id }), fields.gpu_layers.node), quants,
    entry("model_file", "Exact GGUF file", "Optional. Enter the file name as listed in the repository."), fields.projector.node,
    note("In Auto, specifying GGUF options or choosing CPU only selects llama.cpp."));
  const lifecycle = el("div", { class: "local-stack" },
    entry("revision", "Repository revision", "Optional. Pin a specific version with its 40-character commit ID."), gguf, options.tuning,
    el("strong", { class: "small", text: "Setup time limits" }), row(...MANAGED_TIMERS.map((key) => fields[key].node)),
    check("memory_override", "Override memory checks"), note("Risk of exhausting memory or freezing the proxy host. This cannot bypass disk or compatibility checks."));
  const advanced = el("details", { class: "local-advanced" }, el("summary", { text: "Advanced tuning" }),
    el("div", { class: "local-stack" }, el("div", { class: "toolbar" }, vision, picture),
      check("tools", "Allow tool calls (the client executes them)"), check("structured", "Allow structured JSON output"),
      note("These features can require newer runtimes. Turn them off for text only."),
      row(fields.temperature.node, fields.top_p.node, fields.concurrency.node),
      el("strong", { class: "small", text: "Request time limits" }),
      row(fields.timeout.node, fields.queue_timeout.node), row(fields.prompt_timeout.node, fields.first_token_timeout.node, fields.idle_timeout.node), lifecycle));
  const tuning = el("div", { class: "local-stack" }, alias, route, options.profiles,
    row(options.length, fields.context.node, fields.max_tokens.node), options.hint, automation, advanced);
  const save = button("save", "Save changes", () => submit("save"), true);
  const discard = button("discard", "Discard changes", () => { restore(); edit(); });
  const feedback = el("span", { class: "inline-note" });
  const preview = button("plan", "Preview plan", () => submit("plan"));
  const footer = el("div", { class: "toolbar local-footer" }, preview, save, discard, feedback);
  const setup = el("section", { class: "card local-stack local-setup" },
    el("div", { class: "toolbar" }, el("h3", { text: "Quick setup" }), el("span", { class: "spacer" }),
      el("div", { class: "segmented", role: "group", "aria-label": "Local server mode" }, modes)),
    help, external, picker.node, runtime, repository, budget, tuning, footer, changes.node);
  const planning = createPlan(applySuggestion);
  const content = el("div", { class: "local-layout", hidden: true }, server, setup, hardware, planning.node, performance.node, lab.node);
  panel.append(el("div", { class: "panel-head" }, el("h2", { text: "Local models" }), jump, el("span", { class: "spacer" }), updated, refresh), devices.node, state.node, content);

  function hardwareDetails(hw) {
    setText(device, [hw.gpu, hw.platform === "Darwin" ? "macOS" : hw.platform, hw.arch].filter(Boolean).join(" · "));
    setText(capacity, [gib(hw.ram_gb, hw.unified ? "unified memory" : "RAM"), !hw.unified && gib(hw.vram_gb, "VRAM"), gib(hw.disk_free_gb, "disk free")].filter(Boolean).join(" · ") || "Memory unknown");
    setText(recommendation, [hw.recommended && `Recommended: ${ENGINES[hw.recommended]}.`, hw.reason].filter(Boolean).join(" "));
    setText(caution, hw.caution);
    const detected = ["cuda", "metal", "vulkan", "rocm"].filter((id) => hw[`${id}_available`]).map((id) => ACCELERATORS[id]);
    const engines = Object.entries(hw.engine_status ?? {}).map(([id, status]) =>
      [ENGINES[id], hw.installed_engines?.[id], status.replaceAll("_", " ")].filter(Boolean).join(" "));
    const gpus = (hw.gpu_devices ?? []).map((gpu) => [gpu.name, gpu.unified ? "shared" : gib(gpu.vram_gb, "VRAM"),
      gpu.runtimes.map((id) => ACCELERATORS[id]).join(", ")].filter(Boolean).join(" · "));
    setText(detection, [hw.os_version, hw.cpu, gib(hw.ram_available_gb, "available RAM"), !hw.unified && gib(hw.vram_available_gb, "available VRAM"),
      detected.length && `Detected APIs: ${detected.join(", ")}`, ...gpus, ...engines].filter(Boolean).join("\n"));
  }

  function applySuggestion() {
    if (stale || busy || mode !== "managed") return;
    const config = draft();
    const plan = previewed ?? (same(config, data.settings) ? data.plan : null);
    const { values, details } = suggestions(plan, config);
    if (!details.length) return;
    for (const [key, value] of Object.entries(values)) {
      if (key === "tuning") options.setTuning(value);
      else inputs[key].value = String(value);
    }
    edit();
    changes.say(`Changed the draft only. ${details.join(" · ")}`);
    inputs.context.focus();
  }

  function restore(saved = data.settings) {
    previewed = null;
    options.setTuning(saved.tuning);
    mode = saved.mode;
    preset = saved.preset;
    for (const [key, input] of Object.entries(inputs)) {
      if (typeof saved[key] === "boolean") input.checked = saved[key];
      else if (key !== "repository") input.value = String(saved[key] ?? "");
    }
    inputs.repository.value = mode === "external" ? "" : saved.model;
    if (mode === "managed") inputs.model.value = "";
    clearDiscovery();
  }

  function draft() {
    const saved = data.settings;
    if (mode === "off") return { ...saved, mode };
    const managed = mode === "managed";
    const config = { ...saved, mode, preset: managed ? preset : saved.mode === "external" ? saved.preset : "custom",
      model: (managed ? inputs.repository : inputs.model).value.trim(), vision: inputs.vision.checked };
    if (config.preset === "custom") config.alias = inputs.alias.value.trim();
    config.profile = inputs.profile.value;
    config.tools = inputs.tools.checked;
    config.structured = inputs.structured.checked;
    if (managed) {
      config.engine = inputs.engine.value;
      config.accelerator = inputs.accelerator.value;
      config.memory_override = inputs.memory_override.checked;
      config.revision = inputs.revision.value.trim();
      config.tuning = options.read();
      const gguf = config.engine === "llama" || config.engine === "auto";
      config.model_file = gguf ? inputs.model_file.value.trim() : "";
      config.projector = gguf && config.vision ? inputs.projector.value : "auto";
      config.quant = gguf ? inputs.quant.value.trim() : config.engine === saved.engine ? saved.quant : "";
      config.auto_update = inputs.auto_update.checked;
      config.autostart = inputs.autostart.checked;
    } else {
      if (!remote) config.url = inputs.url.value.trim();
      config.tuning = {};
      config.revision = config.model_file = "";
      config.projector = "auto";
      if (saved.mode !== "external") config.memory_override = config.auto_update = config.autostart = false;
    }
    for (const key of Object.keys(LIMITS)) {
      if (!managed && (key === "gpu_layers" || MANAGED_TIMERS.includes(key))) continue;
      if (key === "gpu_layers" && config.engine !== "llama" && config.engine !== "auto") {
        config.gpu_layers = config.engine === saved.engine ? saved.gpu_layers : -1;
        continue;
      }
      config[key] = inputs[key].value === "" ? NaN : Number(inputs[key].value);
    }
    return config;
  }

  function clearDiscovery() {
    discovery.say("");
    found.hidden = true;
    found.replaceChildren();
  }

  function edit(event) {
    previewed = null;
    if (event?.target === inputs.url) clearDiscovery();
    if ([inputs.repository, inputs.revision, inputs.model_file].includes(event?.target)) inputs.memory_override.checked = false;
    changes.say("");
    sync();
  }

  function validate(config, selected) {
    const errors = {};
    if (mode !== "off") {
      for (const [key, [, low, high]] of Object.entries(LIMITS)) {
        const value = config[key];
        if (key === "top_p") {
          if (!(value > 0 && value <= 1)) errors[key] = "Enter more than 0 and at most 1.";
        } else if (!Number.isFinite(value) || value < low || value > high || (key !== "temperature" && !Number.isInteger(value))) {
          errors[key] = `Enter ${key === "temperature" ? "a number" : "a whole number"} from ${low} to ${high}.`;
        }
      }
      if (config.max_tokens > config.context) errors.max_tokens = "Max output cannot exceed context.";
      if (config.preset === "custom" && (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(config.alias) || config.alias.length > 64 ||
          data.presets.some(({ id }) => id !== "custom" && id === config.alias))) errors.alias = "Use a unique alias of 1 to 64 characters, not a preset ID.";
    }
    if (mode === "external") {
      if (!validAddress(config.url)) errors.url = "Use a loopback URL such as http://127.0.0.1:1234/v1.";
      if (!config.model) errors.model = "Enter the exact model ID.";
      else if (!/^\w[\w.:/+-]{0,255}$/.test(config.model) || /\/\/|\.\./.test(config.model)) errors.model = "Use a model ID, not a path or URL.";
    }
    if (mode === "managed") {
      if (config.model || preset === "custom") {
        if (!/^[\w.-]+\/[\w.-]+$/.test(config.model)) errors.repository = "Enter a repository in owner/model form.";
      } else if (config.engine !== "auto" && !selected.models[config.engine]) {
        errors.repository = "No preset for this runtime. Choose another runtime or enter a repository.";
      }
      if (config.revision && !/^[a-f0-9]{40}$/.test(config.revision)) errors.revision = "Enter 40 lowercase hexadecimal characters or leave blank.";
      if (config.model_file && !validFile(config.model_file)) {
        errors.model_file = "Enter an exact .gguf file name, not a URL or local path.";
      }
      if (!PROJECTORS.includes(config.projector)) errors.projector = "Choose a listed projector precision.";
      if (config.quant && !gguf.hidden) {
        if (!/^[a-zA-Z0-9][\w-]{0,31}$/.test(config.quant)) errors.quant = "Use a quantization like Q4_K_M or leave it blank.";
        else if (!config.model && !selected.quants.includes(config.quant)) errors.quant = "Choose a listed quantization or leave it blank.";
      }
    }
    for (const [key, row] of Object.entries(fields)) row.set(errors[key]);
    return Object.keys(errors);
  }

  function modelDetails(config, selected, plan) {
    const { available = [], recommended } = data.hardware;
    const auto = config.engine === "auto";
    const llama = auto && (config.quant || config.model_file || config.projector !== "auto" || config.gpu_layers === 0);
    fields.projector.node.hidden = !config.vision;
    gguf.hidden = !auto && config.engine !== "llama";
    const engines = auto ? available.filter((id) => id === "llama" || (!llama && id === recommended)) : [config.engine];
    const estimates = engines.filter((id) => selected.models[id]).map((id) => {
      const memory = selected.memory_gb[id];
      return `${ENGINES[id]}${memory ? ` ~${memory} GB` : ""}: ${selected.models[id]}`;
    });
    inputs.repository.placeholder = preset === "custom" ? "owner/model" : "Optional override: owner/model";
    inputs.quant.placeholder = selected.quant;
    if (quants.dataset.preset !== preset) {
      quants.dataset.preset = preset;
      fill(quants, selected.quants.map((value) => option(value, value)));
    }
    const proposed = plan?.candidates[0];
    if (proposed) {
      const memory = [gib(proposed.weights_gb, "weights"), gib(proposed.estimated_gb, "estimated memory"), gib(proposed.available_gb, "budget")].filter(Boolean);
      setText(budget, [target(proposed), memory.join(" · "), !proposed.eligible && proposed.reason].filter(Boolean).join("\n"));
      return;
    }
    const defaults = !config.model && !config.model_file && config.projector === "auto" && preset !== "custom" && (!config.quant || config.quant === selected.quant || gguf.hidden);
    const weights = defaults && engines.includes("llama") && selected.size_gb
      ? `GGUF ${selected.quant}: ${selected.size_gb} GB of weights${config.vision && selected.projector_gb ? ` + ${selected.projector_gb} GB for pictures` : ""}.` : "";
    setText(budget, defaults && estimates.length ? ["Preset estimates only. Preview the plan for this host:", ...estimates, weights].filter(Boolean).join("\n")
      : "Check the repository, runtime support and memory requirements before downloading.");
  }

  function sync() {
    if (!data) return;
    const config = draft();
    const dirty = !same(config, data.settings);
    const blockLab = stale ? null : busy || dirty;
    if (labBlocked !== blockLab) {
      labBlocked = blockLab;
      lab.update(stale ? null : data);
    }
    const managed = mode === "managed";
    const off = mode === "off";
    modes.forEach((item) => item.setAttribute("aria-pressed", String(item.id === `local-${mode}`)));
    external.hidden = remote || mode !== "external";
    picker.node.hidden = !external.hidden;
    setText(help, remote && !managed ? "Choose a managed model for this device. External servers can only be configured on their own proxy."
      : managed ? "Save first, then start to install the runtime and download weights. Auto chooses an engine, not a different model."
      : off && dirty ? "Save to turn local chat off. Managed servers stop; external servers keep running."
      : off ? "Connect to an OpenAI-compatible server or pick a model below for Managed setup. Nothing downloads until you start it."
        : "Use an OpenAI-compatible server you already run. Saving does not start or stop that server.");
    picker.show(data.presets.map((p) => ({ value: p.id, label: p.name, hints: p.description })), managed ? preset : null);
    runtime.hidden = repository.hidden = budget.hidden = automation.hidden = lifecycle.hidden = preview.hidden = !managed;
    tuning.hidden = off || remote && !managed;
    alias.hidden = config.preset !== "custom";
    setText(route, `Model ID: local/${config.preset === "custom" ? config.alias : config.preset}`);
    const selected = data.presets.find(({ id }) => id === preset);
    const plan = managed ? previewed ?? (dirty ? null : data.plan) : null;
    if (managed) modelDetails(config, selected, plan);
    const errors = validate(config, selected);
    const invalidOptions = options.show(config, data, plan);
    if (invalidOptions) errors.push("tuning");
    const choice = candidate(plan, config);
    const ineligible = Boolean(plan && !choice);
    planning.show(plan, dirty, ineligible, config);
    planning.node.inert = busy || stale;
    setText(start, launchAction(choice) || "Start server");
    const blocked = busy || stale || data.active > 0 || data.queued > 0 || data.benchmark?.busy || ["stopping", "downloading"].includes(data.state)
      || ["running", "cancelling"].includes(data.benchmark?.state);
    const running = data.state === "ready" || data.state === "starting";
    actions.hidden = data.settings.mode !== "managed";
    start.hidden = running;
    stop.hidden = !running && data.state !== "error";
    stop.disabled = blocked;
    update.hidden = data.state === "starting" || (!running && Boolean(launchAction(choice)));
    start.disabled = update.disabled = blocked || dirty || ineligible;
    fallback.disabled = blocked || dirty || !fallbackOffer(data.fallback);
    find.disabled = remote || stale || busy || errors.includes("url");
    preview.disabled = stale || busy || errors.length > 0;
    save.disabled = blocked || !dirty || errors.length > 0 || (config.autostart && ineligible);
    discard.disabled = busy || !dirty;
    footer.hidden = off && !dirty;
    setText(feedback, stale ? "Refresh status before saving." : errors.length ? `Check ${invalidOptions || errors.some((key) => advanced.contains(inputs[key])) ? "Advanced tuning" : "the highlighted fields"}.`
      : config.autostart && ineligible ? "Turn off automatic start or resolve the plan warnings."
      : dirty ? data.active || data.queued ? "Wait for local requests to finish." : "Unsaved changes" : "");
    return errors.length > 0;
  }

  function render(snapshot, saved = false) {
    const { settings, presets, hardware: hw, state: phase, engine, version, model_id, active } = snapshot;
    if (!settings?.profile || !settings.tuning || !hw || !Array.isArray(presets) || !presets.some(({ id }) => id === settings.preset)) {
      throw new Error("Update the proxy to use Local models.");
    }
    host ??= destination();
    if (!host || host !== destination()) throw new Error("The setup device changed. Reload to review its settings.");
    const changed = data && !same(settings, data.settings);
    const keep = changed && !saved && !same(draft(), data.settings);
    data = snapshot;
    if (keep) changes.say("Settings changed elsewhere. Review before saving or discard to see the latest settings.", "error");
    else if (saved || content.hidden || changed) restore();
    if (changed || same(draft(), settings)) previewed = null;
    const off = phase === "off";
    const error = phase === "error";
    const verified = snapshot.verified && phase === "ready";
    setBadge(status, phase === "ready" && !verified ? "Unverified" : STATES[phase], error ? "bad" : verified ? "ok" : phase === "starting" ? "accent" : "unknown");
    current.hidden = off;
    setText(current, off ? "" : model_id);
    const runtime = settings.mode === "external" ? `${settings.model} · External hardware unknown` : [ENGINES[engine], version,
      verified ? `${ACCELERATORS[snapshot.accelerator] || "Accelerator unverified"} · Inference verified` : "Unverified"].filter(Boolean).join(" · ");
    setText(activity, off ? "Local chat is off. Qwen stays available independently." : `${runtime} · ${active} active`);
    alternative.hidden = fallback.hidden = !snapshot.fallback;
    setText(alternative, snapshot.fallback ? `Alternative: ${target(snapshot.fallback)}` : "");
    message.className = error ? "inline-error" : "small";
    const errors = snapshot.failures ?? [];
    failures.hidden = !errors.length;
    if (failures.dataset.key !== JSON.stringify(errors)) {
      failures.dataset.key = JSON.stringify(errors);
      fill(failures, errors.map((entry) => el("li", {}, el("strong", { text: `${target(entry)}: ` }),
        entry.message, " ", FIX[entry.code] || "Review the server plan and try another runtime.")));
    }
    setText(message, error ? [snapshot.message, !errors.length && FIX[snapshot.error_code]].filter(Boolean).join(" ")
      : snapshot.message || (phase === "stopped" ? candidate(snapshot.plan, settings) ? "Start the server to make this model available." : "Review the server plan before starting." : ""));
    message.hidden = !message.textContent;
    hardwareDetails(hw);
    chat.hidden = remote || !verified && phase !== "external";
    devices.update(snapshot);
    actual.update(snapshot);
    performance.update(snapshot.samples, model_id);
    jump.hidden = !snapshot.samples?.length;
    content.hidden = stale = false;
    labBlocked = busy || hasDraft();
    lab.update(snapshot);
    state.hide();
    setText(updated, `Updated ${fmtTime(new Date())}`);
    sync();
  }

  async function load() {
    if (busy && !asking) return;
    const before = revision;
    if (!data) state.loading("Reading local settings and hardware");
    try {
      const snapshot = await get("/local");
      if (before === revision) render(snapshot);
    } catch (error) {
      if (before !== revision) return;
      stale = true;
      state.error(error.status === 404 ? "Update the proxy to use Local models." : error.message, () => watch.now());
      sync();
    }
  }

  async function submit(action) {
    const control = { save, check: find, start, stop, update, plan: preview, fallback }[action];
    if (busy || control.disabled || !watch.active) return;
    const config = draft();
    const saved = data.settings;
    const told = action === "save" || action === "plan" ? changes : action === "check" ? discovery : result;
    let focus = control;
    busy = true;
    const attempt = ++revision;
    const stillHere = () => watch.active && revision === attempt;
    try {
      if (action === "plan" || (action === "save" && mode === "managed" && !previewed)) {
        setup.inert = true;
        sync();
        told.say("Checking hardware and requirements…");
        const response = await post("/local/plan", { settings: config }, { shouldSend: stillHere });
        if (!stillHere()) return;
        if (!same(config, draft())) throw new Error("The draft changed. Preview it again.");
        previewed = response.plan;
        if (!previewed) throw new Error("Could not preview this model. Refresh status and try again.");
        hardwareDetails(response.hardware);
        told.say("");
        const invalid = sync();
        if (action === "plan" || invalid || (config.autostart && !candidate(previewed, config))) {
          focus = planning.heading;
          return;
        }
      }
      if (!stillHere()) return;
      const proposed = action === "fallback" ? fallbackOffer(data.fallback) : null;
      if (action === "fallback" && !proposed) return;
      const review = () => question(action, config, data.state === "ready" || data.state === "starting", previewed || data.plan, proposed);
      const prompt = review();
      const phase = data.state;
      if (prompt) {
        asking = true;
        const approved = await ask(prompt[0], remote ? `${host}. ${prompt[1]}` : prompt[1], prompt[2]);
        asking = false;
        if (!approved || !stillHere()) return;
        if (proposed && !same(proposed, fallbackOffer(data.fallback))) throw new Error("The alternative changed. Review it again before starting.");
        if (stale || data.state !== phase || data.active || data.queued || data.benchmark?.busy
            || !same(saved, data.settings) || !same(config, draft()) || !same(prompt, review())) {
          throw new Error("Settings or requirements changed. Review them again before continuing.");
        }
      }
      const sending = ++revision; // Ignore any poll that began while the dialog was open.
      setup.inert = true;
      sync();
      if (action === "check") clearDiscovery();
      told.say({ check: "Finding models…", save: "Saving…", start: "Starting…", stop: "Stopping…", update: "Requesting update…", fallback: "Starting alternative…" }[action]);
      const body = action === "save" ? { settings: config, confirm: Boolean(prompt) }
        : action === "check" ? { url: config.url } : action === "stop" ? {}
          : action === "fallback" ? { confirm: true, ...proposed } : { confirm: true };
      const snapshot = await post(action === "save" ? "/local" : `/local/${action}`, body,
        { timeout: 60000, shouldSend: () => revision === sending });
      if (revision !== sending) return;
      render(snapshot, action === "save");
      told.say("");
      if (action === "check") {
        const models = snapshot.models;
        found.hidden = !models.length;
        fill(found, option("", "Choose a model"), models.map((id) => option(id, id)));
        found.value = "";
        if (models.length) focus = found;
        else discovery.say("No models reported. Load a model on the server and try again.");
      } else if (action === "save") {
        const managed = config.mode === "managed";
        const blocked = managed && !candidate(snapshot.plan, snapshot.settings);
        changes.say(blocked ? "Saved. Review plan warnings before starting." : managed ? "Saved. Start the server when ready." : "Saved.", "ok");
        focus = blocked ? planning.heading : managed ? start : modes.find((item) => item.id === `local-${mode}`);
      } else focus = stop.hidden ? start : stop;
    } catch (error) {
      told.say(error.message, "error");
      if (action !== "check" && action !== "plan") stale = true;
    } finally {
      busy = asking = setup.inert = false;
      sync();
      if (stale || data.state === "starting") watch.now();
      if (watch.active && (document.activeElement === document.body || document.activeElement === control)) focus.focus();
    }
  }

  const watch = poller(load, () => data?.state === "starting" || data?.state === "stopping" ? 1500 : 5000);
  function show() {
    devices.start();
    watch.start();
  }
  function hide() {
    watch.stop();
    devices.stop();
    revision++;
    stale = true;
    previewed = null;
    sync();
  }
  return { show, hide, unsaved: () => (busy || hasDraft()) && "changes in Local models" };
}
