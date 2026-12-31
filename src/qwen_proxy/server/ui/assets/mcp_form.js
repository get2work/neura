// MCP server dialogs: add / edit (one form), delete with the typed name, and import from Claude Code.

import { post, put, del, seg } from "./api.js";
import { el, setText, trunc, badge, stateBox, plural, fill } from "./dom.js";
import { openDialog, field } from "./dialog.js";
import { peerID } from "./pairing.js";

const MASK = "***";
const STATUS = { new: "ok", duplicate: "outline", conflict: "warn", shadowed: "outline", self: "accent" };

function quote(arg) {
  return arg === "" || /[\s"]/.test(arg) ? `"${arg.replace(/"/g, '\\"')}"` : arg;
}

function lines(text) {
  return text.split("\n").map((line) => line.trim()).filter(Boolean);
}

function pairsText(map, sep) {
  return Object.entries(map ?? {}).map(([key, value]) => `${key}${sep}${value}`).join("\n");
}

/** KEY=VALUE (or "Name: value") lines to a map; the first bad line number, if any. */
function parsePairs(text, sep) {
  const map = {};
  let bad = 0;
  lines(text).forEach((line, i) => {
    const at = line.indexOf(sep);
    const key = at > 0 ? line.slice(0, at).trim() : "";
    if (!key) bad ||= i + 1;
    else map[key] = line.slice(at + sep.length).trim();
  });
  return { map, bad };
}

/** For an edit: the keys the user removed become null; "***" and "" keep the stored value (the contract's rule). */
function pairsChange(before, after) {
  const out = { ...after };
  for (const key of Object.keys(before ?? {})) if (!(key in after)) out[key] = null;
  return out;
}

export function openCopyForm(offer, submit, onSaved) {
  return openServerForm(null, onSaved, { offer, submit });
}

function review(offer) {
  const { command, args, cwd, url, transport } = offer.entry;
  const stdio = transport === "stdio";
  const original = stdio ? [`Command: ${command}`, `Arguments: ${JSON.stringify(args)}`,
    cwd && `Working directory: ${cwd}`].filter(Boolean).join("\n") : `URL: ${url}`;
  return el("div", { class: "field", tabindex: "-1" },
    el("strong", {}, "From ", el("bdi", { text: offer.name }), ` (${peerID(offer.device)})`),
    el("div", { class: "callout", role: "note" }, stdio
      ? "This program will run on this computer. Review the command, arguments and paths before adding it. "
      : "This computer will connect to the server. Check the URL before giving it any credentials. ",
      "Adding this server enables all tools. No approvals are copied."),
    el("pre", { class: "rules mono", text: original }));
}

function localValues(keys, label) {
  const rows = keys.map((key) => {
    const input = el("input", { type: "password", class: "input mono", autocomplete: "new-password", spellcheck: "false" });
    return { key, input, item: field(`${label}: ${key}`, input) };
  });
  return {
    node: rows.length ? el("div", {},
      el("p", { class: "panel-sub", text: "Values were not sent. Enter the missing values for this computer." }),
      rows.map((row) => row.item.node)) : null,
    read() {
      let missing;
      for (const { input, item } of rows) {
        const value = input.value.trim();
        const empty = !value || value === MASK || value === "...";
        item.set(empty ? "Enter a local value." : "");
        if (empty) missing ??= input;
      }
      if (missing) {
        missing.focus();
        return null;
      }
      return Object.fromEntries(rows.map(({ key, input }) => [key, input.value]));
    },
  };
}

/** Add (server null) or edit a server. onSaved(serverObject) after a successful save. */
export function openServerForm(server, onSaved, copy = null) {
  const editing = Boolean(server);
  const preset = copy?.offer.entry ?? server;
  const args = preset?.args ?? [];
  // A single empty argument or an embedded newline cannot round-trip through one argument per line.
  const jsonArgs = copy && args.some((arg) => !arg || /[\r\n]/.test(arg));
  const start = {
    name: preset?.name ?? "",
    transport: preset?.transport ?? "stdio",
    command: preset?.command ?? "",
    args: jsonArgs ? JSON.stringify(args, null, 2) : args.join("\n"),
    env: pairsText(server?.env, "="),
    url: preset?.url ?? "",
    headers: pairsText(server?.headers, ": "),
    timeout: String(preset?.timeout ?? ""),
    disabled: Boolean(server?.disabled),
  };

  const title = copy ? "Review MCP server" : editing ? `Edit ${server.name}` : "Add an MCP server";
  return openDialog(title, (dlg) => {
    const c = {
      name: el("input", { class: "input mono", autocomplete: "off", spellcheck: "false", value: start.name }),
      transport: el("select", { class: "select", id: "mcp-transport" }, ["stdio", "http", "sse"].map((t) =>
        el("option", { value: t, text: t === "stdio" ? "stdio (a program on this machine)" : t === "http" ? "http (streamable HTTP)" : "sse (server-sent events)" }))),
      command: el("input", { class: "input mono", autocomplete: "off", spellcheck: "false", value: start.command, placeholder: "npx" }),
      args: el("textarea", { class: "textarea", rows: jsonArgs ? "6" : "3", spellcheck: "false", value: start.args, placeholder: copy ? null : "-y\n@modelcontextprotocol/server-filesystem\nD:\\code" }),
      cwd: el("input", { class: "input mono", autocomplete: "off", spellcheck: "false", value: preset?.cwd ?? "" }),
      env: el("textarea", { class: "textarea", rows: "2", spellcheck: "false", value: start.env, placeholder: "API_KEY=..." }),
      url: el("input", { class: "input mono", autocomplete: "off", spellcheck: "false", value: start.url, placeholder: "http://127.0.0.1:47000/mcp" }),
      headers: el("textarea", { class: "textarea", rows: "2", spellcheck: "false", value: start.headers, placeholder: "Authorization: Bearer ..." }),
      timeout: el("input", { class: "input input-narrow", type: "number", min: copy ? "0" : "1", step: copy ? "any" : "1", inputmode: copy ? "decimal" : "numeric", value: start.timeout, placeholder: copy ? null : "default" }),
      disabled: el("input", { type: "checkbox", checked: start.disabled }),
    };
    c.transport.value = start.transport;
    c.transport.disabled = !!copy;
    const source = copy && review(copy.offer);
    const program = start.transport === "stdio";
    const values = copy && (program ? localValues(preset.env_keys, "Environment variable") : localValues(preset.header_keys, "Header"));
    const masked = editing ? " Values shown as *** are kept as they are; delete a line to remove that key." : "";
    const f = {
      name: field("Name", c.name, "Letters, digits, dot, dash and underscore."),
      command: field("Command", c.command),
      args: field(jsonArgs ? "Arguments, JSON array of strings" : "Arguments, one per line", c.args,
        editing ? "A value shown as *** stands for the stored secret and keeps it, also on another line; type a new value to replace it."
          : copy && !jsonArgs ? "Spaces and quotes are literal. Blank lines count as empty arguments." : null),
      env: field("Environment, KEY=VALUE per line", c.env, masked.trim() || null),
      url: field("URL", c.url, editing ? "Parts shown as *** keep the stored values." : null),
      headers: field("Headers, Name: value per line", c.headers, masked.trim() || null),
      timeout: field("Timeout (seconds)", c.timeout),
    };
    const commandLine = el("pre", { class: "rules mono" });
    const stdio = el("div", {}, f.command.node, f.args.node,
      copy ? field("Working directory (optional)", c.cwd).node : f.env.node,
      !copy && el("div", { class: "field" }, el("span", { text: "Command line that will run" }), commandLine,
        el("div", { class: "callout", role: "note", text: "Neura will start this program on your machine when Qwen's tools are used." })));
    const remote = el("div", {}, f.url.node, !copy && f.headers.node);
    const formError = el("div", { class: "inline-error", role: "alert" });
    const save = el("button", { class: "btn btn-primary", type: "button", text: editing ? "Save" : "Add server" });
    const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => dlg.close() });

    let pause = "";
    function resetSave() {
      save.disabled = !!pause;
      setText(save, pause || (editing ? "Save" : "Add server"));
    }
    if (copy) dlg.setPause = (message) => {
      pause = message;
      if (!cancel.disabled) resetSave();
    };

    function argumentsList() {
      if (!jsonArgs) return c.args.value ? c.args.value.split("\n") : [];
      try {
        const values = JSON.parse(c.args.value);
        if (Array.isArray(values) && values.every((arg) => typeof arg === "string")) return values;
      } catch { /* Still editing. */ }
      return null;
    }

    function update() {
      const isStdio = c.transport.value === "stdio";
      stdio.hidden = !isStdio;
      remote.hidden = isStdio;
      const argv = [c.command.value.trim(), ...lines(c.args.value)].filter(Boolean);
      setText(commandLine, argv.length ? argv.map(quote).join(" ") : "(no command yet)");
    }
    if (!copy) {
      for (const control of [c.transport, c.command, c.args]) control.addEventListener("input", update);
      c.transport.addEventListener("change", update);
      update();
    }

    function body() {
      const transport = copy ? start.transport : c.transport.value;
      const isStdio = transport === "stdio";
      const errors = {};
      const name = c.name.value.trim();
      if (!name) errors.name = "A name is needed.";
      else if (copy && !/^[A-Za-z0-9_.-]{1,64}$/.test(name)) errors.name = "Use 1 to 64 letters, digits, dots, dashes or underscores.";
      if (isStdio && !c.command.value.trim()) errors.command = "A command is needed for a stdio server.";
      if (!isStdio && !c.url.value.trim()) errors.url = "A URL is needed for an http or sse server.";
      const timeout = c.timeout.value.trim() === "" ? null : Number(c.timeout.value);
      const full = { name, transport, timeout, disabled: c.disabled.checked };
      if (copy) {
        const args = isStdio ? argumentsList() : [];
        if (!args) errors.args = "Enter a JSON array of strings.";
        if (!(timeout > 0 && timeout <= 86400)) errors.timeout = "Enter a positive timeout up to 86400 seconds.";
        return { errors, data: { ...full, command: isStdio ? c.command.value.trim() : null, args,
          cwd: isStdio && c.cwd.value.trim() ? c.cwd.value : null, url: isStdio ? null : c.url.value.trim(),
          env: isStdio ? values.read() : {}, headers: isStdio ? {} : values.read() } };
      }
      const env = parsePairs(c.env.value, "=");
      if (isStdio && env.bad) errors.env = `Line ${env.bad} needs KEY=VALUE.`;
      const headers = parsePairs(c.headers.value, ":");
      if (!isStdio && headers.bad) errors.headers = `Line ${headers.bad} needs Name: value.`;
      if (timeout !== null && !(timeout > 0)) errors.timeout = "A positive number of seconds, or empty for the default.";
      if (isStdio) Object.assign(full, { command: c.command.value.trim(), args: lines(c.args.value), env: env.map });
      else Object.assign(full, { url: c.url.value.trim(), headers: headers.map });
      if (!editing) return { errors, data: full };
      // Edit: only what changed, so masked values (args, url) are never written back over the real ones.
      const data = {};
      if (name !== start.name) data.name = name;
      if (full.transport !== start.transport) data.transport = full.transport;
      if (c.timeout.value.trim() !== start.timeout) data.timeout = timeout;
      if (full.disabled !== start.disabled) data.disabled = full.disabled;
      if (isStdio) {
        if (full.command !== start.command) data.command = full.command;
        if (c.args.value.trim() !== start.args.trim()) data.args = full.args;
        if (c.env.value.trim() !== start.env.trim()) data.env = pairsChange(server.env, env.map);
      } else {
        if (full.url !== start.url) data.url = full.url;
        if (c.headers.value.trim() !== start.headers.trim()) data.headers = pairsChange(server.headers, headers.map);
      }
      return { errors, data };
    }

    async function submit() {
      if (!dlg.dialog.open || save.disabled) return;
      for (const item of Object.values(f)) item.set("");
      setText(formError, "");
      const { errors, data } = body();
      for (const [key, message] of Object.entries(errors)) f[key]?.set(message);
      if (Object.keys(errors).length) {
        c[Object.keys(errors)[0]]?.focus();
        return;
      }
      if (copy && (!data.env || !data.headers)) return;
      if (editing && !Object.keys(data).length) {
        dlg.close();
        return;
      }
      save.disabled = cancel.disabled = true;
      dlg.setBusy(true);
      setText(save, "Saving");
      try {
        const result = copy ? await copy.submit(data)
          : editing ? await put(`/mcp/${seg(server.name)}`, data) : await post("/mcp", data);
        if (copy && (result?.ok !== true || result.name !== data.name)) throw new Error();
        dlg.setBusy(false);
        dlg.close();
        onSaved(result);
      } catch (error) {
        if (copy) {
          if (!dlg.dialog.open) return;
          if (error?.code === "mcp_exists") {
            f.name.set("A server with this name already exists. Choose a different name.");
            c.name.focus();
          } else if (error?.code !== "mcp_copy_paused") {
            setText(formError, error?.code === "bad_ui_token" ? "Neura restarted. Refresh the page and review again. No retry sent."
              : error?.status === 409 || error?.status === 404 ? "This copy changed or expired. Close and review again."
              : "Could not confirm the server was added. Check your settings and refresh before trying again.");
            formError.tabIndex = -1;
            formError.focus();
          }
        } else {
          if (error.code === "mcp_exists") f.name.set(error.message);
          let placed = error.code === "mcp_exists";
          for (const [key, message] of Object.entries(error.fields ?? {})) {
            if (f[key]) {
              f[key].set(message);
              placed = true;
            }
          }
          if (!placed || error.fields) setText(formError, error.message);
        }
        cancel.disabled = false;
        resetSave();
        dlg.setBusy(false);
      }
    }
    save.addEventListener("click", submit);
    for (const control of [c.name, c.command, c.url, c.timeout]) {
      control.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          if (!copy) submit();
        }
      });
    }

    return {
      body: el("div", {},
        source, f.name.node,
        el("div", { class: "field" }, el("label", { text: "Transport", for: "mcp-transport" }), c.transport),
        copy ? (program ? stdio : remote) : [stdio, remote], values?.node, f.timeout.node,
        el("div", { class: "field" }, el("label", { class: "check" }, c.disabled, "Added switched off")),
        formError),
      actions: [cancel, save],
      focus: source ?? c.name,
    };
  }, { wide: true });
}

/** Delete with the server's name typed as confirmation. */
export function openServerDelete(server, onDone) {
  openDialog(`Delete ${server.name}`, (dlg) => {
    const input = el("input", { class: "input mono", id: "mcp-delete-confirm", autocomplete: "off", spellcheck: "false" });
    const error = el("div", { class: "inline-error", role: "alert" });
    const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => dlg.close() });
    const confirm = el("button", { class: "btn btn-danger btn-primary", type: "button", text: "Delete server", disabled: true });
    const ready = () => input.value.trim() === server.name;
    input.addEventListener("input", () => { confirm.disabled = !ready(); });
    input.addEventListener("keydown", (event) => { if (event.key === "Enter" && ready()) run(); });
    confirm.addEventListener("click", run);

    async function run() {
      confirm.disabled = cancel.disabled = input.disabled = true;
      dlg.setBusy(true);
      dlg.dialog.focus();
      try {
        await del(`/mcp/${seg(server.name)}`, { confirm: server.name });
        dlg.setBusy(false);
        dlg.close();
        onDone();
      } catch (failure) {
        setText(error, failure.message);
        cancel.disabled = input.disabled = false;
        confirm.disabled = !ready();
        dlg.setBusy(false);
        input.focus();
      }
    }

    return {
      body: el("div", {},
        el("p", { text: "This removes the server from Neura's MCP config. The program or service itself is not touched." }),
        el("div", { class: "field" }, el("label", { for: "mcp-delete-confirm" }, "Type ", el("strong", { class: "mono", text: server.name }), " to confirm"), input, error)),
      actions: [cancel, confirm],
      focus: input,
    };
  });
}

/** Lists Claude Code's MCP servers; the new ones can be imported. */
export function openImport(onDone) {
  openDialog("Import MCP servers from Claude Code", (dlg) => {
    const state = stateBox();
    const list = el("div");
    const summary = el("div", { role: "status", class: "inline-note" });
    const cancel = el("button", { class: "btn", type: "button", text: "Cancel", onclick: () => dlg.close() });
    const confirm = el("button", { class: "btn btn-primary", type: "button", text: "Import", disabled: true });
    const chosen = new Set();
    state.loading("Reading Claude Code's settings");

    function count() {
      confirm.disabled = chosen.size === 0;
      setText(confirm, chosen.size ? `Import ${plural(chosen.size, "server")}` : "Import");
    }

    post("/mcp/import/claude/list").then((data) => {
      const candidates = Array.isArray(data.candidates) ? data.candidates : [];
      if (!candidates.length) {
        state.empty("Nothing to import", "No MCP servers were found in Claude Code's settings.");
        return;
      }
      state.hide();
      fill(list, el("div", { class: "table-wrap" }, el("table", { "aria-label": "Claude Code MCP servers" },
        el("thead", {}, el("tr", {},
          el("th", { class: "cell-check", scope: "col" }, el("span", { class: "visually-hidden", text: "Import" })),
          el("th", { scope: "col", text: "Server" }),
          el("th", { scope: "col", text: "Status" }),
          el("th", { scope: "col", text: "From", class: "hide-narrow" }))),
        el("tbody", {}, candidates.map((cand) => {
          const box = el("input", {
            type: "checkbox", "aria-label": `Import ${cand.name}`, disabled: cand.status !== "new",
            onchange: () => {
              if (box.checked) chosen.add(cand.key);
              else chosen.delete(cand.key);
              box.closest("tr").classList.toggle("is-selected", box.checked);
              count();
            },
          });
          return el("tr", {},
            el("td", { class: "cell-check" }, box),
            el("td", { class: "cell-wide" }, el("span", { class: "mono", text: cand.name }), " ", badge(cand.transport ?? "", "outline"),
              trunc(cand.target ?? "", "mono muted"), cand.note ? el("span", { class: "cell-sub", text: cand.note }) : null),
            el("td", {}, badge(cand.status, STATUS[cand.status] ?? "unknown")),
            el("td", { class: "cell-max hide-narrow" }, trunc(cand.source ?? "", "mono")));
        })))));
    }).catch((error) => state.error(error.message));

    confirm.addEventListener("click", async () => {
      confirm.disabled = cancel.disabled = true;
      dlg.setBusy(true);
      try {
        const result = await post("/mcp/import/claude", { keys: [...chosen] });
        const imported = Array.isArray(result.imported) ? result.imported : [];
        const skipped = Array.isArray(result.skipped) ? result.skipped : [];
        fill(list, 
          el("p", { text: imported.length ? `Imported ${imported.join(", ")}.` : "Nothing was imported." }),
          skipped.length ? el("ul", { class: "dialog-list" }, skipped.map((s) => el("li", { text: `${s.name}: ${s.reason}` }))) : null);
        const close = el("button", { class: "btn btn-primary", type: "button", text: "Close", onclick: () => dlg.close() });
        cancel.replaceWith(close);
        confirm.remove();
        close.focus();
        onDone();
      } catch (error) {
        setText(summary, error.message);
        cancel.disabled = false;
        count();
      } finally {
        dlg.setBusy(false);
      }
    });

    return {
      body: el("div", {},
        el("p", { class: "lead", text: "Only servers that are new to Neura can be imported. Each runs on your machine when Qwen's tools are used." }),
        state.node, list, summary),
      actions: [cancel, confirm],
      focus: cancel,
    };
  }, { wide: true });
}
