// "Ports and firewall": whether other devices reach Neura, what Neura changed in the firewall, and which other doors are open. Only on this
// computer and only while the app's switch has it on. Names, paths and rules come from other programs: they go in as text, like everything in el().

import { get, post } from "./api.js";
import { openDialog } from "./dialog.js";
import { badge, el, fill, plural, setText, stateBox } from "./dom.js";
import { icon } from "./icons.js";
import { clockText } from "./limits.js";
import { onThisComputer } from "./offline.js";

const PATH = "/ports";
const SLOW_MS = 60_000;
const APPLY_MS = 180_000; // the system's question alone may stand for two minutes
const FEW = 5; // ordinary entries of a list before "Show all"
const MOST = 12; // and with those worth a look: old rules of one program can be dozens
const NOT_HERE = { here: false, on: false, message: null };

const ACTIONS = { __proto__: null, allow: "Allow", settings: "Open firewall settings", remove: "Remove", block: "Block from other computers", unblock: "Allow again",
  turn_off: "Turn off", turn_on: "Turn on", only_wireguard: "Only from my WireGuard network", only_lan: "Only from my local network", undo: "Undo" };
// What an Undo does as well, so that there are not two buttons for one thing.
const SAME_AS_UNDO = ["unblock", "turn_on"];
const OPEN = { __proto__: null, yes: ["Reachable"], some: ["Some devices", "outline"], unclear: ["Unclear", "outline"], no: ["Turned away", "outline"] };
const LEVELS = { __proto__: null, ok: "check", info: "monitor", warn: "alert", bad: "alert" };
const WHO = { __proto__: null, wireguard: "Your phone and your other devices", linking: "Your other computers", pairing: "Your paired devices", dashboard: "Other devices" };

const rowsOf = (value) => (Array.isArray(value) ? value : []);
const isProblem = (row) => row.level === "bad" || row.level === "warn";
const isOpen = (row) => ["ok", "partial", "open"].includes(row.state) && ["wireguard", "lan"].includes(row.reach);
const levelOf = (level) => (level in LEVELS ? level : "info");
const systemOf = (platform) => (platform === "mac" ? "macOS" : platform === "windows" ? "Windows" : "the system");

/** The problems first, the worst one on top. */
export const problemsOf = (rows) => [...rows.filter((row) => row.level === "bad"), ...rows.filter((row) => row.level === "warn")];

function headline(row, mac) {
  const who = WHO[row.id];
  if (!who || isOpen(row)) return `${row.name}: ${row.title}.`;
  if (row.state === "taken") return "Another program uses a port that Neura needs.";
  const what = row.id === "linking" ? "find this computer" : "reach Neura";
  if (row.state === "unknown") return `It is not clear whether ${who.charAt(0).toLowerCase()}${who.slice(1)} can ${what}.`;
  return mac && row.state === "missing" ? `${who} may not be able to ${what} yet.` : `${who} cannot ${what}.`;
}

/** The answer on top of the page: `{ level, title, text, setup }`. `setup`: nobody was given a way in yet. */
export function verdict({ platform, ports }) {
  const [first, ...more] = problemsOf(ports);
  const main = ports.find((row) => row.id === "wireguard") ?? ports.find((row) => row.id === "dashboard" && row.reach === "lan");
  if (first) {
    const text = more.length ? `${plural(more.length, "more thing")} below ${more.length === 1 ? "needs" : "need"} a look.` : main && main !== first && isOpen(main) ? `${WHO[main.id]} can reach Neura.` : null;
    return { level: levelOf(first.level), title: headline(first, platform === "mac"), text };
  }
  if (ports.some((row) => row.state === "not_checked")) return { level: "info", title: "Neura cannot check the firewall of this system.", text: "Below is what Neura uses." };
  if (!main) return { level: "info", title: "Neura works on this computer only.", text: "Your phone and your other devices have no way in yet.", setup: true };
  if (isOpen(main)) return { level: "ok", title: main.state === "partial" ? "Some of your devices can reach Neura." : "Your other devices can reach Neura.", text: "There is nothing to do here." };
  return { level: "info", title: `${WHO[main.id]} cannot reach Neura now.`, text: [main.message, main.next].filter(Boolean).join(" ") };
}

const facts = (pairs) => el("dl", { class: "kv" }, pairs.filter(([, value]) => value !== null && value !== undefined && value !== "").map(([name, value]) => [el("dt", { text: name }), el("dd", {}, el("bdi", { text: value }))]));

/** `switched({ here, on, message })`: how the app's switch stands, when it was read. */
export function createPorts(panel, { switched = () => {} } = {}) {
  let power = null; // the switch; null: not read yet
  let powerReads = 0;
  let data = null;
  let doors = null;
  let reads = 0;
  let doorReads = 0;
  let stale = true;
  let shown = false;
  let wanted = "";
  let working = false;
  let checking = 0;
  const unfolded = new Set(); // ids of the entries that are open
  const all = { programs: false, rules: false };
  const system = { programs: false, rules: false };

  // ---- the frame ----

  const checked = el("span", { class: "muted small num" });
  const again = el("button", { class: "btn", type: "button", text: "Check again", onclick: () => {
    load();
    if (others.open) loadDoors();
  } });
  const head = el("div", { class: "toolbar" }, checked, again);
  const state = stateBox();
  const failed = el("p", { class: "inline-error", role: "alert" });
  const answer = el("div", { role: "status" });
  const problems = el("div", { class: "servers" });
  const own = el("div");
  const made = el("div");
  const search = el("input", { class: "input input-search", type: "search", placeholder: "Search programs, rules and ports", "aria-label": "Search programs, rules and ports", "data-shortcut": "/", oninput: drawDoors });
  const found = el("span", { class: "muted small", role: "status" });
  const tools = el("div", { class: "toolbar ports-tools" }, el("div", { class: "search-box" }, icon("search", { size: 16 }), search), found);
  const doorState = stateBox();
  const lists = el("div");
  const others = el("details", { class: "ports-others", ontoggle() {
    if (others.open && !doors) loadDoors();
  } }, el("summary", {}, el("span", { class: "ports-others-title", text: "Other open doors on this computer" }), el("span", { class: "muted small", text: "What other programs let in. Every change here can be undone." })),
  tools, doorState.node, lists);
  const content = el("div", { class: "ports", hidden: true }, answer, problems, own, made, others);
  panel.append(el("div", { class: "panel-head" }, el("div", { class: "panel-title" }, el("h2", { text: "Ports and firewall" }), el("p", { class: "panel-sub", text: "Whether your other devices can reach Neura, and what else on this computer is open." })), el("span", { class: "spacer" }), head),
    failed, state.node, content);

  // ---- the switch of the app ----

  async function readSwitch() {
    const read = ++powerReads;
    let next = NOT_HERE;
    if (onThisComputer()) {
      try {
        next = await get(`${PATH}/switch`);
      } catch (error) {
        if (![403, 404].includes(error.status)) { // no answer says nothing about the switch
          if (read === powerReads && !power) state.error(error.message, readSwitch);
          return;
        }
      }
    } else await null;
    if (read !== powerReads) return;
    if (power && JSON.stringify(power) === JSON.stringify(next)) return;
    if (next.on && !power?.on) stale = true;
    power = next;
    if (!power.on) data = doors = null;
    switched(power);
    draw();
    if (shown && stale && power.on) load();
  }
  window.addEventListener("focus", readSwitch); // it is switched in the app, and then the person comes back
  const ready = readSwitch();

  // ---- reading ----

  async function load() {
    const read = ++reads;
    stale = false;
    checking++;
    again.disabled = true;
    setText(again, "Checking…");
    setText(failed, "");
    if (!data) state.loading("Checking…");
    try {
      take(await get(PATH, { timeout: SLOW_MS }), read);
    } catch (error) {
      if (read !== reads) return;
      if (error.code === "port_manager_off" || error.code === "not_here") {
        data = doors = null;
        content.hidden = true;
        state.error(error.message, load); // stays when the switch is on again by now
        readSwitch();
      } else if (data) setText(failed, `Not checked: ${error.message}`);
      else if (error.status === 404) state.empty("Not available yet", "The running version of Neura is older than this page. Restart it to finish the update.");
      else state.error(error.message, load);
    } finally {
      if (!--checking) {
        again.disabled = false;
        setText(again, "Check again");
      }
    }
  }

  function take(next, read = ++reads) {
    if (read !== reads) return;
    data = { ...next, ports: rowsOf(next.ports), changes: rowsOf(next.changes), rules: rowsOf(next.rules), notes: rowsOf(next.notes) };
    draw();
    arrive();
  }

  async function loadDoors() {
    const read = ++doorReads;
    if (!doors) doorState.loading("Checking…");
    try {
      const next = await get(`${PATH}/others`, { timeout: SLOW_MS });
      if (read !== doorReads) return;
      doors = { ...next, programs: rowsOf(next.programs), rules: rowsOf(next.rules), notes: rowsOf(next.notes) };
      doorState.hide();
      drawDoors();
    } catch (error) {
      if (read !== doorReads) return;
      if (error.code === "port_manager_off") return void readSwitch();
      doors = null;
      fill(lists);
      doorState.error(error.message, loadDoors);
    }
  }

  // ---- changing something: what it does, the system's question, what came of it ----

  const button = (action, id, what, { key, primary = false, small = true, link = false } = {}) => {
    const said = el("span", { class: "inline-error", role: "alert" });
    const node = el("button", { class: link ? "btn-link" : `btn${small ? " btn-small" : ""}${primary ? " btn-primary" : ""}`, type: "button", text: ACTIONS[action], "aria-label": what ? `${ACTIONS[action]}: ${what}` : null, async onclick() {
      if (working) return;
      working = true;
      setText(said, "");
      node.setAttribute("aria-busy", "true");
      setText(node, "Checking…");
      try {
        if (action === "settings") await post(`${PATH}/system-settings`, {});
        else openOffer(await post(`${PATH}/offer`, { action, id }, { timeout: SLOW_MS }), key);
      } catch (error) {
        setText(said, error.message);
        if (error.code === "port_manager_off") readSwitch();
      } finally {
        working = false;
        node.removeAttribute("aria-busy");
        setText(node, ACTIONS[action]);
      }
    } });
    return [node, said];
  };
  const buttonsOf = (row, what, options = {}) => rowsOf(row.actions).filter((action) => action in ACTIONS && !(options.without ?? []).includes(action)).map((action, index) => button(action, row.id, what, { ...options, primary: Boolean(options.primary) && index === 0 }));

  function openOffer(offer, key) {
    const name = systemOf(data?.platform);
    const api = openDialog(offer.title, ({ close, setBusy, dialog }) => {
      const body = el("div", { class: "ports-offer" },
        offer.warning && el("p", { class: `callout${offer.strong ? " ports-strong" : ""}` }, offer.strong && icon("alert", { size: 16 }), el("span", { text: offer.warning })),
        facts(rowsOf(offer.details)),
        el("p", { class: "small muted", text: [offer.system, offer.undo].filter(Boolean).join(" ") }));
      const said = el("div", { role: "status" });
      const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: close });
      const go = el("button", { class: `btn btn-primary${offer.strong ? " btn-danger" : ""}`, type: "button", text: offer.button, async onclick() {
        setBusy(true);
        cancel.disabled = go.disabled = true;
        dialog.focus();
        fill(said, el("p", { class: "ports-wait" }, el("span", { class: "spinner", "aria-hidden": "true" }), el("strong", { text: ` Answer the question from ${name} on this computer.` })));
        let result = "failed";
        let message;
        try {
          const done = await post(`${PATH}/apply`, { offer: offer.offer, confirm: true }, { timeout: APPLY_MS });
          ({ result, message } = done);
          if (done.ports) take(done.ports);
        } catch (error) {
          ({ message } = error);
          load();
        }
        if (doors) loadDoors();
        setBusy(false);
        const good = result === "done";
        fill(body, el("p", { class: `ports-result is-${good ? "ok" : result === "cancelled" ? "info" : "warn"}` }, icon(good ? "check" : result === "cancelled" ? "close" : "alert", { size: 20 }), el("span", { text: message })));
        fill(said);
        cancel.disabled = false;
        setText(cancel, "Done");
        go.remove();
        cancel.focus();
      } });
      return { body: [body, said], actions: [cancel, go], focus: offer.strong ? cancel : go };
    });
    // The entry was drawn again behind the dialog, so the button that opened it is gone.
    api.dialog.addEventListener("close", () => {
      if (document.activeElement === document.body) (at(key) ?? answer.querySelector("h3"))?.focus();
    });
  }

  const at = (key) => [...content.querySelectorAll("[data-key]")].find((node) => node.dataset.key === key);

  // ---- Neura's own ports ----

  const about = (row) => facts([["Used for", row.purpose], ["Port", row.port === null || row.port === undefined ? null : [row.port, row.address].filter(Boolean).join(" on ")], ["Who could reach it", row.reach_text],
    ["Used by", row.holder ? `${row.holder.program ?? "The system does not say which program"} (process ${row.holder.pid})` : null],
    ["Firewall rule", row.rule ? `${row.rule.name}${row.rule.neura ? " (made by Neura)" : ""}` : null]]);

  function fold(id, title, ...inside) {
    const node = el("details", { class: "fold", open: unfolded.has(id), ontoggle: () => unfolded[node.open ? "add" : "delete"](id) }, el("summary", { text: title }), inside);
    return node;
  }

  const problemCard = (row, index) => el("article", { class: `server port-problem is-${row.level}`, tabindex: "-1", "data-key": `port:${row.id}`, "aria-label": row.name },
    el("div", { class: "server-title" }, el("h4", { class: "server-name", text: row.name }), badge(row.title, row.level)),
    el("p", {}, el("span", { text: row.message })), row.next && el("p", { class: "port-next", text: row.next }),
    el("div", { class: "toolbar" }, buttonsOf(row, row.name, { key: `port:${row.id}`, primary: index === 0, small: false })), fold(`port:${row.id}`, "Details", about(row)));

  function quietRow(row) {
    const id = `port:${row.id}`;
    const level = levelOf(row.level);
    const node = el("details", { class: `port-row is-${level}`, open: unfolded.has(id), ontoggle: () => unfolded[node.open ? "add" : "delete"](id) },
      el("summary", { "data-key": id }, icon(LEVELS[level], { size: 16 }), el("span", { class: "port-name", text: row.name }), el("span", { class: "port-state", text: row.title })),
      el("div", { class: "port-more" }, el("p", { text: [row.message, row.next].filter(Boolean).join(" ") }), about(row), rowsOf(row.actions).length > 0 && el("div", { class: "toolbar" }, buttonsOf(row, row.name, { key: id }))));
    return node;
  }

  const clock = (value) => clockText(value) || "";
  const noted = (note) => note && el("p", { class: "inline-note", text: note });

  function drawOwn() {
    const say = verdict(data);
    const bad = problemsOf(data.ports);
    const quiet = data.ports.filter((row) => !isProblem(row));
    fill(answer, el("div", { class: `port-answer is-${say.level}` }, icon(LEVELS[say.level], { size: 26 }), el("div", {}, el("h3", { tabindex: "-1", text: say.title }),
      say.text && el("p", { text: say.text }), say.setup && el("a", { class: "btn-link", href: "#settings/phone", text: "Set it up in Settings → Phone & WireGuard" }))));
    fill(problems, bad.map(problemCard));
    problems.hidden = !bad.length;
    const wall = data.firewall;
    fill(own, quiet.length > 0 && el("section", { class: "section", "aria-labelledby": "ports-own" }, el("h3", { id: "ports-own", text: bad.length ? "Neura's other ports" : "Neura's ports" }), el("div", { class: "port-list" }, quiet.map(quietRow))),
      wall && el("p", { class: "small muted ports-wall" }, el("strong", { text: `${wall.title}.` }), ` ${wall.message ?? ""} `, data.can_open_settings && button("settings", null, null, { link: true })),
      data.notes.map(noted));
  }

  function drawMade() {
    const change = (row) => el("li", { tabindex: "-1", "data-key": `change:${row.id}` }, el("div", {}, el("bdi", { text: row.text }), el("span", { class: "muted small num", text: ` ${clock(row.at)}` }), noted(row.note)), el("div", { class: "toolbar" }, buttonsOf(row, row.text, { key: `change:${row.id}` })));
    const rule = (row) => el("li", { tabindex: "-1", "data-key": `own:${row.id}` }, el("div", {}, el("bdi", { text: row.text }), noted(row.note), el("span", { class: "muted small mono ports-id" }, el("bdi", { text: row.name }))), el("div", { class: "toolbar" }, buttonsOf(row, row.text, { key: `own:${row.id}` })));
    const part = (id, title, rows, draw) => rows.length > 0 && el("section", { class: "section", "aria-labelledby": id }, el("h3", { id, text: title }), el("ul", { class: "port-made" }, rows.map(draw)));
    fill(made, part("ports-changes", "Changed by Neura", data.changes, change), part("ports-rules", "Rules made by Neura", data.rules, rule));
  }

  function draw() {
    const on = Boolean(power?.on);
    content.hidden = !on || !data;
    head.hidden = !on;
    if (on && data) {
      state.hide();
      const key = content.contains(document.activeElement) ? document.activeElement.dataset.key : null;
      setText(checked, data.checked_at ? `Checked ${clock(data.checked_at)}` : "");
      drawOwn();
      drawMade();
      if (key) at(key)?.focus({ preventScroll: true });
      return;
    }
    if (!power) state.loading("Checking…");
    else if (!on) {
      setText(failed, "");
      others.open = false;
      fill(lists);
      if (power.here) state.empty("Ports and firewall is switched off", power.message);
      else state.empty("Only on the computer itself", "Open this page on the computer that Neura runs on.");
    }
  }

  // ---- other open doors ----

  const undoOf = (row) => row.changed && data?.changes.some((change) => change.id === row.changed.id && rowsOf(change.actions).includes("undo")) ? row.changed.id : null;

  /** The actions of an entry, without what its Undo does already. */
  const doorButtons = (row, what, key) => buttonsOf(row, what, { key, without: undoOf(row) ? SAME_AS_UNDO : [] });

  /** `now`: how it stands, which the change alone does not say: somebody can have removed the rule, or the firewall is off. */
  const changedLine = (row, what, key, now = null) => row.changed && el("p", { class: "door-changed small" }, el("span", {}, `Changed by Neura, ${clock(row.changed.at)}: `, el("bdi", { text: row.changed.text }), now && el("strong", { text: `. Now: ${now}.` })),
    undoOf(row) && button("undo", undoOf(row), what, { key }));

  /** `apart`: what tells it from others of the same name. */
  function entry(id, name, row, marks, inside, outside, apart) {
    const node = el("details", { open: unfolded.has(id), ontoggle: () => unfolded[node.open ? "add" : "delete"](id) },
      el("summary", { "data-key": id }, el("span", { class: "door-name" }, el("bdi", { text: name })), el("span", { class: "door-marks" }, row.level === "look" && badge("worth a look", "accent"), marks), el("span", { class: "door-reason muted small", text: row.reason }), apart && el("span", { class: "door-reason muted small mono" }, el("bdi", { text: apart }))),
      el("div", { class: "port-more" }, inside));
    return el("li", { class: "door" }, node, outside);
  }

  function programEntry(row, twin) {
    const ports = rowsOf(row.ports);
    const name = row.program ?? "The system does not say which program";
    const key = `program:${ports[0]?.id ?? name}`;
    const widest = Object.keys(OPEN).find((open) => ports.some((port) => port.open === open));
    return entry(key, name, row, widest && badge(...OPEN[widest]), [
      facts([["Folder", row.folder], [`${row.service?.includes(",") ? "Services" : "Service"}`, row.service], ["Process", rowsOf(row.pids).join(", ")]]),
      el("ul", { class: "door-ports" }, ports.map((port) => el("li", {}, el("div", {}, el("span", { class: "num", text: `Port ${port.port}` }), " ", badge(...(OPEN[port.open] ?? OPEN.unclear)), el("span", { class: "muted small mono" }, " ", el("bdi", { text: port.address })), noted(port.why_not)),
        el("div", { class: "toolbar" }, doorButtons(port, `${name}, port ${port.port}`, key)))))],
    ports.map((port) => changedLine(port, `${name}, port ${port.port}`, key, (OPEN[port.open] ?? OPEN.unclear)[0].toLowerCase())), twin && [ports.map((port) => port.port).join(", "), row.folder].filter(Boolean).join(" · "));
  }

  function ruleEntry(row, twin) {
    const key = `rule:${row.id}`;
    return entry(key, row.name, row, !row.on && badge("off", "outline"), [
      facts([["Program", row.program ?? "Any"], ["Ports", [row.ports, row.protocol].filter(Boolean).join(" · ")], ["From", row.from], ["Networks", rowsOf(row.networks).join(", ")]]),
      noted(row.why_not), el("div", { class: "toolbar" }, doorButtons(row, row.name, key))], changedLine(row, row.name, key), twin && [row.protocol, row.ports !== "Any" && row.ports, row.program].filter(Boolean).join(" · "));
  }

  const wordsOf = (row) => [row.program, row.path, row.service, row.name, row.reason, row.from, row.protocol, typeof row.ports === "string" ? row.ports : rowsOf(row.ports).map((port) => `${port.port} ${port.address}`).join(" "), rowsOf(row.networks).join(" ")].filter(Boolean).join("\n").toLowerCase();

  /** One of the two lists: what is worth a look, a few others, the rest behind a button, and the system's own folded away. */
  function list(which, title, text, draw, words) {
    const nameOf = (row) => row.name ?? row.program;
    const times = Map.groupBy(doors[which], nameOf);
    const drawn = (row) => draw(row, times.get(nameOf(row)).length > 1);
    const rows = doors[which].filter((row) => words.every((word) => wordsOf(row).includes(word)));
    if (!rows.length) return null;
    const [inside, normal] = [true, false].map((value) => rows.filter((row) => Boolean(row.system) === value));
    const looks = normal.filter((row) => row.level === "look").length;
    const first = Math.min(looks + FEW, MOST);
    const short = words.length || all[which] || normal.length <= first + 2 ? normal : normal.slice(0, first);
    const services = el("ul", { class: "doors" });
    const fillServices = () => fill(services, (words.length || system[which]) && inside.map(drawn)); // 86 rules that nobody asked for cost time
    const folded = inside.length > 0 && el("details", { class: "fold", open: Boolean(words.length) || system[which], ontoggle() {
      if (!words.length && folded.open !== system[which]) {
        system[which] = folded.open;
        fillServices();
      }
    } }, el("summary", { text: `${systemOf(data?.platform)} services (${inside.length})` }), services);
    fillServices();
    return el("section", { class: "section", "aria-label": title }, el("h4", {}, title, el("span", { class: "muted num", text: ` ${rows.length}${looks ? ` · ${looks} worth a look` : ""}` })), el("p", { class: "muted small", text }),
      normal.length > 0 && el("ul", { class: "doors", "data-list": which }, short.map(drawn)),
      short.length < normal.length && el("button", { class: "btn btn-small", type: "button", text: `Show all ${normal.length}`, "aria-label": `Show all ${normal.length}: ${title}`, onclick() {
        const next = `${which === "rules" ? "rule" : "program"}:${which === "rules" ? normal[short.length].id : normal[short.length].ports?.[0]?.id ?? normal[short.length].program}`;
        all[which] = true;
        drawDoors();
        at(next)?.focus({ preventScroll: true });
      } }), folded);
  }

  function drawDoors() {
    if (!doors) return;
    const key = lists.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    const words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
    const mac = data?.platform === "mac";
    const parts = [list("programs", "Programs", "They wait for other devices now.", programEntry, words),
      list("rules", mac ? "Programs in the macOS firewall" : "Rules of the firewall", mac ? "Whether each of them is let in, also while it is not running." : "They decide who is let in, also while the program is not running.", ruleEntry, words)];
    const total = doors.programs.length + doors.rules.length;
    tools.hidden = !total;
    setText(found, words.length ? `${doors.programs.concat(doors.rules).filter((row) => words.every((word) => wordsOf(row).includes(word))).length} of ${total} found` : "");
    fill(lists, parts, !parts.some(Boolean) && (words.length ? el("p", { text: `Nothing found for “${search.value.trim()}”.` }) : data?.platform !== "other" && el("p", { text: "Nothing else is open to other devices." })), doors.notes.map(noted));
    if (key) at(key)?.focus({ preventScroll: true });
  }

  // ---- "#ports/<row>" ----

  function arrive() {
    const row = data && wanted && at(`port:${wanted}`);
    if (!data || !shown) return;
    wanted = "";
    if (!row) return;
    if (row.tagName === "SUMMARY") row.parentElement.open = true;
    row.scrollIntoView({ block: "center" });
    row.focus({ preventScroll: true });
  }

  return {
    async show() {
      shown = true;
      draw();
      await ready;
      if (shown && stale && power?.on) load();
      else arrive();
    },
    hide() {
      shown = false;
      if (document.hidden) return; // only covered: it asks when the person opens the page, not by itself
      stale = true;
      wanted = "";
    },
    go(place) {
      wanted = place;
      arrive();
    },
    /** Whether there is a page to send somebody to. */
    on: () => Boolean(power?.on),
  };
}
