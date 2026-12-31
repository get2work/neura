// Only the local dashboard supplies managed configurations. A selection never saves or starts a model.
import { field } from "./dialog.js";
import { el, fill, fmtInt, setText } from "./dom.js";
import { same } from "./local_options.js";

const manual = { autostart: false, auto_update: false, memory_override: false };
const identity = ["preset", "model", "engine", "accelerator", "quant", "revision", "model_file", "vision", "projector", "weights_id", "runtime_id"];

export function freshModel(preset) {
  return { ...manual, mode: "managed", preset, model: "", alias: "custom", engine: "auto", accelerator: "auto",
    profile: "auto", context: 8192, max_tokens: 1024, temperature: 0.7, top_p: 0.95, concurrency: 1,
    tools: true, structured: false, gpu_layers: -1, tuning: {}, vision: false, projector: "auto", quant: "",
    model_file: "", revision: "", weights_id: "", runtime_id: "", timeout: 14400, queue_timeout: 0,
    prompt_timeout: 3600, first_token_timeout: 3600, idle_timeout: 300, download_timeout: 21600,
    install_timeout: 1800, startup_timeout: 120, load_timeout: 900, upgrade_timeout: 1800 };
}

export function managedConfig(config, data) {
  if (config?.mode !== "managed" || !data.presets.some(({ id }) => id === config.preset)
      || !config.tuning || Array.isArray(config.tuning) || Object.keys(data.settings).some((key) =>
        key !== "url" && typeof data.settings[key] !== typeof config[key])) return null;
  return { ...config, ...manual, url: data.settings.url };
}

function sameModel(a, b) {
  return (a.preset !== "custom" || a.alias === b.alias) && identity.every((key) => a[key] === b[key]);
}

function label(config, presets) {
  const { preset, alias, model, engine, quant, vision, projector, weights_id, runtime_id, context } = config;
  const name = preset === "custom" ? `local/${alias}` : presets.find(({ id }) => id === preset).name;
  return [name, model, engine === "llama" ? "llama.cpp" : engine, `Accelerator: ${config.accelerator}`, quant,
    vision && `Vision: ${projector}`, `${fmtInt(context)} tokens`, config.model_file,
    config.revision && `Pinned revision: ${config.revision}`, weights_id && `Files: ${weights_id}`,
    runtime_id && `Runtime: ${runtime_id}`].filter(Boolean).join(" · ");
}

export function createModelSettings(onLoad) {
  let rows = [];
  const picker = el("select", { id: "local-model-config", class: "select", onchange: sync },
    el("option", { value: "", text: "No saved settings" }));
  const load = el("button", { id: "local-load-settings", class: "btn", type: "button", text: "Load settings", onclick() {
    if (!node.hidden && !load.disabled && selected()) onLoad(selected());
  } });
  const hint = el("p", { class: "panel-sub" });
  const node = el("div", { class: "local-configs", hidden: true }, el("div", { class: "toolbar" },
    field("Saved model configurations", picker).node, load), hint);
  const selected = () => picker.value && rows[Number(picker.value)];

  function sync() {
    load.disabled = picker.disabled || !selected();
    setText(hint, !rows.length ? "Save a managed model to keep its settings here."
      : picker.disabled ? "Save or discard edits and wait for the server to be idle before loading settings."
        : selected() ? picker.options[Number(picker.value) + 1].textContent : "Last saved settings per model. Load into Quick setup to review before saving.");
  }

  function update(data, visible, blocked) {
    node.hidden = !visible;
    const next = [];
    for (const row of data?.model_configs ?? []) {
      const config = managedConfig(row, data);
      if (config && !next.some((other) => sameModel(other, config))) next.push(config);
    }
    if (!same(rows, next)) {
      const previous = selected();
      rows = next;
      const index = previous ? rows.findIndex((entry) => same(entry, previous)) : -1;
      fill(picker, el("option", { value: "", text: rows.length ? "Choose a saved model" : "No saved settings" }),
        rows.map((item, index) => el("option", { value: String(index), text: label(item, data.presets) })));
      picker.value = index < 0 ? "" : String(index);
    }
    picker.disabled = node.hidden || !rows.length || blocked;
    sync();
  }
  return { node, update, matches: (predicate) => rows.filter(predicate) };
}
