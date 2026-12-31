// MCP tab: configured servers, tool permissions and paired sharing.

import { get, post, seg } from "./api.js";
import { el, setText, stateBox, badge, toggle, fmtTime, plural, fill } from "./dom.js";
import { ask } from "./asking.js";
import { onThisComputer } from "./offline.js";
import { openServerForm, openServerDelete, openImport } from "./mcp_form.js";
import { endpoint } from "./connections.js";
import { createPairedMcp } from "./paired_mcp.js";
import { createMcpTransfer } from "./mcp_transfer.js";

const TOOLS_TIMEOUT = 45000;
const revision = (value) => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);

function checkTools(server, { tools, revision: version }) {
  if (!Array.isArray(tools) || (version !== undefined && !revision(version))) throw new Error("Invalid tool list. Refresh and review again.");
  const names = new Set();
  for (const tool of tools) {
    const name = tool?.name;
    if (typeof name !== "string" || !name || name.trim() !== name || /[*\p{Cc}\p{Cf}]/u.test(name) ||
        typeof tool.allowed !== "boolean" || typeof tool.auto !== "boolean") throw new Error("Invalid tool name or permissions.");
    // The manager also recognizes server__tool aliases when reading saved permissions.
    tool.alias = `${server}__${name}`.replace(/[^A-Za-z0-9_-]/gu, "_").slice(0, 64);
    if (names.has(name) || names.has(tool.alias)) throw new Error(`Duplicate tool name or alias: ${name}. Permissions cannot be set separately.`);
    names.add(name);
    names.add(tool.alias);
  }
}

// Prefixes only group the display. Permission changes always use the original, exact names.
function categories(tools) {
  const groups = new Map();
  const other = [];
  for (const tool of tools) {
    const prefix = /^([^:./_-]+)[:./_-]+./u.exec(tool.name)?.[1];
    if (!groups.has(prefix)) groups.set(prefix, []);
    groups.get(prefix).push(tool);
  }
  for (const [prefix, rows] of groups) {
    if (!prefix || rows.length < 2) {
      other.push(...rows);
      groups.delete(prefix);
    }
  }
  if (!groups.size) return [[null, tools]];
  if (other.length) groups.set(groups.has("Other") ? "Other / unmatched" : "Other", other);
  return [...groups];
}

export function createMcp(panel) {
  const updated = el("span", { class: "muted small" });
  const refresh = el("button", { class: "btn", type: "button", text: "Refresh", onclick: () => load() });
  const add = el("button", { class: "btn btn-primary", type: "button", text: "Add server", onclick: () => openServerForm(null, saved) });
  const importButton = el("button", { class: "btn", type: "button", text: "Import from Claude Code", onclick: () => openImport(saved) });
  const state = stateBox();
  const warning = el("div", { class: "callout", role: "note", hidden: true });
  const pathNote = el("p", { class: "muted small" });
  const list = el("div", { class: "servers" });

  const local = globalThis.location && onThisComputer();
  const copies = createMcpTransfer(saved);
  const paired = createPairedMcp({ onManage: manage, onPeers: copies.peers });
  const incoming = endpoint("Local MCP");
  const hint = el("p", { class: "panel-sub" });
  const offered = el("p", { class: "panel-sub" }, "Tools: ", el("code", { text: "ask_qwen" }), ", ",
    el("code", { text: "list_qwen_models" }), ", ", el("code", { text: "qwen_agent" }));
  function updateEndpoint(url) {
    incoming.update(url);
    offered.hidden = typeof url !== "string" || !url.trim();
    setText(hint, !offered.hidden ? "Use this URL in a Streamable HTTP client on this computer."
      : url === null ? "Local MCP requires a loopback address and the qwen-proxy[mcp] extra." : "No local MCP URL reported by this server.");
  }
  updateEndpoint();
  panel.append(
    el("div", { class: "panel-head" }, el("h2", { text: "MCP" })),
    copies.node,
    el("div", { class: "panel-head" },
      el("div", { class: "panel-title" }, el("h3", { text: "Downstream servers" }),
        local ? el("p", { class: "panel-sub" }, el("strong", { text: "Share" }), " sends a copy with all tools. ",
          el("strong", { text: "Share tools" }), " lets a paired device run always-allowed tools here.")
          : el("p", { class: "panel-sub", text: "Open Neura directly on this computer to share a server." })),
      el("span", { class: "spacer" }), updated, el("div", { class: "toolbar" }, add, importButton, refresh)),
    warning, pathNote, state.node, list, paired.node,
    el("section", { class: "card mcp-incoming", "aria-labelledby": "mcp-incoming-title" },
      el("h3", { id: "mcp-incoming-title", text: "Incoming connections" }), hint,
      el("dl", { class: "endpoints" }, incoming.node), offered,
      el("p", { class: "panel-sub" }, "Call ", el("code", { text: "qwen_agent" }), " with a task and a model from ",
        el("a", { class: "btn-link", href: "#models", text: "Models" }), ", for example ", el("code", { text: "qwen3-max" }),
        ". For local inference, pass the exact model ID starting with ", el("code", { text: "local/" }), " to ",
        el("code", { text: "ask_qwen" }), " or ", el("code", { text: "qwen_agent" }),
        " without a project, thinking or search flags. Only always-allowed tools can be used by qwen_agent. Tool results go to the selected model. Allow only tools you trust.")),
  );

  const cards = new Map();
  let hasData = false;
  let active = false;
  let generation = 0;
  let writing = false;
  let reload = false;

  function summary(server) {
    const auto = Array.isArray(server.auto_approve) ? server.auto_approve.length : 0;
    const allowed = server.allowed_tools === null || server.allowed_tools === undefined
      ? "all tools allowed"
      : `${plural(server.allowed_tools.length, "tool")} allowed`;
    return `${allowed}, ${auto} always allowed`;
  }

  function card(server) {
    const name = server.name;
    const id = `mcp-${seg(name)}`;
    const c = { server };
    c.title = el("span", { class: "server-name mono", text: name });
    c.badges = el("span", { class: "chips" });
    c.target = el("span", { class: "trunc mono" });
    c.meta = el("span");
    c.timeout = el("span");
    c.error = el("div", { class: "server-body inline-error", role: "alert" });
    c.saving = el("div", { class: "server-body inline-note", role: "status", hidden: true },
      el("span", { class: "spinner", "aria-hidden": "true" }), " Checking and saving permissions…");
    c.enabled = toggle(`Enable ${name}`, !server.disabled, () => change(c, { disabled: !c.enabled.checked }, c.enabled));
    c.enabledLabel = el("span", { class: "small" });
    c.body = el("div", { class: "server-body", id: `${id}-tools`, hidden: true });
    c.toolsButton = el("button", {
      class: "btn btn-small", type: "button", "aria-expanded": "false", "aria-controls": `${id}-tools`,
      text: "Show tools", onclick: () => toggleTools(c),
    });
    if (local && /^[A-Za-z0-9_.-]{1,64}$/.test(name)) {
      c.share = el("button", { class: "btn btn-small btn-primary", type: "button", text: "Share", "aria-label": `Share ${name}`,
        title: "Send a copy with all tools to a paired device", onclick() {
          const before = generation;
          const config = c.server;
          copies.share(name, () => before === generation && cards.get(name) === c && c.server === config &&
            !c.share.hidden && !c.share.disabled && !list.inert);
        } });
      c.shareTools = el("button", { class: "btn btn-small", type: "button", text: "Share tools", "aria-label": `Share tools from ${name}`,
        title: "Allow a paired device to call tools on this computer", onclick: () => paired.share(name) });
    }
    const edit = el("button", { class: "btn btn-small", type: "button", text: "Edit", "aria-label": `Edit ${name}`, onclick: () => openServerForm(c.server, () => forget(c)) });
    const remove = el("button", { class: "btn btn-small btn-danger", type: "button", text: "Delete", "aria-label": `Delete ${name}`, onclick: () => openServerDelete(c.server, () => forget(c)) });
    c.node = el("article", { class: "server", "aria-label": `MCP server ${name}` },
      el("div", { class: "group-head server-head" },
        el("div", { class: "server-title" }, c.title, c.badges),
        el("div", { class: "server-side" }, el("label", { class: "check" }, c.enabled, c.enabledLabel), c.toolsButton, c.share, c.shareTools, edit, remove),
        el("div", { class: "server-meta" }, c.target, c.timeout, c.meta)),
      c.error, c.saving, c.body);
    show(c, server);
    return c;
  }

  function show(c, server) {
    c.server = server;
    fill(c.badges,
      badge(server.transport ?? "unknown", "outline"),
      server.is_self ? badge("this proxy", "accent", "Neura's own MCP server") : null);
    setText(c.target, server.target ?? "");
    c.target.title = server.target ?? "";
    setText(c.timeout, server.timeout ? `timeout ${server.timeout} s` : "");
    setText(c.meta, summary(server));
    c.enabled.checked = !server.disabled;
    if (c.share) {
      c.share.hidden = Boolean(server.is_self);
      c.shareTools.hidden = Boolean(server.disabled || server.is_self);
    }
    setText(c.enabledLabel, server.disabled ? "Off" : "On");
    c.node.classList.toggle("is-disabled", Boolean(server.disabled));
  }

  function saved() {
    paired.changed();
    load();
  }

  // After an edit or delete the card is rebuilt from the list: its name, transport and tools may all have changed.
  function forget(c) {
    c.node.remove();
    cards.delete(c.server.name);
    paired.servers([...cards.values()].map((item) => item.server));
    saved();
  }

  function lock(value) {
    writing = refresh.disabled = add.disabled = importButton.disabled = value;
    for (const node of list.querySelectorAll("button, input")) node.disabled = value;
    for (const card of cards.values()) syncTools(card);
  }

  async function change(c, body, input, question) {
    const { name } = c.server;
    const before = generation;
    const current = () => active && !document.hidden && before === generation && cards.get(name) === c && c.node.contains(input);
    if (!current() || writing || refresh.disabled || list.inert || input.disabled) return;
    const focused = document.activeElement === input;
    const serverBefore = c.server;
    if (question && !await ask("Always allow tools?", question, "Always allow")) return;
    if (!current() || writing || serverBefore !== c.server) return;
    setText(c.error, "");
    c.saving.hidden = body.disabled !== undefined;
    lock(true);
    try {
      const result = await post(`/mcp/${seg(name)}`, body, { timeout: TOOLS_TIMEOUT, retryToken: false, shouldSend: current });
      if (!current()) return;
      if (result?.name !== name || (body.revision && (!revision(result.revision) || !Array.isArray(result.auto_approve) ||
          !(result.allowed_tools === null || Array.isArray(result.allowed_tools))))) throw new Error("Incomplete permission update.");
      const { revision: version, ...server } = result;
      show(c, server);
      if (body.disabled !== undefined) closeTools(c);
      else {
        c.revision = version;
        const allowed = new Set(server.allowed_tools);
        const auto = new Set(server.auto_approve);
        for (const tool of c.tools) {
          tool.allowed = server.allowed_tools == null || allowed.has(tool.name) || allowed.has(tool.alias);
          tool.auto = auto.has(tool.name) || auto.has(tool.alias);
        }
      }
      paired.servers([...cards.values()].map((item) => item.server));
    } catch (error) {
      if (!current()) return;
      closeTools(c);
      c.enabled.checked = !c.server.disabled;
      const reason = error.code === "bad_ui_token" ? "Neura restarted." : error.message;
      setText(c.error, `Could not confirm the change to ${name}: ${reason} Review again. No retry sent.`);
      reload = true;
    } finally {
      // Even a permission change on a different tool can pause sharing for the whole server.
      paired.changed();
      c.saving.hidden = true;
      lock(false);
      if (reload && active) load();
      else if (focused && current() && !input.disabled) input.focus({ preventScroll: true });
    }
  }

  function manage(name) {
    const c = cards.get(name);
    if (!active || list.inert || refresh.disabled || !c || c.shareTools?.hidden) return;
    c.toolsButton.focus({ preventScroll: true });
    c.node.scrollIntoView({ block: "start" });
    if (c.body.hidden) toggleTools(c, true);
    else focusPermission(c);
  }

  function focusPermission(c) {
    const first = c.tools?.find((tool) => tool.allowed);
    const input = c.groups?.[first ? 1 : 0]?.input ?? first?.autoInput ?? c.tools?.[0]?.allowInput;
    if (input && !input.disabled) input.focus({ preventScroll: true });
  }

  function closeTools(c) {
    c.tools = c.groups = c.revision = null;
    setText(c.meta, summary(c.server));
    c.body.hidden = true;
    fill(c.body);
    c.toolsButton.setAttribute("aria-expanded", "false");
    setText(c.toolsButton, "Show tools");
  }

  function toggleTools(c, focus = false) {
    if (!c.body.hidden) return closeTools(c);
    c.toolsButton.setAttribute("aria-expanded", "true");
    setText(c.toolsButton, "Hide tools");
    c.body.hidden = false;
    loadTools(c, focus);
  }

  async function loadTools(c, focus = false) {
    setText(c.error, "");
    const started = Date.now();
    const seconds = el("span", { text: "0 s" });
    const bar = el("div", { class: "track", role: "progressbar", "aria-label": `Listing the tools of ${c.server.name}` });
    fill(c.body, el("div", { class: "progress", role: "status" }, bar,
      el("span", {}, `Starting ${c.server.name} to list its tools. This can take up to 20 s: `, seconds)));
    const timer = setInterval(() => setText(seconds, `${Math.round((Date.now() - started) / 1000)} s`), 1000);
    const before = generation;
    const current = () => active && !document.hidden && before === generation && cards.get(c.server.name) === c && c.body.contains(bar);
    try {
      // Listing starts the server. Never do this automatically on refresh or after a failed edit.
      const data = await post(`/mcp/${seg(c.server.name)}/tools`, { bulk: true },
        { timeout: TOOLS_TIMEOUT, retryToken: false, shouldSend: current });
      if (!current()) return;
      if (data.ok !== true) throw new Error(data.error || "the server did not list its tools");
      checkTools(c.server.name, data);
      c.revision = data.revision;
      c.tools = data.tools;
      renderTools(c);
      if (focus && document.activeElement === c.toolsButton) focusPermission(c);
    } catch (error) {
      if (!current()) return;
      fill(c.body, el("div", { class: "state state-error", role: "alert" },
        el("div", { class: "state-title", text: `Could not list the tools of ${c.server.name}` }),
        el("div", { text: error.message }),
        el("button", { class: "btn", type: "button", text: "Try again", onclick: () => loadTools(c) })));
    } finally {
      clearInterval(timer);
    }
  }

  function renderTools(c) {
    if (!c.tools.length) {
      fill(c.body, el("div", { class: "state", text: "This server offers no tools." }));
      return;
    }
    c.groups = [];
    function heading(category, tools) {
      const cell = category ? "td" : "th";
      const scope = `${category ? `in ${category} ` : ""}on ${c.server.name}`;
      function control(label, field) {
        if (!c.revision) return el(cell, { text: label });
        const input = el("input", { type: "checkbox", autocomplete: "off", "aria-label": `${label} all ${scope}`,
          onchange: () => setTools(c, tools, field, input, true) });
        const count = el("span", { class: "mcp-count" });
        c.groups.push({ tools, field, input, count });
        return el(cell, {}, el("label", { class: "check" }, input, el("span", { text: `${label} all` }), count));
      }
      return el("tr", { class: "mcp-scope" },
        el(cell, {}, el("strong", { text: category || "All tools" }), el("span", { class: "cell-sub", text: plural(tools.length, "tool") })),
        control("Allow", "allowed"), control("Always allow", "auto_approve"));
    }
    function row(tool) {
      const { name, description } = tool;
      tool.allowInput = toggle(`Allow ${name}`, tool.allowed, () => setTools(c, [tool], "allowed", tool.allowInput));
      tool.autoInput = toggle(`Always allow ${name} without asking`, tool.auto, () => setTools(c, [tool], "auto_approve", tool.autoInput));
      return el("tr", {},
        el("td", {}, el("bdi", { class: "mono", text: name }), description && el("span", { class: "desc", title: description, text: description })),
        el("td", {}, tool.allowInput), el("td", {}, tool.autoInput));
    }
    const groups = c.revision ? categories(c.tools) : [[null, c.tools]];
    const table = el("table", { class: "mcp-tools", "aria-label": `Tools of ${c.server.name}` },
      el("thead", {}, heading(null, c.tools)),
      el("tbody", {}, groups.map(([name, tools]) => [name && heading(name, tools), tools.map(row)])));
    fill(c.body,
      el("p", { class: "muted small" }, "Choose ", el("strong", { text: "Allow" }), " first. ",
        el("strong", { text: "Always allow" }), " lets those tools run without asking."),
      el("div", { class: "table-wrap" }, table));
    syncTools(c);
  }

  function syncTools(c) {
    if (!c.tools?.length) return;
    const enabled = c.tools.filter((tool) => tool.allowed);
    setText(c.meta, `${enabled.length} of ${plural(c.tools.length, "tool")} allowed, ${enabled.filter((tool) => tool.auto).length} always allowed`);
    for (const tool of c.tools) {
      tool.allowInput.checked = tool.allowed;
      tool.allowInput.disabled = writing;
      tool.autoInput.checked = tool.allowed && tool.auto;
      tool.autoInput.disabled = writing || !tool.allowed;
    }
    for (const { tools, field, input, count } of c.groups) {
      const allowed = tools.filter((tool) => tool.allowed);
      const total = field === "allowed" ? tools.length : allowed.length;
      const checked = field === "allowed" ? allowed.length : allowed.filter((tool) => tool.auto).length;
      input.checked = total > 0 && checked === total;
      input.indeterminate = checked > 0 && checked < total;
      input.disabled = writing || !total;
      setText(count, `${checked}/${total}`);
    }
  }

  function setTools(c, tools, field, input, bulk = false) {
    const value = input.checked;
    syncTools(c);
    const selected = field === "allowed" ? tools : tools.filter((tool) => tool.allowed);
    if (!selected.length || (bulk && !c.revision)) return;
    const body = { [field]: Object.fromEntries(selected.map(({ name }) => [name, value])) };
    if (c.revision) body.revision = c.revision;
    // Older servers retain a blocked tool's auto approval when it is allowed again.
    const restore = !c.revision && field === "allowed" && selected.some((tool) => !tool.allowed && tool.auto);
    const confirm = value && (restore || (bulk && field === "auto_approve"));
    const question = confirm && `Allow ${c.server.name} to run ${plural(selected.length, "tool")} without asking? ` +
      `These tools can read or change data: ${selected.map((tool) => JSON.stringify(tool.name)).join(", ")}.`;
    change(c, body, input, question);
  }

  function render(data) {
    const servers = Array.isArray(data.servers) ? data.servers : [];
    paired.servers(servers);
    warning.hidden = !data.warning;
    setText(warning, data.warning ?? "");
    fill(pathNote, data.path
      ? el("span", {}, "Config ", el("span", { class: "mono", text: data.path }))
      : "");
    if (!servers.length) {
      list.replaceChildren();
      cards.clear();
      state.empty("No downstream servers configured", "Add one with \"Add server\", or import the ones Claude Code already uses.");
      return;
    }
    state.hide();
    const seen = new Set();
    for (const server of servers) {
      seen.add(server.name);
      const existing = cards.get(server.name);
      if (existing) {
        closeTools(existing);
        show(existing, server);
      } else cards.set(server.name, card(server));
      list.append(cards.get(server.name).node);
    }
    for (const [name, c] of cards) {
      if (!seen.has(name)) {
        c.node.remove();
        cards.delete(name);
      }
    }
  }

  async function load() {
    if (writing) {
      reload = true;
      return;
    }
    reload = false;
    const before = ++generation;
    list.inert = refresh.disabled = true;
    if (!hasData) state.loading("Loading MCP servers");
    try {
      const data = await get("/mcp");
      if (before !== generation) return;
      hasData = true;
      render(data);
      list.inert = false;
      setText(updated, `Updated ${fmtTime(new Date())}`);
    } catch (error) {
      if (before !== generation) return;
      paired.servers([]);
      for (const c of cards.values()) closeTools(c);
      if (hasData) setText(updated, `Not updated: ${error.message}. Refresh to make changes.`);
      else state.error(error.message, load);
    } finally {
      if (before === generation) refresh.disabled = false;
    }
  }

  return {
    show() { active = true; copies.show(); paired.show(); return load(); },
    hide() { active = false; generation++; copies.hide(); paired.hide(); },
    unsaved: paired.unsaved, updateEndpoint,
  };
}
