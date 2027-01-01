// A selection is committed only after the user agrees to start over. Never silently replace a missing model.
import { el, fill, poller, setText } from "./dom.js";
import { openDialog } from "./dialog.js";
import { bindings, bound, eligible, idOK, label } from "./local_devices.js";
import { peerID } from "./pairing.js";
import { isFreebuff, isLocal } from "./provider_data.js";

const MODEL_KEY = "qwen-proxy.chat.model";
const CHOOSE_LOCAL = "local/"; // Remember Local, never consent to a remote destination.
const PREFERRED = ["qwen3-max", "qwen3-coder-plus"];
const HERE = label({ id: "here" });
const destination = (peer) => peer ? `Remote · ${label(peer)}` : HERE;

export function routeOf(id) {
  if (isLocal(id)) return "local";
  if (/^(?:qwen\/)?code\//i.test(id)) return "code";
  return id.includes("@") ? "project" : "web";
}

function localText(id, peer, devices) {
  if (!peer) return `here · ${id}`;
  const short = peerID(peer.id);
  if (short === peer.id) return `${peer.id} · ${id}`;
  if (!peer.name || peer.name === peer.id) return `${id} · ${short}`;
  const duplicate = devices.some((other) => other.id !== peer.id && other.name === peer.name);
  return `${id} · ${peer.name}${duplicate ? ` (${short})` : ""}`;
}

function groups(models, cards, devices) {
  const labels = new Map();
  for (const key of models) {
    const { id, peer } = cards.get(key);
    const route = routeOf(id);
    const name = route === "local" ? destination(peer) : route === "code" ? "Qwen Code (weekly Agent limit)"
      : route === "project" ? `Project ${id.split("@")[1]}` : "Web chat (chat limit)";
    if (!labels.has(name)) labels.set(name, []);
    const text = route === "local" ? localText(id, peer, devices) : id;
    labels.get(name).push(el("option", { value: key, text }));
  }
  return [...labels].map(([label, options]) => el("optgroup", { label }, options));
}

function remoteModels({ devices }) {
  const cards = new Map();
  const ids = new Set(["here", "local", "auto", "self"]);
  if (!Array.isArray(devices)) return cards;
  for (const row of devices) {
    if (!idOK(row?.id) || ids.has(row.id)) return new Map();
    ids.add(row.id);
    if (!bound(row) || !eligible(row) || row.snapshot.benchmark?.busy) continue;
    const { model_id: id, settings } = row.snapshot;
    const peer = { id: row.id, name: row.name, address: row.address, binding: row.binding };
    // The same id and model can come back pointing to a different machine.
    const key = `${id}|${peer.id}|${peer.binding}|${label(peer)}`;
    cards.set(key, { id, peer, context_length: settings.context, max_output_tokens: settings.max_tokens,
      capabilities: { vision: settings.vision === true, stream: true } });
  }
  return cards;
}

function hostModels({ data }) {
  const cards = new Map();
  for (const item of data ?? []) {
    const id = item?.id;
    if (item?.owned_by !== "local" || typeof id !== "string" || !/^local\/[a-z0-9]+(?:[-.][a-z0-9]+)*$/.test(id)) continue;
    const { capabilities, context_length, max_output_tokens } = item;
    cards.set(id, { id, capabilities, context_length, max_output_tokens });
  }
  return cards;
}

export function chatRoutes({ auth, kept, clear, changed }) {
  let saved = "";
  try { saved = localStorage.getItem(MODEL_KEY) || ""; } catch { /* storage refused */ }
  let local = isLocal(saved);
  if (local && saved.includes("|")) saved = CHOOSE_LOCAL;
  const picks = new Map([[local, saved]]);
  let cards = new Map();
  let models = [];
  let remote = null;
  let busy = false;
  let refresh = false;
  let generation = 0;
  const watches = [];
  const provider = el("select", { class: "select", id: "chat-provider", "aria-label": "Chat provider",
    onchange: () => choose(provider.value === "local") },
    el("option", { value: "qwen", text: "Qwen" }), el("option", { value: "local", text: "Local" }));
  const picker = el("select", { class: "select model-select", id: "chat-model", "aria-label": "Model", disabled: true, autocomplete: "off",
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

  function select(key) {
    saved = key;
    remote = local && cards.get(key)?.peer ? cards.get(key) : null;
    const remember = remote ? CHOOSE_LOCAL : key;
    picks.set(local, remember);
    try { localStorage.setItem(MODEL_KEY, remember); } catch { /* keep it in this page */ }
    if (picker.options[0]?.disabled) picker.options[0].remove();
    report("");
    sync();
  }

  function choose(next, key = "") {
    const switching = next !== local;
    provider.value = local ? "local" : "qwen";
    picker.value = models.includes(saved) ? saved : "";
    if (busy || (!switching && (key === saved || !models.includes(key)))) return;
    const chosenAt = generation;
    function commit() {
      if (busy || chosenAt !== generation || (!switching && !models.includes(key))) return;
      clear();
      if (!switching) return select(key);
      local = next;
      remote = null;
      saved = picks.get(local) || "";
      load();
    }
    if (!kept()) return commit();
    const target = cards.get(key);
    const name = switching ? (next ? "Local" : "Qwen") : !local ? key
      : `${target.id} on ${destination(target.peer)}`;
    openDialog("Start a new chat?", ({ close }) => {
      const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: close });
      const ok = el("button", { class: "btn btn-primary", type: "button", text: "Start new chat", onclick() {
        close();
        commit();
      } });
      return { body: [el("p", { class: "mono", text: `Switch to ${name}?` }),
        el("p", { text: "Changing provider, device, model or project clears this conversation, draft and attachments. Nothing is sent." })],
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

  function hide() {
    generation++;
    refresh = false;
    for (const watch of watches.splice(0)) watch.stop();
  }

  function invalidate(text) {
    hide();
    cards.clear();
    models = [];
    fill(picker);
    report(text);
    sync();
  }

  // Independent reads: a slow or unavailable peer must not hold up sending on this proxy (or vice versa).
  function loadLocal() {
    const read = generation;
    let here, peers;
    let previous;
    function draw() {
      const state = JSON.stringify([here && [...here], peers && [...peers]]);
      if (state === previous) return;
      previous = state;
      cards = new Map([...(here ?? []), ...(peers ?? [])]);
      models = [...cards.keys()];
      const devices = [...(peers?.values() ?? [])].map((card) => card.peer);
      if (remote && !cards.has(saved)) devices.push(remote.peer);
      fill(picker, groups(models, cards, devices));
      if (!saved && here?.size && !kept()) return select(here.keys().next().value);
      if (cards.has(saved)) report("");
      else if (saved && saved !== CHOOSE_LOCAL) {
        const checking = remote ? !peers : !here;
        const name = localText(remote?.id ?? saved, remote?.peer, devices);
        picker.prepend(el("option", { value: "", text: `${name} (${checking ? "checking" : "unavailable"})`, disabled: true }));
        report(checking ? "Checking local model…" : `${destination(remote?.peer)}: model unavailable. Check Local settings or choose another model.`, !checking);
      } else if (models.length) {
        picker.prepend(el("option", { value: "", text: "Choose a device and model", disabled: true }));
        report("Choose a device and model before sending.");
      } else if (!here || !peers) report("Loading local models");
      else report("No local model is available. Set up or start one in Local settings.", true);
      sync();
    }

    function watch(url, parse, update) {
      let pending, controller;
      async function check() {
        controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 30000);
        let result;
        try {
          const response = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store", credentials: "omit",
            referrerPolicy: "no-referrer", redirect: "error", signal: controller.signal });
          if (response.ok) result = parse(await response.json());
        } catch {
          // No stale choices after a failed refresh.
        } finally {
          clearTimeout(timeout);
        }
        if (read !== generation) return;
        update(result ?? new Map());
        draw();
      }
      const timer = poller(() => pending = check(), 15000);
      watches.push({ stop() { timer.stop(); controller?.abort(); } });
      timer.start();
      return pending;
    }
    const host = watch("/v1/models?provider=local", hostModels, (result) => { here = result; });
    watch("/ui/api/local/devices", remoteModels, (result) => { peers = result; });
    return host;
  }

  async function load() {
    if (busy) {
      refresh = true;
      return;
    }
    invalidate(local ? "Loading local models" : "Loading Qwen models");
    if (local) return loadLocal();
    const read = generation;
    try {
      const response = await fetch("/v1/models", {
        headers: { Accept: "application/json", ...auth() }, cache: "no-store",
        credentials: "same-origin", referrerPolicy: "no-referrer", redirect: "error",
      });
      const info = await response.json().catch(() => null);
      if (read !== generation) return;
      if (!response.ok) throw new Error(info?.error?.message ?? `HTTP ${response.status}`);
      for (const item of info?.data ?? []) {
        const id = item?.id;
        // This tab speaks of Qwen's limits, captchas and files, none of which hold for Freebuff.
        if (!id || typeof id !== "string" || isLocal(id) || isFreebuff(id) || item.owned_by === "local") continue;
        cards.set(id, item);
      }
      models = [...cards.keys()].filter((id) => !id.startsWith("qwen/") || !cards.has(id.slice(5)));
      fill(picker, groups(models, cards));
      if (saved && !models.includes(saved)) {
        picker.prepend(el("option", { value: "", text: `${saved} (unavailable)`, disabled: true }));
        report("This model is unavailable. Choose another model or refresh the list.", true);
        sync();
        return;
      }
      if (!models.length) throw new Error("No Qwen models are available.");
      select(saved || PREFERRED.find((id) => models.includes(id)) || models[0]);
      return true;
    } catch (error) {
      if (read !== generation) return;
      report(error.message === "Failed to fetch" ? "Neura is not responding" : error.message, true);
    }
  }

  return {
    provider, picker, status, load, hide, invalidate, models: () => models,
    local: () => local, card: () => cards.get(saved),
    destination: () => destination(remote?.peer),
    headers: () => remote ? { "X-Local-Device": remote.peer.id, ...bindings([remote.peer]) } : {},
    ready: () => (!local || watches.length > 0) && models.includes(saved) && saved === picker.value && provider.value === (local ? "local" : "qwen"),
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
