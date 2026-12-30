// A selection is committed only after the user agrees to start over. Never silently replace a missing model.
import { el, fill, setText } from "./dom.js";
import { openDialog } from "./dialog.js";
import { isLocal } from "./provider_data.js";

const MODEL_KEY = "qwen-proxy.chat.model";
const PREFERRED = ["qwen3-max", "qwen3-coder-plus"];

export function routeOf(id) {
  if (isLocal(id)) return "local";
  if (/^(?:qwen\/)?code\//i.test(id)) return "code";
  return id.includes("@") ? "project" : "web";
}

function groups(models) {
  const labels = new Map();
  for (const id of models) {
    const route = routeOf(id);
    const name = route === "local" ? "Local inference" : route === "code" ? "Qwen Code (weekly Agent limit)"
      : route === "project" ? `Project ${id.split("@")[1]}` : "Web chat (chat limit)";
    if (!labels.has(name)) labels.set(name, []);
    labels.get(name).push(el("option", { value: id, text: id }));
  }
  return [...labels].map(([label, options]) => el("optgroup", { label }, options));
}

export function chatRoutes({ auth, kept, clear, changed }) {
  let saved = "";
  try { saved = localStorage.getItem(MODEL_KEY) || ""; } catch { /* storage refused */ }
  let local = isLocal(saved);
  const picks = new Map([[local, saved]]);
  const cards = new Map();
  let models = [];
  let busy = false;
  let refresh = false;
  let generation = 0;
  const provider = el("select", { class: "select", id: "chat-provider", "aria-label": "Chat provider",
    onchange: () => choose(provider.value === "local") },
    el("option", { value: "qwen", text: "Qwen" }), el("option", { value: "local", text: "Local" }));
  const picker = el("select", { class: "select model-select", id: "chat-model", "aria-label": "Model", disabled: true,
    onchange: () => choose(local, picker.value) });
  const note = el("span", { class: "inline-note", role: "status" });
  const retry = el("button", { class: "btn btn-sm", type: "button", text: "Try again", hidden: true, onclick: load });
  const manage = el("a", { class: "btn-link", href: "#local", text: "Local settings" });
  const status = el("div", { class: "toolbar chat-catalog", hidden: true }, note, retry, manage);

  function sync() {
    provider.value = local ? "local" : "qwen";
    picker.disabled = busy || !models.length;
    picker.value = models.includes(saved) ? saved : "";
    changed();
  }

  function select(id) {
    saved = id;
    picks.set(local, saved);
    try { localStorage.setItem(MODEL_KEY, id); } catch { /* keep it in this page */ }
    report("");
    sync();
  }

  function choose(next, id = "") {
    const switching = next !== local;
    provider.value = local ? "local" : "qwen";
    picker.value = models.includes(saved) ? saved : "";
    if (busy || (!switching && (id === saved || !models.includes(id)))) return;
    const chosenAt = generation;
    function commit() {
      if (busy || chosenAt !== generation) return;
      clear();
      if (!switching) return select(id);
      local = next;
      saved = picks.get(local) || "";
      load();
    }
    if (!kept()) return commit();
    openDialog("Start a new chat?", ({ close }) => {
      const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: close });
      const ok = el("button", { class: "btn btn-primary", type: "button", text: "Start new chat", onclick() {
        close();
        commit();
      } });
      return { body: [el("p", { text: `Switch to ${id || (next ? "Local" : "Qwen")}?` }),
        el("p", { text: "Changing provider, model or project clears this conversation, draft and attachments. Nothing is sent." })],
        actions: [cancel, ok], focus: cancel };
    });
  }

  function report(text, error = false) {
    note.className = error ? "inline-error" : "inline-note";
    setText(note, text);
    status.hidden = !text;
    retry.hidden = !error;
    manage.hidden = !local || !error;
  }

  function invalidate(text) {
    generation++;
    cards.clear();
    models = [];
    fill(picker);
    report(text);
    sync();
  }

  async function load() {
    if (busy) {
      refresh = true;
      return;
    }
    invalidate(local ? "Loading local models" : "Loading Qwen models");
    const read = generation;
    try {
      const response = await fetch(local ? "/v1/models?provider=local" : "/v1/models", {
        headers: { Accept: "application/json", ...(!local && auth()) }, cache: "no-store",
        credentials: local ? "omit" : "same-origin", referrerPolicy: "no-referrer", redirect: "error",
      });
      const info = await response.json().catch(() => null);
      if (read !== generation) return;
      if (!response.ok) throw new Error(info?.error?.message ?? `HTTP ${response.status}`);
      for (const item of info?.data ?? []) {
        const id = item?.id;
        if (!id || typeof id !== "string") continue;
        if (local) {
          if (item.owned_by !== "local" || !/^local\/[a-z0-9]+(?:[-.][a-z0-9]+)*$/.test(id)) continue;
        } else if (isLocal(id) || item.owned_by === "local") continue;
        cards.set(id, item);
      }
      models = [...cards.keys()].filter((id) => !id.startsWith("qwen/") || !cards.has(id.slice(5)));
      fill(picker, groups(models));
      if (saved && !models.includes(saved)) {
        picker.prepend(el("option", { value: "", text: `${saved} (unavailable)`, disabled: true }));
        report(local ? "This local model is unavailable. Check Local settings or choose another model."
          : "This model is unavailable. Choose another model or refresh the list.", true);
        sync();
        return;
      }
      if (!models.length) throw new Error(local ? "No local model is available. Set up or start one in Local settings." : "No Qwen models are available.");
      if (!saved && local && kept()) {
        picker.prepend(el("option", { value: "", text: "Choose a model", disabled: true }));
        report("Choose a model before sending.");
        sync();
        return;
      }
      select(saved || PREFERRED.find((id) => models.includes(id)) || models[0]);
      return true;
    } catch (error) {
      if (read !== generation) return;
      report(error.message === "Failed to fetch" ? "qwen-proxy is not responding" : error.message, true);
    }
  }

  return {
    provider, picker, status, load, invalidate, models: () => models,
    local: () => local, card: () => cards.get(saved),
    ready: () => models.includes(saved) && saved === picker.value && provider.value === (local ? "local" : "qwen"),
    focus: () => (picker.disabled ? retry : picker).focus(),
    setBusy(value) {
      provider.disabled = busy = value;
      picker.disabled = value || !models.length;
      if (!value && refresh) {
        refresh = false;
        load();
      }
    },
    alternative: select,
  };
}
