// Pairing belongs to this dashboard's host, never to the selected setup device.
import { ask } from "./asking.js";
import { field } from "./dialog.js";
import { el, fill, poller, setText } from "./dom.js";
import { icon } from "./icons.js";
import { onThisComputer } from "./offline.js";

const PATH = "/local/pairing";
const SHARE = "Pair with another Neura instance";
const QWEN = "Qwen access is separate. Share or revoke it in Accounts.";
const MANAGE = "Management lets the other computer change setup, download models, install runtimes and start or stop the server. Only allow a computer you trust.";
const note = (text) => el("p", { class: "panel-sub", text });
const button = (text, onclick, style = "", glyph) => el("button", { type: "button", class: `btn ${style}`, onclick },
  glyph && icon(glyph, { size: 16 }), text);
export const peerID = (id) => /^d-[0-9a-f]{32}$/.test(id) ? id.slice(-8) : id;
export const who = ({ name, id }) => `${name} (${peerID(id)})`;
const automaticIP = (data) => data.inbound.length ? data.address : data.addresses.find(privateIP);
const access = (row) => [row.allow_inference && "Chat inference", row.allow_inference && row.allow_automatic && "Automatic",
  row.allow_management && "Manage"].filter(Boolean).join(" · ") || "View only";

function permissions(row = {}) {
  const view = el("strong", { class: "pair-mode" });
  const check = (checked) => el("input", { type: "checkbox", checked: checked === true, autocomplete: "off", onchange: sync });
  const inference = check(row.allow_inference);
  const automatic = check(row.allow_automatic);
  const manage = check(row.allow_management);
  const warning = el("p", { class: "pair-warning", text: MANAGE });
  const grant = (input, title, hint) => el("label", { class: "check" }, input,
    el("span", {}, el("strong", { text: title }), el("span", { class: "inline-note", text: hint })));
  const node = el("fieldset", { class: "pair-grants" }, el("legend", {}, "Local models · ", view),
    note(`All paired computers can view hardware, models and activity. ${QWEN}`),
    el("div", { class: "local-row" }, grant(inference, "Chat inference", "Send prompts to a running model."),
      grant(automatic, "Automatic", "Allow automatic routing. Requires chat inference."),
      grant(manage, "Manage", "Change setup, download, install, start and stop.")), warning);
  function value() {
    return { allow_inference: inference.checked, allow_management: manage.checked,
      allow_automatic: inference.checked && automatic.checked };
  }
  function sync() {
    automatic.disabled = !inference.checked;
    if (automatic.disabled) automatic.checked = false;
    warning.hidden = !manage.checked;
    setText(view, access(value()));
  }
  sync();
  return { node, value };
}

function privateIP(ip) {
  if (typeof ip !== "string" || !/^\d{1,3}(?:\.\d{1,3}){3}$/.test(ip)) return false;
  const parts = ip.split(".").map(Number);
  const [a, b] = parts;
  return parts.join(".") === ip && parts.every((n) => n < 256) && (a === 10 || a === 192 && b === 168 || a === 172 && b >= 16 && b <= 31);
}

function valid(data) {
  return typeof data?.name === "string" && Array.isArray(data.addresses) && [data.inbound, data.outbound].every((rows) =>
    Array.isArray(rows) && rows.every((row) => typeof row?.id === "string" && row.id && typeof row.name === "string") &&
    new Set(rows.map((row) => row.id)).size === rows.length);
}

function failure(action, error) {
  if (error.code === "bad_ui_token") return "Neura restarted. Refresh the page and review pairing again. No retry sent.";
  if (error.status === 403) return "Pairing was denied. Open Neura directly on this computer and check the code.";
  if (error.status === 409 && action === "join") return "Check for an existing pairing or a connection already in progress.";
  if (error.status === 409 && action === "invite") return "Check existing access. Revoke a device to free a slot, or revoke all to change the sharing address.";
  if (action === "join") return "Could not confirm pairing. Check Devices first, then check the network and request a fresh code.";
  if (action === "invite") return "Could not confirm a new code. Check the name and private network address, then refresh devices.";
  return "Could not confirm the change. Refresh devices to check access. No retry sent.";
}

export function createPairing({ get, post, changed }) {
  const node = el("div", { class: "local-stack device-pairing" });
  if (!globalThis.location || !onThisComputer()) {
    node.append(note("To pair devices, open Neura directly on this computer."));
    return { node, start() {}, stop() {}, refresh() {}, dirty: () => false };
  }

  let data;
  let draft;
  let busy = false;
  let writing = false;
  let unsupported = false;
  let revision = 0;
  let previous;
  let timer;
  let expires = null;
  const add = button("Add device", () => edit("join", add), "btn-primary", "plus");
  const share = button(SHARE, () => edit("invite", share), "", "monitor");
  const state = note("Checking pairing availability…");
  state.setAttribute("role", "status");
  const actions = el("div", { class: "toolbar" }, add, share, state);
  const editor = el("div", { class: "local-stack pair-editor", hidden: true, onkeydown(event) {
    if (event.key === "Escape" && !busy) dismiss();
  } });
  const message = el("div", { class: "inline-note", role: "status" });
  const error = el("div", { class: "inline-error", role: "alert" });
  const links = el("div", { class: "pair-links" });
  const clock = el("strong", { role: "timer" });
  const code = el("textarea", { class: "textarea mono", readonly: true, spellcheck: "false", autocomplete: "off", rows: 3,
    "aria-label": "One-time code" });
  const copy = button("Copy code", async () => {
    if (!watch.active || !onThisComputer() || !code.value || expires * 1000 <= Date.now()) return;
    const until = expires;
    try {
      await navigator.clipboard.writeText(code.value);
      if (until === expires && code.value) setText(message, "Code copied. Share it privately.");
    } catch {
      if (until !== expires || !code.value) return;
      code.focus();
      code.select();
      setText(message, "Clipboard unavailable. Copy the selected code manually.");
    }
  }, "btn-primary", "copy");
  const cancel = button("Cancel code", () => act("cancel", {}, cancel));
  const instructions = note();
  const invitation = el("div", { class: "local-stack pair-editor", hidden: true },
    el("div", { class: "toolbar" }, clock, el("span", { class: "spacer" }), copy, cancel), instructions, code);
  node.append(actions, editor, invitation, message, error, links,
    el("p", { class: "panel-sub" }, el("a", { class: "btn-link", href: "#mcp", text: "Share MCP tools" }),
      " or use tools from paired devices. Tool access is separate from local models and Qwen."));

  function sync() {
    add.disabled = share.disabled = busy || !data || !!draft || !!expires;
    cancel.disabled = busy || !data || !expires;
    copy.disabled = busy || !code.value;
    draft?.validate();
    for (const control of links.querySelectorAll("button")) control.disabled = busy || !data || !!draft;
    editor.inert = busy;
  }

  function tick() {
    clearTimeout(timer);
    const seconds = Math.ceil(expires - Date.now() / 1000);
    if (seconds <= 0) {
      showCode(null);
      setText(message, "Code expired. Create a new one to pair.");
      sync();
      return;
    }
    setText(clock, `Code expires in ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`);
    timer = setTimeout(tick, Math.min(1000, Math.ceil(expires * 1000 - Date.now())));
  }

  function showCode(until, value = "") {
    clearTimeout(timer);
    expires = until;
    code.value = value;
    code.hidden = copy.hidden = !value;
    invitation.hidden = !until;
    if (!until) {
      setText(clock, "");
      setText(instructions, "");
      return;
    }
    setText(instructions, value ? "On the other computer, open Local models → Devices → Add device. Paste this code there. Anyone with it can pair once."
      : "A code is active. It cannot be shown again. Cancel it before making a new one.");
    tick();
  }

  function dismiss(focus = true) {
    const opener = draft?.opener;
    if (draft?.secret) draft.secret.value = "";
    draft = null;
    fill(editor);
    editor.hidden = true;
    setText(error, "");
    sync();
    if (focus) opener?.focus();
  }

  function edit(action, opener, row) {
    if (!data || busy || draft) return;
    const join = action === "join";
    const grant = join ? null : permissions(row);
    const expected = row && grant.value();
    const name = el("input", { class: "input", type: "text", autocomplete: "off", value: data.name, required: true, oninput: validate });
    const display = field(join ? "Hub display name" : "Device name", name, "How this computer appears to the other one.");
    const secret = join && el("textarea", { class: "textarea mono", rows: 2, placeholder: "N1-…", autocapitalize: "none",
      autocomplete: "off", spellcheck: "false", autocorrect: "off", required: true, oninput: validate });
    const address = el("select", { class: "select", autocomplete: "off" });
    let shown;
    const save = button(join ? "Connect device" : row ? "Save permissions" : "Create code", submit, "btn-primary");
    function validate() {
      const title = name.value.trim();
      const invalid = !title || [...title].length > 64 || title.startsWith("N1-");
      if (!row) display.set(invalid ? "Enter a name of 1 to 64 characters, not a code." : "");
      if (data && action === "invite") {
        const ips = data.addresses.filter(privateIP);
        const auto = automaticIP(data);
        const fixed = data.inbound.length > 0;
        const key = JSON.stringify([ips, auto, fixed]);
        if (shown !== key) {
          shown = key;
          const choice = address.value;
          fill(address, el("option", { value: "", text: `Automatic · ${auto || "no private address"}` }),
            ips.map((ip) => el("option", { value: ip, text: ip, disabled: fixed && ip !== auto })),
            choice && !ips.includes(choice) && el("option", { value: choice, text: `${choice} · unavailable`, disabled: true }));
          address.value = choice;
        }
      }
      save.disabled = !data || !row && (invalid || (join ? !secret.value.trim() : !canShare()));
    }
    function canShare() {
      const ip = address.value || automaticIP(data);
      return privateIP(ip) && data.addresses.includes(ip) && (!data.inbound.length || data.address === ip);
    }
    function submit() {
      if (busy || save.disabled || draft !== form) return;
      if (join) {
        const value = secret.value.trim();
        secret.value = "";
        validate();
        if (!value.startsWith("N1-")) {
          setText(error, "Paste the full code starting with N1-.");
          secret.focus();
          return;
        }
        act(action, { code: value, name: name.value.trim() }, opener);
      } else {
        const grants = grant.value();
        act(action, row ? { id: row.id, grants, expected } : { name: name.value.trim(), address: address.value, grants }, opener, row);
      }
    }
    const form = { opener, row, secret, action, validate, save };
    draft = form;
    address.addEventListener("change", validate);
    setText(message, "");
    setText(error, "");
    fill(editor, el("strong", { text: join ? "Add a computer to this hub" : row ? `Permissions for ${who(row)}` : "Share this computer" }),
      join && note(`On the computer to add, choose ${SHARE} and create a code. Only use a code from a computer you trust.`),
      !row && !join && note("Use a trusted private network. Creating a code lets another Neura instance connect to this computer."),
      !row && el("div", { class: "local-row" },
        join && field("One-time code", secret).node, display.node,
        !join && field("Network address", address, data.inbound.length ? "Revoke all access before changing the sharing address."
          : "Choose an address both computers can reach.").node),
      grant?.node, el("div", { class: "toolbar" }, save, button("Cancel", () => dismiss())));
    editor.hidden = false;
    sync();
    (secret || (row ? grant.node.querySelector("input") : name)).focus();
  }

  function paired(rows, inbound) {
    if (!rows.length) return null;
    const title = inbound ? "Can access this computer" : "Added to this hub";
    return el("section", { "aria-label": title }, el("strong", { text: title }), inbound && note(QWEN), rows.map((row) => {
      const editAccess = button("Edit permissions", () => edit("permissions", editAccess, row), "btn-sm");
      const remove = button(inbound ? "Revoke" : "Forget", () => act(inbound ? "revoke" : "forget", { id: row.id }, remove, row), "btn-sm btn-danger");
      for (const control of [editAccess, remove]) control.setAttribute("aria-label", `${control.textContent} · ${who(row)}`);
      return el("div", { class: "toolbar pair-peer" }, el("div", { class: "pair-name" }, el("bdi", { text: who(row) }),
        inbound && note(`Local models · ${access(row)}`)), inbound && editAccess, remove);
    }));
  }

  function matches(row, outbound) {
    return data && (outbound ? data.outbound : data.inbound).some((entry) => entry.id === row.id && entry.name === row.name &&
      (outbound || access(entry) === access(row)));
  }

  function update(next) {
    if (!valid(next)) throw new Error();
    data = next;
    const until = Number.isFinite(next.expires_at) && next.expires_at > Date.now() / 1000 ? next.expires_at : null;
    if (until !== expires) {
      if (expires) setText(message, "The previous code is no longer active.");
      showCode(until);
    }
    if ((draft?.row && !matches(draft.row, false)) || (draft?.action === "invite" && until)) {
      dismiss(false);
      setText(error, "Pairing changed elsewhere. Review again.");
    }
    const key = JSON.stringify([next.inbound, next.outbound]);
    if (previous !== key) {
      previous = key;
      fill(links, paired(next.inbound, true), paired(next.outbound, false));
    }
    setText(state, next.problem || (next.listening ? `Sharing on ${next.address}` : ""));
    sync();
  }

  async function confirm(action, body, row) {
    if (action === "forget") return ask("Forget device?",
      `Remove ${who(row)} from this hub? Forgetting does not revoke access. Revoke this hub on the other computer too.`, "Forget device");
    if (action === "revoke") return ask("Revoke access?", `Stop ${who(row)} from accessing this computer? It will need a new code to reconnect.`, "Revoke access");
    if (action === "invite") return ask("Share this computer?",
      `Listen on ${body.address} as ${body.name}. Anyone with the code can pair once and keep access until revoked. ` +
      `Local models: ${access(body.grants)}.${body.grants.allow_management ? ` ${MANAGE}` : ""}`,
      body.grants.allow_management ? "Allow management" : "Create code");
    if (action === "permissions" && body.grants.allow_management && !body.expected.allow_management) {
      return ask("Allow management?", `${who(row)} · ${MANAGE}`, "Allow management");
    }
    return true;
  }

  async function act(action, body, opener, row) {
    if (!watch.active || !data || busy) return;
    const form = draft;
    const until = expires;
    // Pin even Automatic to the interface named in the confirmation.
    const automatic = action === "invite" && !body.address;
    if (automatic) body.address = automaticIP(data);
    let attempt = revision;
    const current = () => watch.active && onThisComputer() && attempt === revision && data && draft === form &&
      (!row || matches(row, action === "forget")) &&
      (action !== "invite" || !expires && (!automatic || automaticIP(data) === body.address) && data.addresses.includes(body.address)) &&
      (action !== "cancel" || until && until === expires);
    busy = true;
    sync();
    setText(error, "");
    setText(message, "");
    try {
      if (!await confirm(action, body, row)) return;
      if (!current()) {
        setText(error, "Pairing changed. Review again.");
        return;
      }
      writing = true;
      attempt = ++revision;
      if (action === "cancel") showCode(until);
      setText(message, "Updating pairing…");
      const result = await post(`${PATH}/${action}`, body, { retryToken: false, shouldSend: current, timeout: 30000 });
      if (revision !== attempt) return;
      if (!result) throw new Error();
      if (action !== "cancel") dismiss(false);
      if (action === "invite") {
        if (typeof result.code !== "string" || !result.code.startsWith("N1-") || !(result.expires_at > Date.now() / 1000)) throw new Error();
        showCode(result.expires_at, result.code);
        setText(message, "Code ready. Leaving this tab hides it permanently.");
      } else {
        update(result);
        setText(message, { join: "Device added.", cancel: "Code cancelled.", permissions: "Permissions saved.",
          revoke: "Access revoked.", forget: "Device forgotten. Revoke access on the other computer too." }[action]);
      }
      changed();
    } catch (reason) {
      if (action === "permissions" && reason.status === 409 && draft === form) {
        // Retire this draft even if the tab was hidden while saving.
        data = null;
        dismiss(false);
        setText(message, "");
        setText(error, "Permissions changed elsewhere. Refresh devices and review access again. No retry sent.");
      } else if (revision === attempt) {
        setText(message, "");
        setText(error, failure(action, reason));
      }
    } finally {
      busy = false;
      sync();
      if (writing) {
        writing = false;
        watch.now();
      }
      if (watch.active && attempt === revision && document.activeElement === document.body) {
        const fallback = opener.isConnected && !opener.disabled ? opener : add;
        (draft?.secret || draft?.save || (code.value ? copy : fallback)).focus();
      }
    }
  }

  const watch = poller(async () => {
    if (writing || !onThisComputer()) return;
    const before = revision;
    try {
      const status = await get(PATH);
      if (watch.active && before === revision) {
        unsupported = false;
        update(status);
      }
    } catch (reason) {
      if (before !== revision) return;
      data = null;
      unsupported = reason.status === 403 || reason.status === 404;
      if (expires) setText(message, "Code hidden. Refresh devices to check whether it is still active.");
      showCode(null);
      if (draft?.secret) draft.secret.value = "";
      setText(state, reason.status === 404 ? "Update Neura to pair devices." : reason.status === 403 ? "Open Neura directly on this computer to pair."
        : "Pairing unavailable. Refresh devices to check again.");
      sync();
    }
  }, () => unsupported ? 60000 : expires ? 2000 : 5000);
  sync();
  function stop() {
    revision++;
    watch.stop();
    unsupported = false;
    data = null;
    showCode(null);
    if (draft?.secret) draft.secret.value = "";
    setText(message, "");
    sync();
  }
  return {
    node, start: watch.start, stop, refresh: watch.now,
    dirty: () => busy || !!draft || !!code.value,
  };
}
