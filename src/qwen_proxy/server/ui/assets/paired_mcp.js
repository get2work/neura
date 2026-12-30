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
const device = (row) => text(row?.id) && /^d-[0-9a-f]{32}$/.test(row.id) && text(row.name) &&
  (row.revision === null || text(row.revision) && /^[0-9a-f]{32}$/.test(row.revision)) &&
  unique(row.tools, (item) => key(item?.server) && key(item.tool), (item) => `${item.server}:${item.tool}`);

function valid(data) {
  return unique(data?.peers, (row) => device(row) && ["inbound", "outbound"].includes(row.direction), (row) => row.id) &&
    unique(data.sources, (row) => device(row) && typeof row.online === "boolean", (row) => row.id) &&
    Array.isArray(data.activity) && (data.model === null || text(data.model));
}

function failure(error, advice) {
  if (error.code === "bad_ui_token") return "Neura restarted. Refresh the page and review again. No retry sent.";
  if (error.status === 403) return `Access denied. ${LOCAL}`;
  if (error.status === 404) return "Check access and update Neura on both computers.";
  if (error.code === "mcp_preview") return "Cannot verify eligible tools. Check Allowed and Always allow under Show tools below.";
  if (error.status === 409) return "The device, tools or model changed. Refresh and review again. No retry sent.";
  return advice;
}

function groups(tools) {
  const byServer = new Map();
  for (const { server, tool } of tools) {
    if (!byServer.has(server)) byServer.set(server, []);
    byServer.get(server).push(tool);
  }
  return [...byServer];
}

const describe = (tools) => groups(tools).map(([name, names]) => `${name}: ${names.join(", ")}`).join("; ");

// Do not replace a focused select or silently switch devices when refreshing the roster.
function picker(label, placeholder, change) {
  const node = el("select", { class: "select", "aria-label": label, autocomplete: "off", onchange: change });
  let drawn;
  function options(rows, single = false) {
    const shape = JSON.stringify(rows);
    if (drawn === shape) return;
    const value = !drawn && single && rows.length === 1 ? rows[0][0] : node.value;
    drawn = shape;
    fill(node, el("option", { value: "", text: placeholder }), rows.map(([id, title]) => el("option", { value: id, text: title })));
    node.value = rows.some(([id]) => value === id) ? value : "";
  }
  return { node, options };
}

function sharing(active, refresh) {
  const target = picker("Share with device", "Choose recipient", choose);
  const server = picker("Downstream server", "Choose server", choose);
  const summary = el("span");
  const preview = button("Preview tools", start);
  const grants = el("div", { class: "paired-mcp-options" });
  const list = el("div");
  const help = note();
  const message = status();
  const editor = el("div", { class: "paired-mcp-stack" }, target.node, grants,
    el("div", { class: "toolbar" }, server.node, preview), help, list);
  const node = el("section", { class: "paired-mcp-stack", "aria-labelledby": "paired-share" },
    el("div", { class: "toolbar" }, el("h3", { id: "paired-share", text: "Share MCP tools" }), summary),
    note("Off by default. Grant access to specific tools on this computer, separately from Qwen and local models."), editor, message);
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

  function draw() {
    const peer = recipient();
    const shape = JSON.stringify([peer, selected()]);
    if (shape !== drawn) {
      drawn = shape;
      generation++;
      fill(list);
      fill(grants);
      grants.hidden = !peer;
      if (peer) {
        const grouped = groups(peer.tools);
        grants.append(el("div", { class: "toolbar" }, peer.tools.length ? badge(`${plural(peer.tools.length, "tool")} shared`, "accent") : badge("Off", "outline"),
          grouped.length > 1 && button("Revoke all", (event) => {
            if (grants.contains(event.target)) save([], null);
          }, "btn-danger")));
        for (const [name, tools] of grouped) {
          const revoke = button("Revoke", () => {
            if (grants.contains(revoke)) save([], name);
          }, "btn-danger");
          revoke.setAttribute("aria-label", `Revoke ${name} · ${who(peer)}`);
          grants.append(el("div", { class: "toolbar paired-mcp-row" }, toolNames(name, tools), revoke));
        }
      }
    }
    target.node.disabled = !peers.length;
    server.node.disabled = !peer || !servers.length;
    const blocked = selected()?.auto_approve?.length === 0;
    preview.disabled = !peer || !selected() || blocked;
    setText(help, blocked ? "Under Show tools below, mark trusted tools Allowed and Always allow before previewing."
      : servers.length ? "Preview starts the selected server. Only tools marked Allowed and Always allow can be shared."
        : "Add or enable a downstream server below to preview tools. Saved access can still be revoked here.");
  }

  function showTools(name, tools) {
    const checks = tools.map(({ tool, description, stamp }) => {
      const input = el("input", { type: "checkbox", autocomplete: "off", "aria-label": `Share ${name}: ${tool}`, onchange: sync });
      return { input, item: { server: name, tool, stamp }, node: el("label", { class: "check paired-mcp-row" }, input,
        el("span", {}, el("strong", { class: "mono", text: tool }), el("span", { class: "inline-note", text: description }))) };
    });
    const choices = () => checks.filter((row) => row.input.checked).map((row) => row.item);
    const apply = button("Save sharing", () => {
      if (list.contains(apply)) save(choices(), name, choices);
    }, "btn-primary");
    function sync() {
      apply.disabled = !choices().length;
    }
    sync();
    fill(list, tools.length ? [note(`Select every tool to share from ${name}. This replaces that server’s selection.`),
      el("div", { class: "paired-mcp-options" }, checks.map((row) => row.node)), apply]
      : note("No eligible tools. Check Allowed and Always allow under Show tools below."));
  }

  async function start() {
    const name = selected()?.name;
    const peer = recipient();
    const before = active();
    if (!before || busy || !name || !peer || preview.disabled) return;
    const version = generation;
    const current = () => active() === before && generation === version && recipient()?.id === peer.id && selected()?.name === name;
    if (!await ask("Start server?", `Start ${name} on this computer to preview its eligible tools? This does not share them.`, "Start and preview")) return;
    if (busy || !current()) return setText(message, CHANGED);
    busy = editor.inert = true;
    fill(list);
    setText(message, `Starting ${name}…`);
    try {
      const reply = await post(`${PATH}/preview`, { server: name, confirm: true }, { retryToken: false, timeout: 45000, shouldSend: current });
      if (!current()) return setText(message, "Preview expired. Review again.");
      if (reply?.server !== name || !unique(reply.tools, (item) => key(item?.tool) && typeof item.description === "string" &&
        text(item.stamp) && /^[0-9a-f]{64}$/.test(item.stamp), (item) => item.tool)) throw new Error();
      showTools(name, reply.tools);
      setText(message, "");
    } catch (error) {
      setText(message, failure(error, `Could not preview ${name}. Check the downstream server. No retry sent.`));
    } finally {
      busy = editor.inert = false;
    }
  }

  async function save(additions, name, choices) {
    const before = active();
    const peer = recipient();
    if (!before || busy || !peer || (choices && !additions.length)) return;
    const version = generation;
    const current = () => active() === before && version === generation && recipient()?.id === peer.id &&
      (!choices || selected()?.name === name && JSON.stringify(choices()) === JSON.stringify(additions));
    // Replace one server only. Never send remote response fields back as a grant.
    const kept = name ? peer.tools.filter((item) => item.server !== name).map(({ server, tool }) => ({ server, tool })) : [];
    const tools = [...kept, ...additions];
    if (tools.length > 256) return setText(message, "Choose fewer tools. Each device can use up to 256 across all servers.");
    const title = choices ? "Save sharing" : "Revoke access";
    const question = choices ? `Allow ${who(peer)} to run ${describe(additions)} on this computer without asking each time? ` +
      `Tools can read or change data and send results to that device. Saving starts ${name} again to verify tools and replaces its selection.`
      : `Stop ${who(peer)} from using ${name || "all shared MCP tools"} on this computer? The devices stay paired.`;
    if (!await ask(`${title}?`, question + (kept.length ? ` Still shared: ${describe(kept)}.` : ""), title)) return;
    if (busy || !current()) return setText(message, CHANGED);
    busy = editor.inert = true;
    setText(message, "Updating access…");
    try {
      const reply = await post(`${PATH}/share`, { device: peer.id, expected: peer.revision, tools, confirm: true },
        { retryToken: false, shouldSend: current, timeout: 45000 });
      if (reply?.ok !== true) throw new Error();
      setText(message, `${choices ? "Sharing saved" : "Access revoked"} for ${who(peer)}.`);
    } catch (error) {
      setText(message, failure(error, "Could not confirm access. Refresh and check before trying again. No retry sent."));
    } finally {
      generation++;
      fill(list);
      busy = editor.inert = false;
      refresh();
    }
  }

  return {
    node,
    update(rows) {
      peers = rows;
      const count = peers.filter((peer) => peer.tools.length).length;
      const label = count ? `Shared with ${plural(count, "device")}` : "Off";
      if (summary.textContent !== label) fill(summary, badge(label, count ? "accent" : "outline"));
      target.options(peers.map((row) => [row.id, `${who(row)} · ${row.tools.length ? plural(row.tools.length, "tool") : "Off"}`]));
      draw();
    },
    servers(rows) {
      servers = rows.filter((row) => key(row?.name) && !row.disabled && !row.is_self);
      server.options(servers.map(({ name }) => [name, name]));
      draw();
    },
  };
}

function toolNames(server, tools) {
  return el("span", { class: "paired-mcp-names" }, el("strong", { class: "mono", text: server }),
    el("span", { class: "mono muted", text: tools.join(", ") }));
}

function receiving(active, refresh) {
  const source = picker("Tool provider", "Choose a paired device", draw);
  const catalogue = el("div");
  const info = note();
  const task = el("textarea", { class: "textarea", autocomplete: "off", rows: 2, placeholder: "What should the model do?", oninput: sync });
  const request = field("Task", task);
  const run = button("Run with tools", submit, "btn-primary");
  const cancel = button("Cancel run", stop);
  const message = status();
  const answer = el("div", { class: "paired-mcp-result" });
  const editor = el("div", { class: "paired-mcp-stack" }, source.node, catalogue, info, request.node);
  const node = el("section", { class: "paired-mcp-stack", "aria-labelledby": "paired-receive" },
    el("h3", { id: "paired-receive", text: "Tools from paired devices" }), editor,
    el("div", { class: "toolbar" }, run, cancel, message), answer);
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
      if (row && !row.online) {
        fill(catalogue, badge("Offline", "warn"), note("Wake this device and open Neura there, then refresh."));
      } else if (row && (!row.revision || !row.tools.length)) {
        fill(catalogue, badge("Online", "ok"), note("No shared tools. Open MCP on that device and choose Share MCP tools."));
      } else if (row) {
        const servers = groups(row.tools).map(([server, names]) => {
          const input = el("input", { type: "checkbox", autocomplete: "off", "aria-label": `Use ${server} from ${who(row)}`, onchange: sync });
          checks.push({ server, input });
          const value = `paired:${row.id}:${row.revision}:${server}`;
          return el("div", { class: "toolbar paired-mcp-row" }, el("label", { class: "check" }, input, toolNames(server, names)),
            copyButton(value, `Copy server key for ${server}`));
        });
        fill(catalogue, el("div", { class: "toolbar" }, badge("Online", "ok"), "Select servers for this run."),
          el("div", { class: "paired-mcp-options" }, servers),
          el("p", { class: "inline-note" }, "Copy a server key for ", el("code", { text: "qwen_agent" }), " → servers. Keys change when access changes."));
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
      sources = data.sources;
      source.options(sources.map((row) => [row.id,
        `${who(row)} · ${row.online ? `Online · ${plural(row.tools.length, "tool")}` : "Offline"}`]), true);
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

export function createPairedMcp() {
  const node = el("section", { class: "card paired-mcp", "aria-label": "Paired MCP tools" });
  if (!globalThis.location || !onThisComputer()) {
    node.append(el("h3", { text: "Share MCP tools" }), note(LOCAL));
    return { node, show() {}, hide() {}, servers() {}, unsaved: () => false };
  }
  let revision = 1;
  let ready = false;
  let previous;
  const active = () => ready && watch.active && !document.hidden && onThisComputer() ? revision : null;
  const reload = button("Refresh tools", () => watch.now());
  const state = status();
  const owner = sharing(active, () => {
    revision++;
    ready = false;
    owner.node.inert = true;
    watch.now();
  });
  const client = receiving(active, () => watch.now());
  const panes = el("div", { class: "paired-mcp-panes", hidden: true }, owner.node, client.node);
  const empty = el("p", { class: "panel-sub", hidden: true }, "Sharing is off. Pair computers in ", local(), " → Devices, then return here to share MCP tools.");
  const recent = el("div", { class: "paired-mcp-options", tabindex: "0", role: "region", "aria-label": "Recent tool calls" });
  const log = el("details", { class: "fold", hidden: true }, el("summary", { text: "Tool activity" }), recent);
  node.append(el("div", { class: "toolbar" }, el("strong", { text: "Paired devices" }), state, el("span", { class: "spacer" }), reload), empty, panes, log);

  function showPanes(value) {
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
      setText(state, "");
    } catch (error) {
      if (attempt !== revision) return;
      revision++;
      ready = false;
      showPanes(false);
      empty.hidden = log.hidden = true;
      setText(state, failure(error, "Could not check sharing. Refresh tools to try again."));
    } finally {
      reload.disabled = false;
    }
  }, () => ready ? 10000 : 60000);

  return {
    node, servers: owner.servers, show: watch.start, unsaved: client.unsaved,
    hide() {
      watch.stop();
      revision++;
      ready = false;
      showPanes(false);
    },
  };
}
