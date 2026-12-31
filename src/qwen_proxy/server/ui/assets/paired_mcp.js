// Tools use the existing pairing, not the selected inference device or its permissions.
import { get, post } from "./api.js";
import { ask } from "./asking.js";
import { field } from "./dialog.js";
import { badge, copyButton, el, fill, fmtDuration, fmtTime, plural, poller, setText } from "./dom.js";
import { onThisComputer } from "./offline.js";
import { peerID } from "./pairing.js";

const PATH = "/paired-mcp";
const LOCAL = "Open Neura directly on each computer to share or run MCP tools.";
const CHANGED = "Access changed. Review again. Nothing sent.";
const note = (text) => el("p", { class: "panel-sub", text });
const status = () => el("div", { class: "inline-note", role: "status" });
const local = () => el("a", { class: "btn-link", href: "#local", text: "Local models" });
const button = (text, onclick, style = "") => el("button", { class: `btn btn-small ${style}`, type: "button", text, onclick });
const who = (row) => `${row.name} (${peerID(row.id)})`;
const key = (value) => typeof value === "string" && /^[A-Za-z0-9_.-]{1,64}$/.test(value);
const text = (value) => typeof value === "string" && !!value.trim();
const unique = (list, check, id) => Array.isArray(list) && list.every(check) && new Set(list.map(id)).size === list.length;
const device = (row, saved = false) => text(row?.id) && /^d-[0-9a-f]{32}$/.test(row.id) && text(row.name) &&
  (row.revision === null || text(row.revision) && /^[0-9a-f]{32}$/.test(row.revision)) &&
  unique(row.tools, (item) => key(item?.server) && key(item.tool) &&
    (item.inactive === undefined || saved && item.inactive === true), (item) => `${item.server}:${item.tool}`);

function valid(data) {
  return unique(data?.peers, (row) => device(row, true) && ["inbound", "outbound"].includes(row.direction), (row) => row.id) &&
    unique(data.sources, (row) => device(row) && typeof row.online === "boolean", (row) => row.id) &&
    Array.isArray(data.activity) && (data.model === null || text(data.model));
}

function failure(error, advice) {
  if (error.code === "bad_ui_token") return "Neura restarted. Refresh the page and review again. No retry sent.";
  if (error.status === 403) return `Access denied. ${LOCAL}`;
  if (error.status === 404) return "Check access and update Neura on both computers.";
  switch (error.code) {
    case "mcp_preview_connect": return "Could not connect to the server. Use Show tools to check that it starts.";
    case "mcp_preview_empty": return "No eligible tools. Set both Allow and Always allow for the tools you trust.";
    case "mcp_preview_unsafe": return "This server or its tools cannot be shared safely. Check the server configuration and tool descriptions.";
    case "mcp_preview_limit": return "The tool list is too large to share. Configure this server to offer fewer tools.";
    case "mcp_preview_invalid": return "Cannot verify the server configuration or tool definitions. Check the server and refresh.";
    case "mcp_preview": return "Cannot verify eligible tools. Check this server’s permissions.";
  }
  if (error.status === 409) return "The device, tools or model changed. Refresh and review again. No retry sent.";
  return advice;
}

function groups(tools) {
  const byServer = new Map();
  for (const item of tools) {
    if (!byServer.has(item.server)) byServer.set(item.server, []);
    byServer.get(item.server).push(item);
  }
  return [...byServer];
}

const names = (tools) => tools.map((item) => item.tool).join(", ");
const describe = (tools) => groups(tools).map(([name, items]) => `${name}: ${names(items)}`).join("; ");
const shared = (item) => !item.inactive;
const paused = (item) => item.inactive;

function counts(tools) {
  const n = tools.filter(paused).length;
  return [n < tools.length ? `${plural(tools.length - n, "tool")} shared` : "", n ? `${plural(n, "tool")} paused` : ""];
}

// Do not replace a focused select or silently switch devices when refreshing the roster.
function picker(label, placeholder, change) {
  const node = el("select", { class: "select", "aria-label": label, autocomplete: "off", onchange: change });
  let drawn;
  function options(rows, single = false) {
    const shape = JSON.stringify(rows);
    if (drawn === shape) return;
    const value = single && rows.length === 1 && !node.value ? rows[0][0] : node.value;
    drawn = shape;
    fill(node, el("option", { value: "", text: placeholder }), rows.map(([id, title]) => el("option", { value: id, text: title })));
    node.value = rows.some(([id]) => value === id) ? value : "";
  }
  return { node, options };
}

function sharing(active, refresh, onManage) {
  const target = picker("Share with device", "Choose recipient", choose);
  const server = picker("Downstream server", "Choose server", choose);
  const summary = el("span", { class: "toolbar" });
  const all = button("Share all eligible", () => start(true), "btn-primary");
  const customize = button("Choose tools", () => start(false));
  const manage = button("Set permissions", () => {
    if (active() && !busy && selected() && !manage.hidden) onManage(selected().name);
  });
  const actions = el("div", { class: "toolbar" }, all, customize, manage);
  const grants = el("div", { class: "paired-mcp-options" });
  const list = el("div");
  const help = note();
  const message = status();
  help.id = "paired-preview-note";
  for (const action of [all, customize, manage]) action.setAttribute("aria-describedby", help.id);
  const editor = el("div", { class: "paired-mcp-stack" }, field("Server", server.node).node,
    field("Share with", target.node).node, help, actions, list);
  const node = el("section", { class: "paired-mcp-stack", "aria-labelledby": "paired-share" },
    el("div", { class: "toolbar" }, el("h3", { id: "paired-share", text: "Share MCP tools" }), summary),
    editor, message, grants);
  let peers = [];
  let servers = [];
  let drawn;
  let generation = 0;
  let busy = false;
  const recipient = () => peers.find((item) => item.id === target.node.value);
  const selected = () => servers.find((item) => item.name === server.node.value);

  function choose() {
    setText(message, "");
    draw();
  }

  function reset() {
    generation++;
    fill(list);
    actions.hidden = help.hidden = false;
  }

  function reviewAction(name, peer) {
    if (!servers.some((item) => item.name === name)) return note("Add or enable this server to share again.");
    const review = button("Review tools", () => {
      if (!active() || busy || !grants.contains(review)) return;
      if (actions.hidden) return setText(message, "Save or cancel your selection before reviewing tools.");
      server.node.value = name;
      choose();
      if (!all.disabled) start(false);
      else (manage.hidden ? server.node : manage).focus();
    });
    review.setAttribute("aria-label", `Review tools from ${name} for ${who(peer)}`);
    review.setAttribute("aria-describedby", "paired-review-note");
    return review;
  }

  function showGrants(peer) {
    const grouped = groups(peer.tools);
    const [live, held] = counts(peer.tools);
    grants.append(el("div", { class: "toolbar" }, live && badge(live, "accent"), held && badge(held, "warn"),
      grouped.length > 1 && button("Revoke all", (event) => {
        if (grants.contains(event.target)) save([], null);
      }, "btn-danger")));
    if (held) {
      const reason = note("Settings changed or a server is unavailable. Reviewing tools starts the server. Confirm to share again.");
      reason.id = "paired-review-note";
      grants.append(reason);
    }
    for (const [name, tools] of grouped) {
      const revoke = button("Revoke", () => {
        if (grants.contains(revoke)) save([], name);
      }, "btn-danger");
      revoke.setAttribute("aria-label", `Revoke ${name} · ${who(peer)}`);
      grants.append(el("div", { class: "toolbar paired-mcp-row" }, toolNames(name, tools),
        tools.every(paused) && badge("Paused", "warn"), tools.some(paused) && reviewAction(name, peer), revoke));
    }
  }

  function draw() {
    const peer = recipient();
    const config = selected();
    const shape = JSON.stringify([peer, config, !peers.length, servers.map((item) => item.name)]);
    if (shape !== drawn) {
      drawn = shape;
      reset();
      fill(grants);
      if (peer?.tools.length) showGrants(peer);
      target.node.disabled = !peers.length;
      server.node.disabled = !servers.length;
      const blocked = config && (!config.auto_approve?.length || config.allowed_tools?.length === 0);
      all.hidden = customize.hidden = !!blocked || !servers.length;
      all.disabled = customize.disabled = !peer || !config || !!blocked;
      manage.hidden = !blocked || !onManage;
      if (blocked) setText(help, `No eligible tools. ${onManage ? "Set permissions" : "Show tools"} starts ${config.name}. Turn on Allow and Always allow for tools you trust.`);
      else setText(help, !servers.length ? "Add or enable a server below. You can still revoke saved access."
        : `Preview starts ${config?.name || "the server"}. Only tools marked Allow and Always allow qualify. Nothing is shared until you confirm.`);
    }
  }

  function showTools(name, tools, peer, excluded) {
    const saved = new Set(peer.tools.filter((item) => item.server === name).map((item) => item.tool));
    const selectAll = el("input", { type: "checkbox", autocomplete: "off", onchange() {
      for (const row of checks) row.input.checked = selectAll.checked;
      sync();
    } });
    const count = el("span", { class: "muted" });
    const checks = tools.map(({ tool, description, stamp }) => {
      const input = el("input", { type: "checkbox", autocomplete: "off", "aria-label": `Share ${name}: ${tool}`, checked: saved.has(tool), onchange: sync });
      return { input, item: { server: name, tool, stamp }, node: el("label", { class: "check paired-mcp-row" }, input,
        el("span", {}, el("strong", { class: "mono", text: tool }), el("span", { class: "inline-note", text: description }))) };
    });
    const choices = () => checks.filter((row) => row.input.checked).map((row) => row.item);
    const apply = button("Save sharing", () => {
      if (list.contains(apply)) save(choices(), name, choices, excluded);
    }, "btn-primary");
    function sync() {
      const n = choices().length;
      selectAll.checked = n === checks.length;
      selectAll.indeterminate = n > 0 && !selectAll.checked;
      setText(count, `${n} of ${checks.length} selected`);
      apply.disabled = !n;
    }
    sync();
    actions.hidden = help.hidden = true;
    fill(list, note(`Saving replaces the selection from ${name} for ${who(peer)}.`), excluded && note(excluded),
      el("div", { class: "toolbar" }, el("label", { class: "check" }, selectAll, "Select all"), count),
      el("div", { class: "paired-mcp-options" }, checks.map((row) => row.node)),
      el("div", { class: "toolbar" }, apply, button("Cancel", () => {
        reset();
        setText(message, "");
        customize.focus();
      })));
    selectAll.focus();
  }

  async function start(shareAll) {
    const name = selected()?.name;
    const peer = recipient();
    const before = active();
    if (!before || busy || !name || !peer || all.disabled || actions.hidden) return;
    const version = generation;
    const current = () => active() === before && generation === version && recipient()?.id === peer.id && selected()?.name === name;
    let tools, excluded;
    busy = editor.inert = grants.inert = true;
    fill(list);
    setText(message, `Starting ${name}…`);
    try {
      const reply = await post(`${PATH}/preview`, { server: name, confirm: true }, { retryToken: false, timeout: 45000, shouldSend: current });
      if (!current()) return setText(message, "Preview expired. Review again.");
      if (reply?.server !== name || !unique(reply.tools, (item) => key(item?.tool) && typeof item.description === "string" &&
        text(item.stamp) && /^[0-9a-f]{64}$/.test(item.stamp), (item) => item.tool)) throw new Error();
      const { skipped = 0 } = reply;
      if (!Number.isSafeInteger(skipped) || skipped < 0) throw new Error();
      tools = reply.tools;
      excluded = skipped ? `${plural(skipped, "incompatible tool")} excluded from ${name}.` : "";
      setText(message, shareAll ? excluded : "");
    } catch (error) {
      if (current()) {
        manage.hidden = !onManage;
        setText(message, error.status === 409 && error.code === "paired_mcp"
          ? "Cannot preview these tools. Check the server and its permissions, then refresh."
          : failure(error, `Could not preview ${name}. Check the downstream server. No retry sent.`));
      } else setText(message, "Preview expired. Review again.");
      return;
    } finally {
      busy = editor.inert = grants.inert = false;
    }
    if (!tools.length) {
      manage.hidden = !onManage;
      setText(message, `No eligible tools. Check the permissions for ${name}.${excluded ? ` ${excluded}` : ""}`);
      if (onManage) manage.focus();
      return;
    }
    if (!shareAll) return showTools(name, tools, peer, excluded);
    const additions = tools.map(({ tool, stamp }) => ({ server: name, tool, stamp }));
    all.focus({ preventScroll: true });
    await save(additions, name, null, excluded);
  }

  async function save(additions, name, choices, excluded = "") {
    const before = active();
    const peer = recipient();
    const granting = additions.length > 0;
    if (!before || busy || !peer || (choices && !granting)) return;
    const version = generation;
    const current = () => active() === before && version === generation && recipient()?.id === peer.id &&
      (!granting || selected()?.name === name) && (!choices || JSON.stringify(choices()) === JSON.stringify(additions));
    // Replace one server only. Never send remote response fields back as a grant.
    const kept = name ? peer.tools.filter((item) => item.server !== name) : [];
    const tools = [...kept.map(({ server, tool }) => ({ server, tool })), ...additions];
    if (tools.length > 256) return setText(message, "Choose fewer tools. Each device can use up to 256 across all servers.");
    const title = granting ? "Save sharing" : "Revoke access";
    const question = granting ? `Allow ${who(peer)} to run ${describe(additions)} on this computer without asking each time? ` +
      `Tools can read or change data and send results to that device. Saving starts ${name} again to verify tools and replaces its selection.`
      : `Remove saved access for ${who(peer)} to ${name || "all MCP tools"} on this computer? The devices stay paired.`;
    const live = describe(kept.filter(shared));
    const held = describe(kept.filter(paused));
    const details = [question, excluded, live && `Still shared: ${live}.`, held && `Still paused: ${held}.`].filter(Boolean).join(" ");
    if (!await ask(`${title}?`, details, title)) return;
    if (busy || !current()) return setText(message, CHANGED);
    busy = editor.inert = grants.inert = true;
    setText(message, "Updating access…");
    try {
      const reply = await post(`${PATH}/share`, { device: peer.id, expected: peer.revision, tools, confirm: true },
        { retryToken: false, shouldSend: current, timeout: 45000 });
      if (reply?.ok !== true) throw new Error();
      setText(message, `${granting ? "Sharing saved" : "Access revoked"} for ${who(peer)}.${excluded ? ` ${excluded}` : ""}`);
    } catch (error) {
      setText(message, failure(error, "Could not confirm access. Refresh and check before trying again. No retry sent."));
    } finally {
      reset();
      busy = editor.inert = grants.inert = false;
      refresh();
    }
  }

  return {
    node, reset,
    share(name) {
      if (busy || !servers.some((row) => row.name === name)) return;
      server.node.value = name;
      if (peers.length === 1) target.node.value = peers[0].id;
      choose();
      node.scrollIntoView({ block: "center" });
      (recipient() ? server.node : target.node).focus({ preventScroll: true });
    },
    update(rows) {
      peers = rows;
      const count = peers.filter((peer) => peer.tools.some(shared)).length;
      const held = peers.filter((peer) => peer.tools.some(paused)).length;
      const label = count ? `Shared with ${plural(count, "device")}` : "Not sharing";
      const warning = held ? `Paused on ${plural(held, "device")}` : "";
      if (summary.textContent !== label + warning) fill(summary, badge(label, count ? "accent" : "outline"), warning && badge(warning, "warn"));
      target.options(peers.map((row) => [row.id, [who(row), ...counts(row.tools)].filter(Boolean).join(" · ")]), true);
      draw();
    },
    servers(rows) {
      servers = rows.filter((row) => key(row?.name) && !row.disabled && !row.is_self);
      server.options(servers.map(({ name }) => [name, name]), true);
      draw();
    },
  };
}

function toolNames(server, tools) {
  const mixed = tools.some(paused) && tools.some(shared);
  return el("span", { class: "paired-mcp-names" }, el("strong", { class: "mono", text: server }),
    el("span", { class: "mono muted", text: mixed ? `Shared: ${names(tools.filter(shared))}` : names(tools) }),
    mixed && el("span", { class: "mono", text: `Paused: ${names(tools.filter(paused))}` }));
}

function receiving(active, refresh) {
  const source = picker("Tool provider", "Choose a paired device", draw);
  const catalogue = el("div");
  const keys = el("div", { class: "paired-mcp-options" });
  const advanced = el("details", { class: "fold" }, el("summary", { text: "Server keys for qwen_agent" }),
    note("Copy a key for the servers list. Keys change when access changes."), keys);
  const info = note();
  const task = el("textarea", { class: "textarea", autocomplete: "off", rows: 2, placeholder: "What should the model do?", oninput: sync });
  const request = field("Task", task);
  const run = button("Run with tools", submit, "btn-primary");
  const cancel = button("Cancel run", stop);
  const message = status();
  const answer = el("div", { class: "paired-mcp-result" });
  const editor = el("div", { class: "paired-mcp-stack" }, source.node, catalogue, info, request.node);
  const node = el("section", { class: "paired-mcp-stack", "aria-labelledby": "paired-receive" },
    el("h3", { id: "paired-receive", text: "Use shared tools" }), editor,
    el("div", { class: "toolbar" }, run, cancel, message), answer, advanced);
  let sources = [];
  let model;
  let drawn;
  let generation = 0;
  let checks = [];
  let running;
  const chosen = () => sources.find((row) => row.id === source.node.value);
  const selection = () => checks.filter((row) => row.input.checked).map((row) => row.server);

  function sync() {
    const tooLong = new TextEncoder().encode(task.value).length > 16384;
    request.set(tooLong ? "Shorten the task to 16 KiB or less." : "");
    request.node.hidden = !checks.length || !model;
    run.hidden = editor.hidden || request.node.hidden;
    advanced.hidden = editor.hidden || !checks.length;
    run.disabled = !!running || run.hidden || !selection().length || !task.value.trim() || tooLong;
    editor.inert = !!running;
    cancel.hidden = !running;
  }

  function draw() {
    const row = chosen();
    const shape = JSON.stringify([row, !sources.length]);
    if (shape !== drawn) {
      drawn = shape;
      generation++;
      checks = [];
      fill(catalogue);
      fill(keys);
      advanced.open = false;
      if (row && !row.online && !row.waiting) {
        fill(catalogue, note("This device may be unreachable or running an older version. Open Neura there, check for updates and refresh."));
      } else if (row && (row.waiting || !row.revision || !row.tools.length)) {
        fill(catalogue, note(`No shared tools. On ${row.name}, open MCP, click Share tools on a server, select this computer, then click Share all eligible and confirm.`));
      } else if (row) {
        const grouped = groups(row.tools);
        const servers = grouped.map(([server, names]) => {
          const input = el("input", { type: "checkbox", autocomplete: "off", checked: grouped.length === 1,
            "aria-label": `Use ${server} from ${who(row)}`, onchange: sync });
          checks.push({ server, input });
          const value = `paired:${row.id}:${row.revision}:${server}`;
          keys.append(el("div", { class: "toolbar paired-mcp-row" }, el("span", { class: "mono", text: server }),
            copyButton(value, `Copy server key for ${server}`)));
          return el("label", { class: "check paired-mcp-row" }, input, toolNames(server, names));
        });
        fill(catalogue, servers.length > 1 && note("Select servers for this run."), el("div", { class: "paired-mcp-options" }, servers));
      } else if (!sources.length) {
        fill(catalogue, note("No paired providers yet. Share tools from MCP on the other computer."));
      }
    }
    source.node.hidden = !sources.length;
    info.hidden = !checks.length;
    if (model) setText(info, `Local model · ${model}`);
    else if (!info.querySelector("a")) fill(info, "Wait for a free model or start a verified managed model with tools on this computer in ", local(), ". No fallback model is used.");
    sync();
  }

  function stop() {
    if (!running) return;
    running.abort();
    running = null;
    setText(message, "Cancelled. Calls already sent may still finish. Check activity before running again.");
    sync();
    if (!run.hidden) run.focus();
    refresh();
  }

  async function submit() {
    const before = active();
    const row = chosen();
    const version = generation;
    sync();
    if (!before || !row || run.disabled) return;
    const servers = selection();
    const body = { device: row.id, revision: row.revision, servers, task: task.value, model, confirm: true };
    const tools = describe(row.tools.filter((item) => servers.includes(item.server)));
    const current = () => active() === before && version === generation && row.id === source.node.value &&
      task.value === body.task && model === body.model && JSON.stringify(selection()) === JSON.stringify(servers);
    if (!await ask("Run with tools?", `Your task and tool results go to ${model} on this computer. It can send arguments, including ` +
      `parts of your task, to ${who(row)} and run these tools without further confirmation: ${tools}. ` +
      "Tools can read or change data. No other servers or fallback model will be used.", "Run with tools")) return;
    if (running || !current()) return setText(message, CHANGED);
    const controller = new AbortController();
    running = controller;
    fill(answer);
    setText(message, `Running with ${who(row)}…`);
    sync();
    cancel.focus();
    try {
      const reply = await post(`${PATH}/run`, body, { signal: controller.signal, timeout: 600000, retryToken: false,
        shouldSend: () => running === controller && current() });
      if (running !== controller) return;
      if (typeof reply?.answer !== "string" || !Array.isArray(reply.calls) || !reply.calls.every(text)) throw new Error();
      fill(answer, el("strong", { text: `${body.model} · ${who(row)}` }),
        el("div", { class: "inline-note", text: reply.calls.length ? `Calls: ${reply.calls.join(", ")}` : "No tools called" }),
        el("div", { class: "paired-mcp-answer", tabindex: "0", text: reply.answer || "No answer returned." }));
      setText(message, "Run complete.");
    } catch (error) {
      if (running === controller) setText(message, failure(error, "No answer. Some tools may have run. Check activity. No retry sent."));
    } finally {
      if (running === controller) {
        running = null;
        const focused = document.activeElement === cancel;
        sync();
        if (focused && !run.hidden) run.focus();
        refresh();
      }
    }
  }

  return {
    node,
    unsaved: () => text(task.value),
    available(value) {
      if (editor.hidden === value) {
        editor.hidden = !value;
        sync();
      }
      return !!running || !!answer.childElementCount;
    },
    update(data) {
      if (model !== data.model) generation++;
      model = data.model;
      // An inbound peer without a current offer is not necessarily offline.
      const inbound = new Set(data.peers.filter((peer) => peer.direction === "inbound").map((peer) => peer.id));
      sources = data.sources.map((row) => ({ ...row, waiting: !row.online && inbound.has(row.id) }));
      source.options(sources.map((row) => {
        const state = row.online ? `Online · ${plural(row.tools.length, "tool")}` : row.waiting ? "Waiting for sharing" : "Unavailable";
        return [row.id, `${who(row)} · ${state}`];
      }), true);
      draw();
    },
  };
}

function activity(rows) {
  return rows.filter((row) => text(row?.name) && text(row.device) && key(row.server) && key(row.tool) &&
    Number.isFinite(row.at) && Number.isFinite(row.duration_ms) && ["sent", "served"].includes(row.direction) &&
    ["ok", "error"].includes(row.status)).map((row) => el("div", { class: "toolbar paired-mcp-row" },
    el("span", { class: "muted", text: fmtTime(row.at) }), row.direction === "sent" ? "Sent to" : "Served for",
    el("bdi", { text: who({ name: row.name, id: row.device }) }), el("span", { class: "mono", text: `${row.server}: ${row.tool}` }),
    el("span", { class: "spacer" }), fmtDuration(row.duration_ms), row.status === "ok" ? badge("OK", "ok") : badge("Error", "bad")));
}

export function createPairedMcp({ onManage, onPeers } = {}) {
  const node = el("section", { class: "card paired-mcp", "aria-label": "Paired MCP tools" });
  if (!globalThis.location || !onThisComputer()) {
    node.append(el("h3", { text: "Share MCP tools" }), note(LOCAL));
    return { node, show() {}, hide() { onPeers?.([]); }, servers() {}, changed() {}, share() {}, unsaved: () => false };
  }
  let revision = 1;
  let ready = false;
  let previous;
  const active = () => ready && watch.active && !document.hidden && onThisComputer() ? revision : null;
  const reload = button("Refresh tools", () => watch.now());
  const state = status();
  state.tabIndex = -1;
  let pendingServer;
  function refreshSharing() {
    revision++;
    ready = false;
    owner.node.inert = true;
    watch.now();
  }
  const owner = sharing(active, refreshSharing, onManage);
  const client = receiving(active, () => watch.now());
  const panes = el("div", { class: "paired-mcp-panes", hidden: true }, owner.node, client.node);
  const empty = el("p", { class: "panel-sub", hidden: true }, "Sharing is off. Pair computers in ", local(), " → Devices, then return here to share MCP tools.");
  const recent = el("div", { class: "paired-mcp-options", tabindex: "0", role: "region", "aria-label": "Recent tool calls" });
  const log = el("details", { class: "fold", hidden: true }, el("summary", { text: "Tool activity" }), recent);
  node.append(el("div", { class: "toolbar" }, el("strong", { text: "Paired devices" }), state, el("span", { class: "spacer" }), reload), empty, panes, log);

  function showPanes(value) {
    if (!value) owner.reset();
    owner.node.hidden = !value;
    const result = client.available(value);
    panes.hidden = !value && !result;
  }

  const watch = poller(async () => {
    if (document.hidden || !onThisComputer()) return;
    const attempt = revision;
    reload.disabled = true;
    if (!ready) setText(state, "Checking tools…");
    try {
      const data = await get(PATH);
      if (attempt !== revision) return;
      if (!valid(data)) throw new Error();
      owner.update(data.peers);
      client.update(data);
      empty.hidden = !!(data.peers.length || data.sources.length);
      showPanes(empty.hidden);
      const shape = JSON.stringify(data.activity);
      if (previous !== shape) {
        previous = shape;
        const rows = activity(data.activity);
        fill(recent, rows.length ? rows : note("No tool calls yet."));
      }
      log.hidden = panes.hidden && !data.activity.length;
      ready = true;
      owner.node.inert = false;
      if (pendingServer && active() && document.activeElement === state) {
        if (empty.hidden) owner.share(pendingServer);
        else empty.querySelector("a").focus();
      }
      pendingServer = null;
      setText(state, "");
      onPeers?.(data.peers);
    } catch (error) {
      if (attempt !== revision) return;
      revision++;
      ready = false;
      pendingServer = null;
      showPanes(false);
      empty.hidden = log.hidden = true;
      setText(state, failure(error, "Could not check sharing. Refresh tools to try again."));
      onPeers?.([]);
    } finally {
      reload.disabled = false;
    }
  }, () => ready ? 10000 : 60000);

  return {
    node, servers: owner.servers, show: watch.start, unsaved: client.unsaved,
    changed() {
      owner.reset();
      owner.node.hidden = true;
      refreshSharing();
    },
    share(name) {
      if (!watch.active || document.hidden || !onThisComputer()) return;
      if (active() && empty.hidden) return owner.share(name);
      node.scrollIntoView({ block: "center" });
      if (!ready && reload.disabled) {
        pendingServer = name;
        state.focus({ preventScroll: true });
      } else (empty.hidden ? reload : empty.querySelector("a")).focus({ preventScroll: true });
    },
    hide() {
      watch.stop();
      pendingServer = null;
      revision++;
      ready = false;
      showPanes(false);
      onPeers?.([]);
    },
  };
}
