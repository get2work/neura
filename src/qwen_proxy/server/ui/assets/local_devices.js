// Only the management target persists across reloads. Chat permissions last for one prompt.
import { ask } from "./asking.js";
import { deviceGraphs } from "./device_graphs.js";
import { field } from "./dialog.js";
import { el, fill, fmtBytes, fmtInt, poller, setText } from "./dom.js";
import { createPairing, peerID } from "./pairing.js";

const KEY = "qwen-proxy.local-device";
const HERE = "here";
const ROUTES = {
  auto: "Balanced", generation: "Generation speed", quality: "Quality", context: "Long context",
  latency: "Low latency", throughput: "Throughput", power: "Power efficiency",
};
export const idOK = (id) => typeof id === "string" && id.length <= 64 && /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(id);
const join = (...items) => items.filter(Boolean).join(" · ");
const units = (n, unit) => Number.isFinite(n) ? `${fmtInt(n)} ${unit}` : "";
export const label = ({ id, name, address }) => id === HERE ? "This proxy (here)" : join(`${name || peerID(id)} (${peerID(id)})`, address);
export const bound = (row) => row.id === HERE || (typeof row.binding === "string" && /^[0-9a-f]{64}$/.test(row.binding));
export const stopOnly = (remote, settings) => remote && Boolean(settings?.runtime_id || settings?.weights_id);
const canManage = (row) => row?.allow_management === true && bound(row);
const sameHost = (row, other) => row.id === other?.id && row.binding === other.binding && label(row) === label(other);
const note = (text) => el("p", { class: "panel-sub", text });
const option = (value, text) => el("option", { value, text });
const select = (id, onchange) => el("select", { class: "select", id: `local-device-${id}`, autocomplete: "off", onchange });

function selectedDevice() {
  try { return sessionStorage.getItem(KEY) ?? HERE; }
  catch { return HERE; }
}

function performanceText(snapshot) {
  const sample = Array.isArray(snapshot.samples) && snapshot.samples.findLast((s) => s?.model === snapshot.model_id && s.ok);
  if (!sample) return "No recent successful requests";
  const speed = sample.duration_ms > 0 && Number.isFinite(sample.completion) ? sample.completion * 1000 / sample.duration_ms : null;
  return join(units(speed, "tok/s overall"), units(sample.first_ms, "ms to first token"), units(sample.duration_ms, "ms total"));
}

function deviceFacts(snapshot) {
  const hw = snapshot.hardware ?? {};
  const live = snapshot.telemetry ?? {};
  const engines = Object.entries(hw.installed_engines ?? {}).map(([name, version]) => `${name} ${version}`);
  const runtimes = Array.isArray(hw.runtimes) ? hw.runtimes.filter((item) => item && item.source !== "managed") : [];
  const detected = runtimes.map((item) => join(item.name || item.engine, item.version, item.usable === false && "Unavailable for chat"));
  const inventory = Array.isArray(snapshot.inventory) ? snapshot.inventory.map((item) => join(item?.repo, item?.location, item?.quant,
    Number.isFinite(item?.bytes) && fmtBytes(item.bytes), item?.complete === false && "partial")) : null;
  return [
    ["OS", join(hw.platform === "Darwin" ? "macOS" : hw.platform, hw.os_version, hw.arch)],
    ["CPU", join(hw.cpu, units(live.cpu_percent, "% busy"))], ["GPU", join(hw.gpu, units(live.gpu_percent, "% busy"))],
    [hw.unified ? "Unified RAM" : "RAM", join(units(hw.ram_gb, "GiB"), units(live.ram_available_gb ?? hw.ram_available_gb, "GiB free"))],
    ...(hw.unified ? [] : [["VRAM", join(units(hw.vram_gb, "GiB"), units(live.vram_available_gb ?? hw.vram_available_gb, "GiB free"))]]),
    ["Disk", units(hw.disk_free_gb, "GiB free")],
    ["Neura-managed", engines.join(", ") || (hw.installed_engines && "No private copy")],
    ...(detected.length ? [["Detected", detected.join(", ")]] : []),
    ["Inventory", inventory?.join(", ") || (inventory && "No models")],
    ["Runtime", join(snapshot.engine, snapshot.version, snapshot.accelerator)],
    ["Workload", join(units(snapshot.active, "active"), units(snapshot.queued, "queued"), snapshot.benchmark?.busy && "Benchmark running",
      units(snapshot.settings?.context, "tokens configured"))],
    ["Last reply", performanceText(snapshot)],
    ["Temperature", join(units(live.temperature_c, "°C"), live.thermal)], ["Power", join(units(live.power_w, "W"), live.power_mode)],
  ];
}

function deviceCard(id, current) {
  const title = el("strong");
  const status = el("span");
  const address = note();
  const model = note();
  const verification = el("div", { class: "panel-sub", role: "status", hidden: true });
  const graphs = deviceGraphs();
  const facts = el("dl", { class: "kv" });
  const details = el("details", {}, el("summary"), facts);
  const node = el("article", { class: `device-card${current ? " device-current" : ""}`, "data-device": id },
    el("div", { class: "toolbar" }, title, el("span", { class: "spacer" }), status), address,
    el("div", {}, verification, model), graphs.node, details);
  let shown;
  function update(device) {
    const { name, online, latency_ms, snapshot, error } = device;
    setText(title, name || peerID(id));
    setText(address, join(device.address, peerID(id), units(latency_ms, "ms")));
    setText(status, online == null ? "Checking" : online ? "Online" : "Offline");
    status.className = `device-state ${online == null ? "muted" : online ? "badge-ok" : "badge-bad"}`;
    const needed = online === true && snapshot?.qwen_verification === true;
    if (verification.hidden === needed) {
      verification.hidden = !needed;
      fill(verification, needed && el("span", { class: "device-state badge-warn", text: "Qwen verification needed" }),
        needed && (id === HERE ? " Complete it on this computer." : " Complete it on that device."));
    }
    graphs.update(device);
    const state = snapshot?.state === "ready" ? snapshot.verified === true ? "Ready · Verified" : "Unverified" : snapshot?.state;
    setText(model, online == null ? "Reading status…" : !online ? error || "Not reachable"
      : state === "off" ? "Local chat off" : join(snapshot?.model_id, state, units(snapshot?.active, "active")) || "No status reported");
    details.hidden = !snapshot;
    if (!snapshot) {
      shown = undefined;
      fill(facts);
      return;
    }
    setText(details.firstElementChild, `${online ? "Details" : "Last known details"} for ${name || peerID(id)}`);
    const access = join(device.allow_management && "Management", device.allow_inference && "Inference",
      device.allow_inference && device.allow_automatic && "Automatic");
    const rows = [["Local models", access || "View only"], ...deviceFacts(snapshot)];
    const key = JSON.stringify(rows);
    if (shown === key) return;
    shown = key;
    fill(facts, rows.map(([name, value]) => [el("dt", { text: name }), el("dd", { text: value || "Not reported" })]));
  }
  return { node, update };
}

export function eligible({ online, allow_inference, snapshot, error }) {
  const id = snapshot?.model_id;
  return !error && online === true && allow_inference === true && snapshot?.state === "ready" && snapshot.verified === true
    && snapshot.settings?.mode === "managed" && typeof id === "string" && id.length <= 70 && /^local\/[a-z0-9]+(?:[-.][a-z0-9]+)*$/.test(id);
}

export function bindings(rows) {
  const pairs = rows.filter((row) => row.id !== HERE).map((row) => `${row.id}:${row.binding}`);
  return pairs.length ? { "X-Local-Bindings": pairs.join(",") } : {};
}

function deviceChat(active, refresh) {
  let ready = [];
  let busy = false;
  let shown;
  const destination = select("destination", choices);
  const route = select("route", sync);
  fill(route, Object.entries(ROUTES).map(([value, text]) => option(value, text)));
  route.value = "auto";
  const priority = field("Prioritize", route).node;
  const allowed = el("div", { class: "toolbar", role: "group", "aria-label": "Allowed devices for this prompt" });
  const message = el("textarea", { id: "local-device-prompt", rows: 3, class: "textarea", spellcheck: "false", autocomplete: "off", oninput: sync });
  const send = el("button", { class: "btn btn-primary", id: "local-device-send", type: "button", text: "Review and send", onclick: submit });
  const hint = note();
  const result = el("div", { class: "small", role: "status" });
  const reply = el("div", { class: "device-answer", role: "region", "aria-label": "Device reply", tabindex: 0, hidden: true });
  const node = el("details", { class: "device-chat" }, el("summary", { text: "Device chat" }),
    el("form", { class: "local-stack", "aria-label": "Device chat", onsubmit(event) { event.preventDefault(); submit(); } },
      note("One prompt, no history or API key. This does not change Chat or the setup device."),
      el("div", { class: "local-row" }, field("Send to", destination).node, priority), allowed,
      field("Prompt", message).node, el("div", { class: "toolbar" }, send, hint), result, reply));

  function choices() {
    const targets = ready.filter((row) => row.allow_automatic === true && destination.value === row.snapshot.model_id);
    priority.hidden = allowed.hidden = !targets.length;
    fill(allowed, targets.map((row) => el("label", { class: "check" },
      el("input", { type: "checkbox", value: row.id, checked: false, autocomplete: "off", onchange: sync }), label(row))));
    sync();
  }

  function proposal() {
    const one = ready.find((row) => row.id === destination.value);
    if (one) return { model: one.snapshot.model_id, targets: label(one), headers: { "X-Local-Device": one.id, ...bindings([one]) } };
    if (!Object.hasOwn(ROUTES, route.value)) return null;
    const ids = [...allowed.querySelectorAll("input")].filter((input) => input.checked).map((input) => input.value);
    const rows = ready.filter((row) => ids.includes(row.id) && row.allow_automatic === true && row.snapshot.model_id === destination.value);
    if (!ids.length || ids.length > 32 || ids.length !== rows.length) return null;
    return { model: destination.value, targets: `${ROUTES[route.value]}: choose only from ${rows.map(label).join("; ")}`,
      headers: { "X-Local-Route": route.value, "X-Local-Allow": ids.join(","), ...bindings(rows) } };
  }

  function sync() {
    send.disabled = busy || !message.value.trim() || !proposal();
    destination.disabled = !ready.length || busy;
    route.disabled = message.disabled = busy;
    for (const input of allowed.querySelectorAll("input")) input.disabled = busy;
    setText(hint, !ready.length ? "No verified managed model available for inference." : allowed.hidden ? ""
      : "Check each device you allow for this prompt. Without matching measurements, no device is chosen.");
  }

  function update(devices) {
    ready = devices.filter((row) => bound(row) && eligible(row));
    const key = JSON.stringify(ready.map((row) => [row.id, row.binding, label(row), row.snapshot.model_id, row.allow_automatic]));
    if (shown === key) return;
    shown = key;
    const automatic = new Set(ready.filter((row) => row.allow_automatic === true).map((row) => row.snapshot.model_id));
    fill(destination, option("", "Choose a device and model"), ready.map((row) => option(row.id, join(label(row), row.snapshot.model_id))),
      [...automatic].map((id) => option(id, `Choose automatically · ${id}`)));
    destination.value = "";
    choices();
  }

  async function submit() {
    const request = proposal();
    const content = message.value;
    if (!active() || busy || !request || !content.trim()) return;
    const { model, targets, headers } = request;
    busy = true;
    sync();
    try {
      if (!await ask("Send this prompt?", `${model} · ${targets}. Only the current prompt will be sent.`, "Send prompt")) return;
      if (!active() || content !== message.value || JSON.stringify(request) !== JSON.stringify(proposal())) {
        setText(result, "The destination or prompt changed. Review it again.");
        return;
      }
      choices();
      reply.hidden = true;
      setText(reply, "");
      setText(result, `Waiting for ${model} · ${targets}…`);
      const response = await fetch("/v1/chat/completions", {
        method: "POST", credentials: "omit", redirect: "error", mode: "same-origin", referrerPolicy: "no-referrer", cache: "no-store",
        headers: { "Content-Type": "application/json", ...headers },
        body: JSON.stringify({ model, messages: [{ role: "user", content }], stream: false }),
      });
      if (!response.ok) {
        setText(result, `Device chat failed (HTTP ${response.status}). No retry sent.`);
        return;
      }
      const body = await response.json();
      const text = body?.choices?.[0]?.message?.content;
      if (typeof text !== "string" || !text || body.error) throw new Error();
      setText(result, `Reply · ${model} · ${targets}`);
      setText(reply, text);
      reply.hidden = false;
      message.value = "";
      refresh();
    } catch {
      setText(result, "No valid device reply. No retry sent.");
    } finally {
      busy = false;
      sync();
    }
  }
  return { node, update, dirty: () => busy || Boolean(message.value) };
}

export function createLocalDevices({ refresh, dirty, get, post }) {
  // Never retarget an existing draft (or a request already waiting for a dashboard token).
  const selected = selectedDevice();
  const local = selected === HERE;
  const here = { id: HERE, name: "This proxy", address: globalThis.location?.host, allow_inference: true, allow_management: true, allow_automatic: true };
  let remotes = [];
  let setupBinding;
  let pending;
  let revision = 0;
  let unavailable = false;
  let previous;
  let switching = false;
  const picker = select("picker", switchDevice);
  const target = el("strong");
  const problem = el("div", { role: "status", class: "inline-error" });
  const cards = el("div", { class: "device-grid" });
  const views = new Map();
  const pairing = createPairing({ get, post, changed: () => watch.now() });
  const check = el("button", { class: "btn", type: "button", text: "Refresh devices", onclick() { pairing.refresh(); watch.now(); refresh(); } });
  const chat = deviceChat(() => watch.active && !switching, () => { watch.now(); refresh(); });
  const controls = el("div", { class: "toolbar device-target" }, el("label", { for: picker.id, text: "Setup and server actions" }), picker, target);
  const pinned = el("p", { class: "panel-sub device-warning", role: "status", text:
    "This device uses preinstalled files. Remote setup supports Stop only for this selection. To change or start it, open Neura on that computer." });
  const node = el("section", { class: "card local-stack local-devices" },
    el("div", { class: "toolbar" }, el("h3", { text: "Devices" }), el("span", { class: "spacer" }), check),
    pairing.node, cards, chat.node, controls,
    !local && note("Remote setup supports Managed and Off only. Connect and Find models require this proxy."), pinned, problem);
  const current = () => remotes.find((row) => row.id === selected);

  function draw() {
    const selectedRow = local ? here : current();
    const rows = [here, ...remotes];
    const key = JSON.stringify(rows.map((row) => [row.id, label(row), canManage(row)]));
    if (key !== previous) {
      previous = key;
      fill(picker, rows.map((row) => el("option", { value: row.id, text: label(row), disabled: !canManage(row) })),
        !selectedRow ? option(selected, "Unavailable device") : null);
      picker.value = selected;
      for (const [id, view] of views) {
        if (!rows.some((row) => row.id === id)) { view.node.remove(); views.delete(id); }
      }
      for (const row of rows) {
        if (!views.has(row.id)) {
          const view = deviceCard(row.id, row.id === selected);
          views.set(row.id, view);
          cards.append(view.node);
        }
      }
    }
    controls.hidden = local && !remotes.length;
    pinned.hidden = !stopOnly(!local, selectedRow?.snapshot?.settings);
    setText(target, selectedRow ? `Target: ${label(selectedRow)}` : "Target unavailable. Switch back to this proxy.");
    setText(problem, unavailable ? "Could not refresh device status. Remote actions are unavailable."
      : selectedRow && !bound(selectedRow) ? "Device identity unavailable. Refresh devices or switch back to this proxy."
      : selectedRow && setupBinding && selectedRow.binding !== setupBinding ? "Device changed. Reload to review the new setup device."
      : selectedRow && selectedRow.allow_management !== true ? "Management disabled for this device."
      : !local && selectedRow && !selectedRow.online ? "Device offline. Switch devices or refresh to try again." : "");
    for (const row of rows) views.get(row.id).update(row);
    chat.node.hidden = !remotes.length;
    chat.update(!remotes.length || unavailable ? [] : rows);
  }

  async function switchDevice() {
    const id = picker.value;
    picker.value = selected;
    const next = id === HERE ? here : remotes.find((row) => row.id === id);
    if (!watch.active || switching || id === selected || !canManage(next) || (id !== HERE && unavailable)) return;
    switching = true;
    try {
      const warning = dirty() || chat.dirty() || pairing.dirty() ? "You have unsaved changes. " : "";
      if (!await ask("Switch setup device?", `${warning}Reload the dashboard for ${label(next)}? Unsaved work in every tab will be lost.`, "Switch and reload")) return;
      if (!watch.active) return;
      if (id !== HERE && (unavailable || !remotes.some((row) => sameHost(row, next) && canManage(row)))) {
        setText(problem, "Device changed. Choose again.");
        return;
      }
      if (id === HERE) sessionStorage.removeItem(KEY);
      else sessionStorage.setItem(KEY, id);
      location.reload();
    } catch {
      setText(problem, "Could not switch devices. Allow tab storage and reload the dashboard.");
    } finally {
      switching = false;
    }
  }

  async function discover() {
    try {
      const before = revision;
      const { devices } = await get("/local/devices", { timeout: 30000 });
      const ids = new Set([HERE, "auto", "local", "self"]);
      if (!Array.isArray(devices)) throw new Error();
      for (const row of devices) {
        if (!idOK(row?.id) || ids.has(row.id)) throw new Error();
        ids.add(row.id);
      }
      const updated = current();
      remotes = devices.map((row) => {
        // A stop or save can finish while a slow peer is still reporting status.
        const newer = before !== revision && row.online && sameHost(row, updated);
        return { ...row, snapshot: newer ? updated.snapshot : row.snapshot };
      });
      const row = current();
      if (row && bound(row)) setupBinding ??= row.binding;
      unavailable = false;
    } catch {
      unavailable = true;
      remotes = remotes.map((row) => ({ ...row, online: false }));
    }
    draw();
  }

  const watch = poller(async () => {
    pending = discover();
    await pending;
    if (!local && watch.active) {
      try {
        here.snapshot = await get("/local");
      } catch {
        here.snapshot = null;
      }
      here.online = Boolean(here.snapshot);
      draw();
    }
  }, 5000);

  async function remote(method, path, body = {}, options = {}) {
    const initial = current();
    await pending;
    const target = initial || current();
    function available() {
      const row = current();
      return watch.active && !unavailable && row?.online === true && !row.error && canManage(row)
        && row.binding === setupBinding && sameHost(row, target);
    }
    if (!available()) throw new Error("Selected device unavailable for management. Refresh devices or switch back to this proxy.");
    if (!/^\/local(?:\/[a-z0-9_-]+)*$/.test(path) || path === "/local/device" || path === "/local/devices" || path.startsWith("/local/pairing")) {
      throw new Error("Unsupported device action.");
    }
    if (path === "/local/check" || body.settings?.mode === "external") throw new Error("Remote devices support managed models only.");
    if (body.settings && Object.hasOwn(body.settings, "url")) {
      body = { ...body, settings: { ...body.settings } };
      delete body.settings.url;
    }
    const response = await post("/local/device", { device: selected, binding: target.binding, path, method, body }, {
      timeout: 30000, ...options, retryToken: false,
      shouldSend: () => available() && (!options.shouldSend || options.shouldSend()),
    });
    if (!available()) throw new Error("Device changed. Refresh devices to check the result.");
    return response;
  }

  function update(snapshot) {
    const row = local ? here : current();
    if (!row) return;
    row.snapshot = snapshot;
    if (local) row.online = Boolean(snapshot);
    revision++;
    draw();
  }

  draw();
  return {
    node, update,
    start() { watch.start(); pairing.start(); },
    stop() { watch.stop(); pairing.stop(); },
    get: local ? get : (path, options) => remote("GET", path, {}, options),
    post: local ? post : (path, body, options) => remote("POST", path, body, options),
  };
}
