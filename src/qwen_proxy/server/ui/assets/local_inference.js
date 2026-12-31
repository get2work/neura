// One local chat model. A status read never contacts the model server or starts a worker.
import { get as dashboardGet, post as dashboardPost } from "./api.js";
import { ask } from "./asking.js";
import { field } from "./dialog.js";
import { el, fill, fmtInt, fmtTime, poller, setBadge, setText, stateBox } from "./dom.js";
import { icon } from "./icons.js";
import { createLocalDevices, stopOnly } from "./local_devices.js";
import { ASSISTANCE, CONTROL_TIMEOUT, createLocalLab } from "./local_lab.js";
import { addGuide, contextDetails, createLocalOptions, createRuntimeDetails, same, suggestions } from "./local_options.js";
import { createLocalPerformance } from "./local_performance.js";
import { createModelSettings, freshModel, managedConfig } from "./model_settings.js";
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
const SLIDERS = ["context", "max_tokens", "temperature", "top_p", "concurrency", "gpu_layers"];
const GUIDE = {
  engine: ["The software that runs the model. Auto ranks compatible engines without changing the model.", "Start with Auto. Choose llama.cpp for GGUF files."],
  runtime_id: ["Neura can manage a private copy or launch a compatible runtime already on this computer.", "Choose an existing copy only if you trust it. Neura won't update it."],
  accelerator: ["The hardware used to process your messages.", "Leave on Auto. CPU needs no graphics card but is usually slower."],
  repository: ["Where to find the model files on Hugging Face. An override replaces the preset repository.", "Use the preset unless you know the format matches your runtime."],
  alias: ["The short name your apps use after local/.", "Use a unique name such as office-chat."],
  url: ["Address of an OpenAI-compatible server on the same computer as Neura.", "Use its loopback /v1 address without a key."],
  model: ["The name your server expects in a chat request.", "Use Find models to avoid typing it by hand."],
  revision: ["Locks the model to a particular version of its repository.", "Leave blank unless you need an exact commit."],
  quant: ["Smaller weight formats use less memory but can reduce quality.", "Use the preset first. Consider a smaller format if memory is tight."],
  model_file: ["Selects one GGUF file within the repository, not a path on this computer.", "Leave blank to let Neura select the file."],
  projector: ["Controls how precisely the vision component translates pictures for the model.", "Use Auto for a matching file."],
  vision: ["Lets compatible models read pictures. Extra files and memory may be required.", "Leave off for text-only chat."],
  tools: ["Allows the model to request actions from your client. The client runs them.", "Enable only with a client that checks actions before running them."],
  structured: ["Lets apps request replies as structured JSON rather than plain text.", "Leave off unless your app needs it."],
  autostart: ["Starts this model each time Neura starts. This may use memory even when idle.", "Start manually until you have tested this setup."],
  auto_update: ["On launch, Neura can download a new version of its private runtime up to once a week.", "Leave off to review updates yourself."],
  memory_override: ["Allows a launch that exceeds the estimated memory budget. The computer can freeze.", "Keep off. Try a smaller model or shorter conversation first."],
  timeout: ["Maximum time for a whole request, including a long reply.", "Keep 14400 seconds for slow local models."],
  queue_timeout: ["Time a request waits when every slot is busy.", "Use 0 to reject immediately, or 30 seconds for brief bursts."],
  prompt_timeout: ["Time allowed to process the incoming conversation.", "Keep 3600 seconds for large documents."],
  first_token_timeout: ["How long to wait for the reply to begin.", "Try 3600 seconds on slower hardware."],
  idle_timeout: ["How long a reply may go silent before Neura gives up.", "Try 300 seconds to tolerate pauses."],
  download_timeout: ["Time allowed to fetch model files.", "Allow 21600 seconds (6 hours) for large downloads."],
  install_timeout: ["Time allowed to install a private runtime.", "Start with 1800 seconds (30 minutes)."],
  startup_timeout: ["Time allowed for the server process to start responding.", "Start with 120 seconds."],
  load_timeout: ["Time allowed to load the model into memory.", "Allow 900 seconds (15 minutes) for large models."],
  upgrade_timeout: ["Time allowed to update a private runtime.", "Start with 1800 seconds (30 minutes)."],
};
const LOCATIONS = { managed: "Neura cache", huggingface: "Hugging Face cache", folder: "Local folder" };
const fileLocation = (item) => [LOCATIONS[item.source], item.location].filter(Boolean).join(" · ");
const SOURCES = { managed: "Neura-managed", current: "Current Python", venv: "Virtual environment", assistant: "Repair assistant", system: "System" };
const MODEL_KEYS = ["preset", "alias", "engine", "model", "revision", "model_file", "quant", "vision", "projector"];
const runtimeName = (item) => [item.name || ENGINES[item.engine], item.version, SOURCES[item.source] || item.source].filter(Boolean).join(" · ");
const runtimeIdValid = (id) => typeof id === "string" && /^[a-f0-9]{32}$/.test(id);
const installed = (hw) => (hw.runtimes ?? []).filter((item) => item.source !== "managed" && runtimeIdValid(item.id) && ENGINES[item.engine] && item.engine !== "auto");

function runtimeLabel(item, rows) {
  const name = runtimeName(item);
  if (!runtimeIdValid(item.id)) return name;
  const others = rows.filter((row) => row.id !== item.id && row.source === item.source && row.version === item.version
    && runtimeIdValid(row.id) && runtimeName(row) === name);
  if (!others.length) return name;
  let length = 8;
  while (others.some((row) => row.id.startsWith(item.id.slice(0, length)))) length++;
  const id = length <= 12 ? item.id.slice(0, length) : item.id.slice(0, 8) + "…" + item.id.slice(length - 4, length);
  return name + " · #" + id;
}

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
  local_accelerator_unverified: "The model loaded. Update Neura and retry with the cached weights.",
  local_architecture: "Update the runtime or choose another model.",
  local_format: "Check the repository format and quantization.",
  local_build: "Update or repair this runtime.",
  local_validation: "Check model capabilities, then retry the smoke test by starting again.",
};

function candidate(plan, config) {
  return plan?.candidates.find((item) => (config.engine === "auto" || config.engine === item.engine)
    && (config.accelerator === "auto" || config.accelerator === item.accelerator) && item.eligible
    && (!item.runtime_id || item.runtime_id === config.runtime_id) && (!item.weights_id || item.weights_id === config.weights_id));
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

function question(action, config, stopping, plan, fallback, runtime, weights) {
  const override = config.memory_override ? "Memory checks overridden: this may exhaust memory and freeze the host. " : "";
  const selected = candidate(plan, config);
  const setup = selected ? `Planned: ${target(selected)}.` : "No eligible runtime. You can save these settings but cannot start yet.";
  const startup = [runtime ? `Use existing ${runtime} without installing or updating it.` : "",
    weights ? `Use local files for ${weights.repo} (${fileLocation(weights)}). No model download.` : "",
    !runtime && weights ? "Starting may install a private runtime, including prerelease builds." : "",
    runtime && !weights ? "Starting may download tens of GB of model weights. Check disk space, data costs and license terms." : "",
    !runtime && !weights ? DOWNLOAD : ""].filter(Boolean).join(" ");
  const review = [setup, `Context: ${config.context} tokens.`, config.quant && `Quantization: ${config.quant}.`,
    config.model_file && `File: ${config.model_file}.`, config.revision && `Revision: ${config.revision}.`,
    config.projector !== "auto" && `Vision projector: ${config.projector}.`, ...(plan?.warnings ?? []), override + startup].filter(Boolean).join(" ");
  if (action === "fallback") return ["Start the alternative server?", `Use ${target(fallback)} instead? This may download different weights. ${override}${DOWNLOAD}`, "Use alternative"];
  if (action === "start") return ["Start the local server?", review, runtime ? "Start server" : launchAction(selected) || (weights ? "Start server" : "Download and start")];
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

const MODEL_STAGES = { __proto__: null, checking: "Checking model files", downloading: "Downloading model",
  verifying: "Verifying model files", loading: "Loading model into memory", testing: "Testing inference with a short prompt" };

function modelSize(bytes, total = bytes) {
  const large = bytes >= 1024 ** 3;
  const scale = large ? 1024 ** 3 : 1024 ** 2;
  const rounded = +(bytes / scale).toFixed(2);
  const almost = bytes < total && bytes < rounded * scale && rounded === +(total / scale).toFixed(2);
  const amount = bytes && !rounded ? "<0.01" : almost ? `<${rounded}` : rounded;
  return `${amount} ${large ? "GiB" : "MiB"}`;
}

function createModelProgress() {
  const stageName = el("strong", { role: "status" });
  const percent = el("strong", { class: "num" });
  const title = el("div", { class: "toolbar" }, stageName, percent);
  const amount = el("span", { class: "num muted" });
  const value = el("span");
  const bar = el("div", { class: "track", role: "progressbar" }, value);
  const node = el("div", { class: "local-progress small", hidden: true });

  function update({ state, model_progress: progress, message }) {
    const stage = progress?.stage;
    if (state !== "starting" || typeof stage !== "string" || !MODEL_STAGES[stage]) {
      if (!node.hidden) fill(node);
      node.hidden = true;
      return message;
    }
    const { done_bytes: done, total_bytes: total } = progress;
    const known = (stage === "downloading" || stage === "verifying") && Number.isSafeInteger(done) && done >= 0
      && Number.isSafeInteger(total) && total > 0 && done <= total;
    const measured = known && stage === "downloading";
    const descriptive = (stage === "checking" && /^Checking /.test(message)) || (stage === "verifying" && /^Verifying cached /.test(message));
    const label = descriptive ? message : MODEL_STAGES[stage];
    const detail = known ? `${modelSize(done, total)} of ${modelSize(total)} downloaded` : "";
    if (node.hidden) fill(node, title, bar, amount);
    node.hidden = false;
    setText(stageName, label);
    bar.setAttribute("aria-label", label);
    amount.hidden = !known;
    setText(amount, measured && done === total ? `${detail} · Verification pending` : detail);
    percent.hidden = !measured;
    if (measured) {
      // Only the transfer has a denominator. Never round up to a finished download.
      const pct = Math.floor(done / total * 1000) / 10;
      setText(percent, done && !pct ? "<0.1%" : `${pct}%`);
      bar.setAttribute("aria-valuenow", pct);
      bar.setAttribute("aria-valuetext", `${percent.textContent}, ${amount.textContent}`);
      value.style.width = `${done / total * 100}%`;
    } else {
      setText(percent, "");
      bar.removeAttribute("aria-valuenow");
      bar.removeAttribute("aria-valuetext");
      value.style.width = "";
    }
    if (known && /^(Downloading|Verifying) model: [\d,]+ of [\d,]+ bytes$/.test(message)) return "";
    if (stage === "loading" && message === "Starting the engine and loading local weights") return "";
    if (stage === "testing" && message === "Checking inference with a short local prompt") return "";
    return message === label ? "" : message;
  }
  return { node, update };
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
  const node = el("section", { class: "card local-stack local-plan", hidden: true }, heading,
    el("div", { class: "toolbar" }, suggestion, apply), warnings,
    el("details", {}, el("summary", { text: "Memory and context estimates" }), breakdown, context),
    el("details", {}, el("summary", { text: "Compare runtimes" }), list));
  let previous;
  function show(plan, dirty, blocked, config) {
    node.hidden = !plan;
    if (!plan) return;
    setText(heading, dirty ? "Setup preview" : "Server plan");
    const { details } = suggestions(plan, config);
    apply.hidden = apply.disabled = !details.length;
    setText(suggestion, details.length ? `Suggested changes to your draft:\n${details.join("\n")}` : "");
    suggestion.parentNode.hidden = !details.length;
    const key = JSON.stringify([plan, blocked, config.runtime_id]);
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
      const source = config.runtime_id && item.engine === config.engine ? "Existing runtime" : "Neura-managed";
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
        el("summary", { text: `${target({ engine: item.engine, accelerator: item.accelerator })} · ${source} · ${status}${item.recommended ? " · Recommended" : ""}` }),
        el("dl", { class: "kv" }, facts.map(([name, value]) => [el("dt", { text: name }), el("dd", { text: value == null ? "Unknown" : value ? "Yes" : "No" })])),
        note(reason), note(memory), placement && note(`Estimated: ${placement}`));
    }));
    if (focused) [...list.children].find((entry) => entry.dataset.id === focused)?.querySelector("summary").focus({ preventScroll: true });
  }
  return { node, heading, show };
}

export function createLocalInference(panel) {
  let data = null;
  let mode, preset, runtimeId, weightsId, selectedFiles;
  let previewHardware = null;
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
  const withTarget = (text) => remote ? `${host}. ${text}` : text;
  function post(path, body, options = {}) {
    const here = () => watch.active && host && host === destination();
    if (!here()) throw new Error("The setup device changed. Reload before making changes.");
    return devices.post(path, body, { ...options, retryToken: false, shouldSend: () => here() && (!options.shouldSend || options.shouldSend()) });
  }
  let choosingModel = false;
  let pendingTrial;
  const perModel = () => !remote && Array.isArray(data?.model_configs);
  const modeOnly = (config = draft()) => !busy && !stale && config.mode === "managed"
    && (choosingModel && !same(config, data.settings) || data.settings.mode === "off" && same(config, { ...data.settings, mode: "managed" }));
  const occupied = () => busy || stale || data.active > 0 || data.queued > 0 || data.benchmark?.busy
    || ["stopping", "downloading"].includes(data.state) || ["running", "cancelling"].includes(data.benchmark?.state);
  const canSwitch = () => perModel() && watch.active && host === destination() && !occupied() && data.state !== "starting"
    && (!hasDraft() || modeOnly());
  const lab = createLocalLab({ refresh: refreshStatus, dirty: () => busy || stale || hasDraft(), modeOnly, post, remote, withTarget,
    onUse: useModel, onLoadTrial: loadTrial });
  let labBlocked;
  const actual = createRuntimeDetails();
  const performance = createLocalPerformance();
  performance.node.tabIndex = -1;
  const jump = el("button", { class: "btn-link", type: "button", text: "View performance", onclick() {
    performance.node.focus({ preventScroll: true });
    performance.node.scrollIntoView({ block: "start" });
  } });
  const benchmarks = button("benchmark-jump", "Benchmarks", lab.openBenchmarks);
  benchmarks.className = "btn-link";
  benchmarks.hidden = true;
  benchmarks.setAttribute("aria-controls", "local-benchmarks");
  const updated = el("span", { class: "muted small" });
  const refresh = button("refresh", "Refresh status", () => watch.now());
  const status = el("span");
  const current = el("strong", { class: "mono" });
  const activity = note();
  const progress = createModelProgress();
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
    el("div", { class: "toolbar" }, el("h3", { text: "Current server" }), status), current, activity,
    progress.node, message, failures, alternative, actions, result.node, chat, actual.node);
  const device = el("strong", { class: "small" });
  const capacity = el("span", { class: "num small" });
  const recommendation = note();
  const caution = note();
  const detection = note();
  const foundRuntimes = note();
  const assistant = note();
  const hostNote = note("Detection runs on the proxy host, not in this browser. For remote access, run the proxy on your inference host and use SSH or WireGuard. This does not verify an external server.");
  const hardware = el("section", { class: "card local-stack local-hardware" },
    el("div", { class: "toolbar" }, icon("local"), el("h3", { text: "Proxy host" })), device, capacity, recommendation, caution, foundRuntimes, assistant,
    el("details", {}, el("summary", { text: "Detection details" }), detection, hostNote));

  const changes = outcome();
  const discovery = outcome();
  const modes = Object.entries(MODES).map(([id, label]) => el("button", { class: "seg-btn", id: `local-${id}`, type: "button", text: label,
    hidden: remote && id === "external", disabled: remote && id === "external",
    onclick() {
      if (id === "managed" && mode === "external" && perModel() && data.settings.mode === "external") return pickPreset("custom");
      mode = id;
      edit();
    } }));
  const help = note();
  const inventory = button("inventory-jump", "Use a local model", () => {
    const section = lab.node.querySelector("#local-inventory");
    if (!section || lab.node.hidden) return;
    section.focus({ preventScroll: true });
    section.scrollIntoView({ block: "start" });
  });
  inventory.className = "btn-link";
  const selection = el("summary");
  const loaded = outcome();
  loaded.node.tabIndex = -1;
  const configs = createModelSettings((settings) => {
    if (canSwitch()) loadSettings(settings, "Saved settings loaded into the draft.");
  });
  const picker = choiceList("local-preset", "Model", pickPreset);
  function pickPreset(id) {
    if (perModel()) {
      if (!canSwitch()) {
        sync();
        loaded.say("Save or discard edits and wait for the server to be idle before switching models.", "error");
        return;
      }
      const matches = configs.matches((row) => id !== "custom" && row.preset === id && !row.model && !row.weights_id);
      switchModel(matches, freshModel(id));
      return;
    }
    mode = "managed";
    if (preset !== id || selectedFiles) {
      preset = id;
      inputs.repository.value = inputs.quant.value = inputs.revision.value = inputs.model_file.value = "";
      inputs.projector.value = "auto";
      inputs.gpu_layers.value = "-1";
      inputs.vision.checked = inputs.memory_override.checked = false;
    }
    edit();
  }
  const choices = el("details", { class: "local-choices" }, selection, picker.node);
  const guides = [];
  const inputs = {};
  const fields = {};
  const options = createLocalOptions(inputs, edit, (stored) => {
    restore(stored);
    edit();
    inputs.profile.focus();
    changes.say("Saved profile loaded into the draft. Review before saving.");
  });
  function guided(key, node, input = inputs[key]) {
    const [help, recommendation] = GUIDE[key] ?? [];
    guides.push(addGuide(node, input, key, { help, recommendation, slider: SLIDERS.includes(key) }));
    return node;
  }
  function entry(key, name, hint, props = {}) {
    const control = inputs[key] = el("input", { id: `local-${key}`, class: "input mono", autocomplete: "off", spellcheck: "false", oninput: edit, ...props });
    fields[key] = field(name, control, hint);
    return guided(key, fields[key].node);
  }
  function check(key, label) {
    inputs[key] = el("input", { id: `local-${key}`, type: "checkbox", onchange: edit });
    return guided(key, el("div", { class: "local-check" }, el("label", { class: "check", for: inputs[key].id }, inputs[key], label)));
  }
  for (const [key, [name, min, max]] of Object.entries(LIMITS)) {
    entry(key, name, null,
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
  const source = el("select", { class: "select", id: "local-runtime_id", onchange() {
    runtimeId = source.value;
    const existing = selectedRuntime();
    if (existing) {
      if (inputs.engine.value !== existing.engine) changeEngine(existing.engine);
      inputs.auto_update.checked = false;
    }
    edit();
  } });
  fields.runtime_id = field("Runtime source", source);
  const sourceField = guided("runtime_id", fields.runtime_id.node, source);
  const sourceNote = note();
  const localFiles = note();
  const release = button("unpin", "Use repository instead", () => {
    releaseFiles();
    inputs.revision.value = "";
    edit();
    changes.say("Local files deselected. Starting may download model files.");
  });
  const fileStatus = el("div", { class: "toolbar" }, localFiles, release);
  inputs.accelerator = el("select", { class: "select", id: "local-accelerator", onchange: edit }, Object.entries(ACCELERATORS).map(([id, text]) => option(id, text)));
  const accelerator = guided("accelerator", field("Accelerator", inputs.accelerator).node);
  const runtime = el("div", { class: "local-stack" }, row(guided("engine", fields.engine.node), sourceField), sourceNote);
  const repository = entry("repository", "Hugging Face repository", null, { placeholder: "owner/model" });
  const alias = entry("alias", "Model alias", "After local/ in Chat and the API. Use lowercase letters, digits and hyphens.");
  const budget = note();
  const route = el("span", { class: "mono small" });
  const vision = check("vision", "Allow pictures");
  const autoUpdate = check("auto_update", "Update the runtime on launch (at most weekly)");
  const automation = el("div", { class: "local-stack" }, check("autostart", "Start when Neura starts"), autoUpdate);
  const quants = el("datalist", { id: "local-quants" });
  inputs.projector = el("select", { class: "select", id: "local-projector", onchange: edit },
    PROJECTORS.map((id) => option(id, id === "auto" ? "Auto" : id.toUpperCase())));
  fields.projector = field("Vision projector precision", inputs.projector);
  const gguf = el("div", { class: "local-stack" }, row(entry("quant", "GGUF quantization", null, { list: quants.id }), fields.gpu_layers.node), quants,
    entry("model_file", "Exact GGUF file", null), guided("projector", fields.projector.node));
  function fold(name, ...items) {
    return el("details", { class: "local-fold" }, el("summary", { text: name }), el("div", { class: "local-stack" }, items));
  }
  const sampling = fold("Sampling", row(fields.temperature.node, fields.top_p.node), fields.concurrency.node);
  const files = fold("Files & offload", entry("revision", "Repository revision", null), gguf);
  const managedTimes = row(...MANAGED_TIMERS.map((key) => fields[key].node));
  const times = fold("Timeouts", row(fields.timeout.node, fields.queue_timeout.node, fields.prompt_timeout.node,
    fields.first_token_timeout.node, fields.idle_timeout.node), managedTimes);
  const engineOptions = fold("Runtime options", accelerator, options.tuning);
  const override = el("div", {}, check("memory_override", "Override memory checks"), note("Risk of freezing the host. Disk and compatibility checks still apply."));
  const safety = fold("Advanced safety", check("tools", "Allow tool calls (the client executes them)"),
    check("structured", "Allow structured JSON output"), automation, override);
  const lengths = fold("Conversation & reply length", options.length, row(fields.context.node, fields.max_tokens.node), options.hint);
  const advanced = el("div", { class: "local-advanced" }, lengths, sampling, files, times, engineOptions, safety);
  const recommendationBox = el("div", { class: "local-advice small" });
  const tuning = el("div", { class: "local-stack" }, alias, route, options.profiles, vision, advanced);
  const save = button("save", "Save changes", () => submit("save"), true);
  const discard = button("discard", "Discard changes", () => { restore(); edit(); });
  const feedback = el("span", { class: "inline-note" });
  const preview = button("plan", "Preview plan", () => submit("plan"));
  const footer = el("div", { class: "toolbar local-footer" }, preview, save, discard, feedback);
  const setup = el("section", { class: "card local-stack local-setup" },
    el("div", { class: "toolbar" }, el("h3", { text: "Quick setup" }), el("span", { class: "spacer" }),
      el("div", { class: "segmented", role: "group", "aria-label": "Local server mode" }, modes)),
    help, loaded.node, recommendationBox, external, el("div", { class: "toolbar" }, choices, inventory), configs.node,
    fileStatus, runtime, repository, budget, tuning, footer, changes.node);
  const planning = createPlan(applySuggestion);
  const content = el("div", { class: "local-layout", hidden: true }, server, setup, hardware, planning.node, lab.node, performance.node);
  panel.append(el("div", { class: "panel-head" }, el("h2", { text: "Local models" }), benchmarks, jump, el("span", { class: "spacer" }), updated, refresh), devices.node, state.node, content);

  const hardwareNow = () => previewHardware || data.hardware;
  const unique = (rows, id) => rows.filter((item) => item.id === id).length === 1;
  const detectedRuntimes = () => installed(hardwareNow()).filter((item) => !perModel() || unique(hardwareNow().runtimes, item.id));
  const selectedRuntime = () => detectedRuntimes().find((item) => item.id === runtimeId);
  const matchesFiles = (config, files) => MODEL_KEYS.every((key) => config[key] === files[key]
    || key === "alias" && perModel() && !config.weights_id && config.preset !== "custom");
  function selectedWeights(config) {
    if (perModel() && !unique(data.inventory ?? [], selectedFiles?.id)) return null;
    return data.inventory?.find((item) => item.id === selectedFiles?.id && item.complete && item.usable && item.settings
      && item.settings.mode === config.mode && item.settings.weights_id === config.weights_id
      && matchesFiles(config, item.settings));
  }

  function loadSettings(config, message, item, trial = false) {
    restore(config);
    if (item) selectedFiles = item;
    choices.open = false;
    edit(null, !trial);
    const missing = selectedFiles && !selectedWeights(config) || runtimeId && (!selectedRuntime()?.usable || selectedRuntime().engine !== config.engine);
    const tuning = Object.entries(config.tuning).map(([key, value]) => `${key.replaceAll("_", " ")}: ${value}`);
    const summary = [`${fmtInt(config.context)} tokens`, ...tuning].join(" · ");
    const review = missing ? "Selected installation unavailable. Check the runtime and files before saving."
      : hasDraft() ? "Preview the plan to check compatibility. Use Save changes separately." : "These settings already match the saved setup.";
    loaded.say(`${message} ${summary}. ${review} Nothing was saved or started.`, missing ? "error" : "note");
    if (trial) lengths.open = true;
    loaded.node.focus({ preventScroll: true });
    setup.scrollIntoView({ block: "start" });
  }

  function switchModel(matches, defaults, item) {
    const one = matches.length === 1;
    const message = one ? "Saved settings loaded into the draft." : matches.length
      ? "Several configurations match. Using defaults. Choose one under Saved model configurations."
      : "New draft with default settings.";
    loadSettings(one ? matches[0] : defaults, message, item);
  }

  async function loadTrial(row) {
    const { id } = row;
    const stamp = data.config_stamp;
    const before = revision;
    const saved = data.settings;
    const current = () => {
      const rows = data.benchmark?.results;
      return pendingTrial === current && before === revision && canSwitch() && !hasDraft()
        && stamp === data.config_stamp && same(saved, data.settings) && data.benchmark?.state !== "unavailable"
        && Array.isArray(rows) && unique(rows, id) && same(row, rows.find((entry) => entry.id === id));
    };
    const invalid = new Error("Review the benchmark and saved settings again.");
    if (pendingTrial || !/^[a-f0-9]{64}$/.test(id) || !/^[a-f0-9]{64}$/.test(stamp)) throw invalid;
    pendingTrial = current;
    try {
      if (!current()) throw invalid;
      const response = await post("/local/benchmark/draft", { id, config_stamp: stamp }, { shouldSend: current });
      if (!current() || response.id !== id || response.config_stamp !== stamp) throw invalid;
      const config = managedConfig(response.settings, data);
      if (!config || config.context !== row.context || config.engine !== row.engine || config.accelerator !== row.accelerator
          || config.revision !== row.revision || !same(config.tuning, row.settings.tuning)
          || ["preset", "model", "quant", "model_file", "vision", "projector", "runtime_id", "weights_id"].some((key) =>
            Object.hasOwn(row.settings, key) && row.settings[key] !== config[key])) throw invalid;
      const source = row.stale ? "Stale benchmark" : "Benchmark";
      loadSettings(config, `${source}: requested settings loaded into the draft, not verified for this setup. Validate again.`, null, true);
    } finally {
      if (pendingTrial === current) pendingTrial = null;
    }
  }

  function useModel(item) {
    if (remote || busy || stale || !watch.active || hasDraft() && !modeOnly()) return;
    const config = item.settings;
    if (!item.complete || !item.usable || !item.id || config?.mode !== "managed" || config.engine === "auto"
        || config.weights_id !== (item.source === "managed" ? "" : item.id)
        || !data.presets.some((entry) => entry.id === config.preset)) return;
    if (perModel()) {
      if (!canSwitch()) return;
      if (!unique(data.inventory, item.id)) {
        loaded.say("Multiple installations share this ID. Detect hardware again before selecting these files.", "error");
        loaded.node.focus();
        return;
      }
      const matches = configs.matches((row) => row.weights_id === config.weights_id && matchesFiles(row, config));
      const next = freshModel(config.preset);
      for (const key of [...MODEL_KEYS, "weights_id"]) next[key] = config[key];
      switchModel(matches, next, item);
      return;
    }
    const next = { ...data.settings, mode: "managed", weights_id: config.weights_id,
      accelerator: "auto", gpu_layers: -1, tuning: {}, memory_override: false, auto_update: false, autostart: false,
      runtime_id: data.settings.engine === config.engine ? runtimeId : "" };
    for (const key of MODEL_KEYS) next[key] = config[key];
    restore(next);
    selectedFiles = item;
    choices.open = false;
    edit();
    changes.say("Local model loaded into the draft. Accelerator and runtime tuning reset to Auto. Review before saving.");
    selection.focus({ preventScroll: true });
    setup.scrollIntoView({ block: "start" });
  }

  let sourceList;
  function showSources(config) {
    const rows = remote ? [] : detectedRuntimes().filter((item) => item.usable);
    const selected = rows.find((item) => item.id === runtimeId && item.engine === config.engine);
    const missing = runtimeId && !selected;
    const choices = [["", "Neura-managed"], ...rows.map((item) => [item.id, runtimeLabel(item, hardwareNow().runtimes)])];
    if (missing) choices.push([runtimeId, "Selected runtime unavailable"]);
    if (!same(sourceList, choices)) {
      sourceList = choices;
      fill(source, choices.map(([id, name]) => option(id, name)));
    }
    if (source.value !== runtimeId) source.value = runtimeId;
    source.title = selected ? runtimeLabel(selected, hardwareNow().runtimes) : "";
    sourceField.hidden = !rows.length && !runtimeId;
    sourceNote.hidden = sourceField.hidden || Boolean(missing);
    setText(sourceNote, selected ? "Existing runtime. Neura will not install or update it. Chat is tested at startup."
      : "To reuse an existing installation, choose it under Runtime source.");
    autoUpdate.hidden = fields.install_timeout.node.hidden = fields.upgrade_timeout.node.hidden = Boolean(runtimeId);
    fields.download_timeout.node.hidden = Boolean(weightsId);
    fileStatus.hidden = !selectedFiles;
    const weights = selectedFiles && selectedWeights(config);
    localFiles.className = weights ? "panel-sub" : "inline-error";
    setText(localFiles, weights ? [fileLocation(weights), weights.repo, weightsId ? "No model download" : "Managed files may download again if missing"].join(" · ")
      : "Selected files unavailable or changed. Choose another model or use the repository instead.");
    return { missing, missingFiles: selectedFiles && !weights };
  }

  function hardwareDetails(hw) {
    setText(device, [hw.gpu, hw.platform === "Darwin" ? "macOS" : hw.platform, hw.arch].filter(Boolean).join(" · "));
    const mts = hw.memory_speed_mts;
    const speed = Number.isInteger(mts) && mts >= 400 && mts <= 16000 && `${mts} MT/s`;
    setText(capacity, [gib(hw.ram_gb, hw.unified ? "unified memory" : "RAM"), speed, !hw.unified && gib(hw.vram_gb, "VRAM"),
      gib(hw.disk_free_gb, "disk free")].filter(Boolean).join(" · ") || "Memory unknown");
    recommendation.hidden = Boolean(hw.recommended) || !hw.reason;
    setText(recommendation, recommendation.hidden ? "" : hw.reason);
    caution.hidden = !hw.caution;
    setText(caution, hw.caution);
    const detected = ["cuda", "metal", "vulkan", "rocm"].filter((id) => hw[`${id}_available`]).map((id) => ACCELERATORS[id]);
    const runtimes = hw.runtimes ?? [];
    const available = [...new Set(runtimes.filter((item) => item.usable).map((item) => item.name || ENGINES[item.engine]))];
    foundRuntimes.hidden = !runtimes.length;
    setText(foundRuntimes, available.length ? "Detected: " + available.join(", ") : "Components found. See detection details for compatibility.");
    const helper = data.assistant;
    assistant.hidden = !["ready", "busy", "starting"].includes(helper?.state) || helper.mode === "external"
      || !runtimes.some((item) => item.source === "assistant" && item.usable);
    setText(assistant, assistant.hidden ? "" : "Turn off the repair assistant in " + ASSISTANCE + " before reusing its runtime for chat.");
    const engines = Object.entries(hw.engine_status ?? {}).map(([id, status]) =>
      ["Neura-managed", ENGINES[id], hw.installed_engines?.[id], status === "not_installed" ? "no private copy" : status.replaceAll("_", " ")].filter(Boolean).join(" "));
    for (const item of runtimes) engines.push([runtimeLabel(item, runtimes), item.usable ? "Detected" : "Unavailable for chat", item.reason].filter(Boolean).join(" · "));
    const gpus = (hw.gpu_devices ?? []).map((gpu) => [gpu.name, gpu.unified ? "shared" : gib(gpu.vram_gb, "VRAM"),
      gpu.runtimes.map((id) => ACCELERATORS[id]).join(", ")].filter(Boolean).join(" · "));
    setText(detection, [hw.os_version, hw.cpu, speed && `Reported memory speed: ${speed} (not measured bandwidth)`,
      gib(hw.ram_available_gb, "available RAM"), !hw.unified && gib(hw.vram_available_gb, "available VRAM"),
      hw.recommended && hw.reason, detected.length && `Detected APIs: ${detected.join(", ")}`, ...gpus, ...engines].filter(Boolean).join("\n"));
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
    lengths.open = true;
    inputs.context.focus();
  }

  function restore(saved = data.settings) {
    previewed = null;
    previewHardware = null;
    runtimeId = saved.runtime_id || "";
    weightsId = saved.weights_id || "";
    selectedFiles = weightsId ? { id: weightsId, settings: saved, source: data.inventory?.find((item) => item.id === weightsId)?.source } : data.inventory?.find((item) => item.source === "managed"
      && saved.mode === "managed" && item.settings && matchesFiles(saved, item.settings));
    choosingModel = false;
    loaded.say("");
    options.setTuning(saved.tuning, perModel());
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
    const ids = {};
    if ("runtime_id" in saved || mode === "managed" && runtimeId) ids.runtime_id = mode === "managed" ? runtimeId : "";
    if ("weights_id" in saved || mode === "managed" && weightsId) ids.weights_id = mode === "managed" ? weightsId : "";
    if (mode === "off") {
      const off = { ...saved, ...ids, mode };
      if (saved.weights_id) Object.assign(off, { model: "", revision: "", model_file: "", quant: "", projector: "auto" });
      if (saved.weights_id || saved.runtime_id) off.autostart = false;
      return off;
    }
    const managed = mode === "managed";
    const config = { ...saved, ...ids, mode, preset: managed ? preset : saved.mode === "external" ? saved.preset : "custom",
      model: (managed ? inputs.repository : inputs.model).value.trim(), vision: inputs.vision.checked };
    if (config.preset === "custom" || managed && (selectedFiles || perModel())) config.alias = inputs.alias.value.trim();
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
      config.quant = gguf || perModel() ? inputs.quant.value.trim() : config.engine === saved.engine ? saved.quant : "";
      config.auto_update = !runtimeId && inputs.auto_update.checked;
      config.autostart = inputs.autostart.checked;
    } else {
      if (!remote) config.url = inputs.url.value.trim();
      config.tuning = {};
      config.revision = config.model_file = "";
      config.projector = "auto";
      if (saved.mode !== "external") {
        config.engine = config.accelerator = "auto";
        config.gpu_layers = -1;
        config.quant = "";
        config.memory_override = config.auto_update = config.autostart = false;
      }
    }
    for (const key of Object.keys(LIMITS)) {
      if (!managed && (key === "gpu_layers" || MANAGED_TIMERS.includes(key))) continue;
      if (key === "gpu_layers" && config.engine !== "llama" && config.engine !== "auto" && !(managed && perModel())) {
        config.gpu_layers = config.engine === saved.engine ? saved.gpu_layers : -1;
        continue;
      }
      if (!perModel() && (runtimeId && ["install_timeout", "upgrade_timeout"].includes(key) || weightsId && key === "download_timeout")) continue;
      config[key] = inputs[key].value === "" ? NaN : Number(inputs[key].value);
    }
    return config;
  }

  function clearDiscovery() {
    discovery.say("");
    found.hidden = true;
    found.replaceChildren();
  }

  function releaseFiles() {
    // A folder label and its fingerprint are not a download location.
    if (selectedFiles && (!selectedFiles.source || selectedFiles.source === "folder")) {
      if (inputs.repository.value === selectedFiles.settings.model) inputs.repository.value = "";
      if (inputs.revision.value === selectedFiles.settings.revision) inputs.revision.value = "";
      if (inputs.model_file.value === selectedFiles.settings.model_file) inputs.model_file.value = "";
    }
    selectedFiles = null;
    weightsId = "";
    inputs.autostart.checked = inputs.memory_override.checked = false;
  }

  function changeEngine(engine) {
    inputs.engine.value = engine;
    inputs.accelerator.value = "auto";
    inputs.memory_override.checked = false;
    if (engine !== "llama") {
      inputs.gpu_layers.value = "-1";
      inputs.model_file.value = inputs.quant.value = "";
      inputs.projector.value = "auto";
    }
  }

  function edit(event, switching = false) {
    choosingModel = switching;
    pendingTrial = null;
    loaded.say("");
    previewed = null;
    previewHardware = null;
    if (event?.target === inputs.url) clearDiscovery();
    if (event?.target === inputs.engine) {
      runtimeId = "";
      changeEngine(inputs.engine.value);
    }
    if ([inputs.repository, inputs.revision, inputs.model_file].includes(event?.target)) inputs.memory_override.checked = false;
    changes.say("");
    if (selectedFiles && mode === "managed") {
      const config = draft();
      if (!matchesFiles(config, selectedFiles.settings)) {
        releaseFiles();
        changes.say("Model changed. Local files deselected. Starting may download model files.");
      }
    }
    sync();
  }

  function validate(config, selected, sources) {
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
      if (sources.missing) errors.runtime_id = "Selected runtime unavailable. Detect again or choose another source.";
      if (sources.missingFiles) errors.weights_id = "Selected files unavailable.";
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
    const { available = [], recommended } = hardwareNow();
    const auto = config.engine === "auto";
    const llama = auto && (config.quant || config.model_file || config.projector !== "auto" || config.gpu_layers !== -1
      || ["vulkan", "rocm", "cpu"].includes(config.accelerator) || /(?:^|[./_-])gguf(?:[./_-]|$)/i.test(config.model));
    fields.projector.node.hidden = !config.vision;
    const proposed = candidate(plan, config) ?? plan?.candidates[0];
    const likely = proposed?.engine || (recommended && (config.model || selected.models[recommended]) ? recommended : "llama");
    gguf.hidden = auto ? !llama && likely !== "llama" : config.engine !== "llama";
    accelerator.hidden = !auto && config.engine !== "llama" && config.accelerator === "auto";
    const advice = proposed ? proposed.eligible ? `Plan: ${ENGINES[proposed.engine]} · ${ACCELERATORS[proposed.accelerator]}` : "Check plan warnings before starting"
      : `Start with ${auto ? "Auto" : ENGINES[config.engine]} and 1 request at a time`;
    const suggested = plan?.suggested;
    const changed = suggested && (suggested.context !== config.context || suggested.concurrency !== config.concurrency);
    setText(recommendationBox, proposed ? [advice, suggested?.context && (changed || proposed.eligible) &&
      `${changed ? "Suggested: " : ""}${suggested.context} context tokens`,
      (changed || proposed.eligible) && suggested?.concurrency && `${suggested.concurrency} concurrent`,
      plan.context?.safe && `Estimated safe size: ${plan.context.safe} tokens`].filter(Boolean).join(" · ")
      : `${advice}. Try 8192 context tokens and 1024 for replies. Preview to check memory.`);
    const engines = auto ? available.filter((id) => (id === "llama" && !gguf.hidden) || (!llama && id === recommended)) : [config.engine];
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
    if (selectedFiles && !proposed) {
      setText(budget, "Preview the plan to check memory and runtime support.");
      return;
    }
    if (proposed) {
      const memory = [gib(proposed.weights_gb, "weights"), gib(proposed.estimated_gb, "estimated memory"), gib(proposed.available_gb, "budget")].filter(Boolean);
      setText(budget, [proposed.repo, memory.join(" · "), !proposed.eligible && proposed.reason].filter(Boolean).join("\n"));
      return;
    }
    const defaults = !config.model && !config.model_file && config.projector === "auto" && preset !== "custom" && (!config.quant || config.quant === selected.quant || gguf.hidden);
    const weights = defaults && engines.includes("llama") && selected.size_gb
      ? `GGUF ${selected.quant}: ${selected.size_gb} GB of weights${config.vision && selected.projector_gb ? ` + ${selected.projector_gb} GB for pictures` : ""}.` : "";
    setText(budget, defaults && estimates.length ? [...estimates, weights].filter(Boolean).join("\n")
      : config.model ? `Repository: ${config.model}` : "Check runtime support and memory before downloading.");
  }

  function sync(refreshLab = false) {
    if (!data) return;
    const config = draft();
    const dirty = !same(config, data.settings);
    const choosing = modeOnly(config);
    const blockLab = stale ? null : choosing ? "choosing" : busy || dirty;
    if (refreshLab || labBlocked !== blockLab) {
      labBlocked = blockLab;
      lab.update(stale ? null : data);
      benchmarks.hidden = stale;
      const state = !stale && data.benchmark?.state;
      setText(benchmarks, state === "running" ? "Benchmarks · Running" : state === "cancelling" ? "Benchmarks · Cancelling" : "Benchmarks");
    }
    const managed = mode === "managed";
    const off = mode === "off";
    content.classList.toggle("local-off", off);
    modes.forEach((item) => item.setAttribute("aria-pressed", String(item.id === `local-${mode}`)));
    external.hidden = remote || mode !== "external";
    choices.hidden = !external.hidden;
    inventory.hidden = remote || stale || !external.hidden || !Array.isArray(data.inventory);
    setText(inventory, dirty && !choosing ? "View model inventory" : "Use a local model");
    recommendationBox.hidden = !external.hidden;
    if (!managed) setText(recommendationBox, data.hardware.recommended ? `Recommended: Auto (${ENGINES[data.hardware.recommended]} preferred). Start with 8192 tokens and one request at a time.` : "Preview a model to check hardware requirements.");
    setText(help, remote && !managed ? "Choose a managed model for this device. External servers can only be configured on their own proxy."
      : managed ? "Preview checks the host. Saving does not install or download anything."
      : off && dirty ? "Save to turn local chat off. Managed servers stop; external servers keep running."
      : off ? "Connect to an OpenAI-compatible server or pick a model below for Managed setup. Nothing downloads until you start it."
        : "Use an OpenAI-compatible server you already run. Saving does not start or stop that server.");
    picker.show(data.presets.map((p) => ({ value: p.id, label: p.name, hints: p.description })), managed ? preset : null);
    runtime.hidden = budget.hidden = automation.hidden = preview.hidden = files.hidden = !managed;
    repository.hidden = !managed || Boolean(selectedFiles);
    const mount = preset === "custom" ? setup : files.querySelector(".local-stack");
    if (repository.parentNode !== mount) mount.insertBefore(repository, mount === setup ? budget : mount.firstChild);
    managedTimes.hidden = engineOptions.hidden = override.hidden = !managed;
    fileStatus.hidden = true;
    tuning.hidden = off || remote && !managed;
    alias.hidden = config.preset !== "custom";
    setText(route, `Model ID: local/${config.preset === "custom" ? config.alias : config.preset}`);
    const selected = data.presets.find(({ id }) => id === preset);
    const plan = managed ? previewed ?? (dirty ? null : data.plan) : null;
    setText(selection, managed ? `Model: ${selected.name}` : "Choose a model");
    if (managed) modelDetails(config, selected, plan);
    const sources = managed && showSources(config);
    const errors = validate(config, selected, sources);
    const invalidOptions = options.show(config, data, plan);
    if (invalidOptions) errors.push("tuning");
    for (const sync of guides) sync();
    for (const key of errors) {
      const section = key === "tuning" ? engineOptions : inputs[key]?.closest("details");
      if (section) section.open = true;
    }
    const choice = candidate(plan, config);
    const pinned = Boolean(managed && (selectedFiles || runtimeId));
    const ineligible = Boolean(plan && !choice || pinned && (!plan || sources.missing || sources.missingFiles));
    planning.show(plan, dirty, ineligible, config);
    planning.node.inert = busy || stale;
    setText(start, !config.runtime_id && launchAction(choice) || "Start server");
    const restricted = stopOnly(remote, data.settings);
    const blocked = occupied();
    configs.update(perModel() ? data : null, managed && perModel(), blocked || data.state === "starting" || dirty && !choosing);
    const running = data.state === "ready" || data.state === "starting";
    actions.hidden = data.settings.mode !== "managed";
    start.hidden = running;
    stop.hidden = !running && data.state !== "error";
    stop.disabled = blocked;
    update.hidden = Boolean(config.runtime_id || data.settings.runtime_id) || data.state === "starting" || (!running && Boolean(launchAction(choice)));
    start.disabled = restricted || blocked || dirty || ineligible || errors.length > 0;
    update.disabled = update.hidden || start.disabled;
    fallback.hidden = alternative.hidden = !data.fallback || pinned || !!data.settings.runtime_id || !!data.settings.weights_id;
    fallback.disabled = fallback.hidden || blocked || dirty || !fallbackOffer(data.fallback);
    find.disabled = remote || stale || busy || errors.includes("url");
    preview.disabled = restricted || stale || busy || errors.length > 0;
    save.disabled = restricted || blocked || !dirty || errors.length > 0 || Boolean(plan && (config.autostart || pinned) && ineligible);
    discard.disabled = busy || !dirty;
    footer.hidden = off && !dirty;
    setText(feedback, stale ? "Refresh status before saving." : restricted ? "Change this selection on the host computer."
      : errors.length ? "Check the highlighted fields."
      : plan && pinned && ineligible ? "Resolve the plan warnings before saving this selection."
      : plan && config.autostart && ineligible ? "Turn off automatic start or resolve the plan warnings."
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
    if (perModel() && ["host", "device", "host_id", "device_id"].some((key) => !same(data[key], snapshot[key]))) {
      throw new Error("The setup device changed. Reload to review its settings.");
    }
    const changed = data && !same(settings, data.settings);
    const keep = changed && !saved && !same(draft(), data.settings);
    data = snapshot;
    if (keep) changes.say("Settings changed elsewhere. Review before saving or discard to see the latest settings.", "error");
    else if (saved || content.hidden || changed) restore();
    if (changed || same(draft(), settings) || previewHardware && !same(previewHardware.runtimes, hw.runtimes)) previewed = previewHardware = null;
    const off = phase === "off";
    const error = phase === "error";
    const verified = snapshot.verified && phase === "ready";
    setBadge(status, phase === "ready" && !verified ? "Unverified" : STATES[phase], error ? "bad" : verified ? "ok" : phase === "starting" ? "accent" : "unknown");
    current.hidden = off;
    setText(current, off ? "" : model_id);
    const runtime = settings.mode === "external" ? `${settings.model} · External hardware unknown` : [ENGINES[engine], version,
      verified ? `${ACCELERATORS[snapshot.accelerator] || "Accelerator unverified"} · Inference verified` : "Unverified"].filter(Boolean).join(" · ");
    setText(activity, withTarget(off ? "Local chat is off. Qwen stays available independently." : `${runtime} · ${active} active`));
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
    const notice = progress.update(snapshot);
    const needsAdvice = !errors.length || (snapshot.error_code === "local_accelerator_unverified"
      && !errors.some((entry) => entry.code === snapshot.error_code));
    setText(message, error ? [notice, needsAdvice && FIX[snapshot.error_code]].filter(Boolean).join(" ")
      : notice || (phase === "stopped" ? candidate(snapshot.plan, settings) ? "Start the server to make this model available." : "Review the server plan before starting." : ""));
    message.hidden = !message.textContent;
    hardwareDetails(hw);
    chat.hidden = remote || !verified && phase !== "external";
    devices.update(snapshot);
    actual.update(snapshot);
    performance.update(snapshot.samples, off ? "" : model_id);
    performance.node.hidden = off && !snapshot.samples?.length;
    jump.hidden = !snapshot.samples?.length;
    server.hidden = content.hidden = stale = false;
    state.hide();
    setText(updated, `Updated ${fmtTime(new Date())}`);
    sync(true);
    if (pendingTrial && !pendingTrial()) pendingTrial = null;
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
      pendingTrial = null;
      server.hidden = stale = true;
      if (!remote) devices.update(null);
      state.error(error.status === 404 ? "Update the proxy to use Local models." : error.message, () => watch.now());
      sync();
    }
  }

  async function submit(action) {
    const control = { save, check: find, start, stop, update, plan: preview, fallback }[action];
    if (busy || control.disabled || !watch.active) return;
    const config = draft();
    const saved = data.settings;
    const configStamp = data.config_stamp;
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
        previewHardware = response.hardware;
        hardwareDetails(response.hardware);
        told.say("");
        const invalid = sync();
        if (action === "plan" || invalid || ((config.autostart || runtimeId || selectedFiles) && !candidate(previewed, config))) {
          focus = planning.heading;
          return;
        }
      }
      if (!stillHere()) return;
      const proposed = action === "fallback" ? fallbackOffer(data.fallback) : null;
      if (action === "fallback" && !proposed) return;
      const review = () => {
        const runtime = config.runtime_id && selectedRuntime();
        return question(action, config, data.state === "ready" || data.state === "starting", previewed || data.plan, proposed,
          runtime && runtimeLabel(runtime, hardwareNow().runtimes), config.weights_id && selectedWeights(config));
      };
      const prompt = review();
      const phase = data.state;
      if (prompt) {
        asking = true;
        const approved = await ask(prompt[0], withTarget(prompt[1]), prompt[2]);
        asking = false;
        if (!approved || !stillHere()) return;
        if (proposed && !same(proposed, fallbackOffer(data.fallback))) throw new Error("The alternative changed. Review it again before starting.");
        if (stale || data.config_stamp !== configStamp || data.state !== phase || data.active || data.queued || data.benchmark?.busy
            || config.runtime_id && !selectedRuntime()?.usable || config.mode === "managed" && selectedFiles && !selectedWeights(config)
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
      if (configStamp !== undefined && ["save", "start", "update"].includes(action)) body.config_stamp = configStamp;
      const snapshot = await post(action === "save" ? "/local" : `/local/${action}`, body,
        { timeout: action === "check" ? 60000 : CONTROL_TIMEOUT, shouldSend: () => revision === sending });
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

  const watch = poller(load, () => data?.state === "starting" || data?.state === "stopping"
    || ["running", "cancelling"].includes(data?.benchmark?.state) && !stale ? 1500 : 5000);
  function show() {
    devices.start();
    watch.start();
  }
  function hide() {
    watch.stop();
    devices.stop();
    revision++;
    stale = true;
    previewed = previewHardware = null;
    sync();
  }
  return { show, hide, unsaved: () => (busy || hasDraft()) && "changes in Local models" };
}
