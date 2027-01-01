// The text chat through a paired computer. It belongs to a pairing, not to an account group or the selected local model device, and
// has nothing to do with the permissions of nodes.js: neither ends the other.
import { get, post } from "./api.js";
import { ask } from "./asking.js";
import { openDeviceChat } from "./device_qwen_chat.js";
import { badge, el, fill, setText } from "./dom.js";
import { onThisComputer } from "./offline.js";
import { peerID } from "./pairing.js";

const PATH = "/paired-qwen";
const LOCAL = "Open Neura directly on each computer to use this text chat.";
const ABOUT = "A separate chat page that uses a paired computer’s Qwen account. It does not swap accounts, use tools or Qwen Code.";
const SENT = "The host sends the conversation to Qwen. No login or email is copied.";
const SCOPE = `Text chat only. ${SENT}`;
const QUOTA = "Chats use the host account’s Qwen quota. Its memory and personalization may affect replies.";
const note = (text) => el("p", { class: "panel-sub", text });
const who = (row) => `${row.name} (${peerID(row.id)})`;
const text = (value) => typeof value === "string" && !!value.trim();
const stamp = (value) => text(value) && /^[0-9a-f]{64}$/.test(value);
const unique = (rows, check) => Array.isArray(rows) && rows.every((row) => text(row?.id) && check(row)) &&
  new Set(rows.map((row) => row.id)).size === rows.length;
const grant = (value) => value === null || text(value) && /^[0-9a-f]{32}$/.test(value);
const paired = (row) => /^d-[0-9a-f]{32}$/.test(row.id) && text(row.name) && grant(row.grant);

function valid(data) {
  return unique(data?.accounts, (row) => text(row.label) && stamp(row.stamp)) &&
    unique(data.inbound, (row) => paired(row) && (row.revision === undefined || grant(row.revision)) &&
      (row.account === null || text(row.account))) &&
    unique(data.outbound, (row) => paired(row) && stamp(row.binding) && typeof row.online === "boolean" &&
      (row.model === null || text(row.model) && /^qwen[a-z0-9.-]+$/.test(row.model)));
}

function failure(error) {
  if (error.code === "bad_ui_token") return "Neura restarted. Refresh the page and review sharing again. No retry sent.";
  if (error.status === 403) return `Access denied. ${LOCAL}`;
  if (error.status === 404) return "Update and restart Neura on both computers to use this text chat.";
  if (error.status === 409) return "The pairing, account or sharing changed. Review again. No retry sent.";
  return "Could not confirm the change. Refresh sharing to check access. No retry sent.";
}

function device(row, ...details) {
  return el("div", { class: "toolbar paired-name" }, el("strong", {}, el("bdi", { text: row.name })),
    el("span", { class: "mono", text: peerID(row.id) }), details);
}

export function createPairedQwen() {
  const node = el("section", { class: "card paired-qwen", "aria-labelledby": "paired-qwen-title" });
  const title = el("h3", { id: "paired-qwen-title", text: "Text chat through another computer" });
  if (!globalThis.location || !onThisComputer()) {
    node.append(title, note(ABOUT), note(LOCAL));
    return { node, show() {}, hide() {}, refresh() {}, learn() {} };
  }

  const reload = el("button", { type: "button", class: "btn btn-small", text: "Refresh sharing", onclick: () => refresh() });
  const status = el("div", { role: "status", class: "muted" });
  const above = el("p", { class: "panel-sub", hidden: true });
  const rows = el("div");
  node.append(el("div", { class: "toolbar" }, title, el("span", { class: "spacer" }), reload), note(ABOUT), above, status, rows);
  let shown = false;
  let reading = false;
  let saving = false;
  let revision = 0;
  let drawn = "";

  function sync() {
    reload.disabled = rows.inert = reading || saving;
  }

  function clear() {
    drawn = "";
    fill(rows);
  }

  function current(control) {
    return shown && onThisComputer() && rows.contains(control) && !control.disabled;
  }

  async function change(row, account, previous, opener, select) {
    if (saving || reading || !current(opener)) return;
    const action = account ? opener.textContent : "Revoke access";
    const target = who(row);
    const question = account ? `Allow ${target} to chat through ${account.label} (${account.id}) on this computer? ` +
      (previous ? `This replaces access to ${previous}. ` : "") + `${SCOPE} ${QUOTA} Only allow a hub you trust. This does not grant Manage access.`
      : `Stop ${target} from using ${previous} for this text chat? The devices stay paired and other permissions do not change.`;
    const before = revision;
    const allowed = () => revision === before && current(opener) && (!account || select.value === account.id);
    if (!await ask(`${action}?`, question, action)) return;
    if (reading || saving || !allowed()) {
      if (shown) setText(status, "Sharing changed. Review again. Nothing sent.");
      return;
    }
    saving = true;
    sync();
    setText(status, "Updating the text chat…");
    let result;
    try {
      const reply = await post(`${PATH}/share`, { device: row.id, account: account?.id ?? null, stamp: account?.stamp ?? null,
        expected: row.revision === undefined ? row.grant : row.revision, confirm: true }, { retryToken: false, shouldSend: allowed });
      if (reply?.ok !== true) throw new Error();
      result = account ? `Saved. ${target} can use this text chat.` : `Qwen access revoked for the text chat of ${target}. Other permissions stay.`;
    } catch (error) {
      result = failure(error);
    } finally {
      saving = false;
      clear();
      sync();
      if (shown) refresh(before === revision ? result : "");
    }
  }

  function host(row, accounts) {
    const active = accounts.find((item) => item.id === row.account);
    const previous = row.grant ? active?.label ?? "the unavailable account" : null;
    const select = el("select", { class: "select", autocomplete: "off", "aria-label": `Web account for ${who(row)}` },
      el("option", { value: "", text: "Choose web account" }), accounts.map(({ id, label }) => el("option", { value: id, text: label })));
    const chosen = () => accounts.find((item) => item.id === select.value);
    const save = el("button", { class: "btn btn-small btn-primary", type: "button", "aria-haspopup": "dialog", onclick() {
      const account = chosen();
      if (account) change(row, account, previous, save, select);
    } });
    const revoke = el("button", { class: "btn btn-small btn-danger", type: "button", text: "Revoke", "aria-haspopup": "dialog",
      "aria-label": `Revoke text chat · ${who(row)}`, onclick: () => change(row, null, previous, revoke) });
    function update() {
      const account = chosen();
      const action = !row.grant ? "Share Qwen" : account && account === active ? "Share again" : "Switch account";
      setText(save, action);
      save.setAttribute("aria-label", `${action} · ${who(row)}`);
      save.disabled = !account;
    }
    select.addEventListener("change", update);
    update();
    const state = !row.grant ? badge("Off", "outline") : active ? [badge("Permission saved", "accent"), active.label] : badge("Account unavailable", "warn");
    return el("div", { class: "toolbar paired-peer" }, device(row, state), accounts.length > 0 && [select, save],
      row.grant && [revoke, el("span", { class: "muted small paired-scope", text: "Revoke ends only this text chat. Other permissions stay." })]);
  }

  function remote(row) {
    const shared = row.grant && row.model;
    const chat = el("button", { type: "button", class: "btn btn-small btn-primary", text: "Chat", "aria-label": `Chat · ${who(row)}`,
      "aria-haspopup": "dialog", onclick() {
        if (current(chat) && !reading && !saving) openDeviceChat(row);
      } });
    const help = !row.online ? "Wake the device, open Neura and refresh sharing. Check both apps are up to date."
      : !shared ? "Share Qwen in Accounts on that computer, under this same title, then refresh here." : null;
    return el("div", { class: "toolbar paired-peer" }, device(row, row.online ? badge("Online", "ok") : badge("Offline", "warn"),
      shared ? [badge("Shared", "accent"), row.model] : row.online && badge("Not shared", "outline")),
      help ? el("span", { class: "muted", text: help }) : chat);
  }

  function draw({ accounts, inbound, outbound, roster_error }) {
    const shape = JSON.stringify([accounts, inbound, outbound, roster_error]);
    if (shape === drawn) return;
    drawn = shape;
    if (!roster_error && !inbound.length && !outbound.length) {
      fill(rows, el("p", { class: "panel-sub" }, "In ", el("a", { class: "btn-link", href: "#local", text: "Local models → Devices" }),
        ", choose “Pair with another Neura instance” on the computer signed in to Qwen and “Add device” on the other."));
      return;
    }
    fill(rows, roster_error && el("p", { class: "inline-error", role: "alert", text: "Could not check paired hosts. Refresh sharing to try again." }),
      (!roster_error || inbound.length > 0) && note(`${SENT} ${QUOTA}`),
      !roster_error && outbound.length > 0 && [el("h4", { class: "subhead", text: "Chat through another computer" }), outbound.map(remote)],
      inbound.length > 0 && [el("h4", { class: "subhead", text: "Share from this computer" }),
        note(accounts.length ? "Off by default, separate from Manage. Share only with a hub you trust. If the login changes, choose the account and share again."
          : "Sign in to a web account on this computer first. When Qwen confirms it, refresh sharing."),
        inbound.map((row) => host(row, accounts))]);
  }

  // Checking a host can check its login. Refresh on demand, never on the Accounts sign-in timer.
  async function refresh(message = "") {
    if (!shown || !onThisComputer() || reading || saving) return;
    const attempt = ++revision;
    reading = true;
    sync();
    setText(status, message || "Checking the text chat…");
    try {
      const data = await get(PATH);
      if (attempt !== revision) return;
      if (!valid(data)) throw new Error();
      draw(data);
      setText(status, message);
    } catch (error) {
      if (attempt !== revision) return;
      clear();
      const why = [403, 404].includes(error.status) ? failure(error) : "Sharing unavailable for this text chat. Refresh sharing to try again.";
      setText(status, message ? `${message} ${why}` : why);
    } finally {
      if (attempt === revision) {
        reading = false;
        sync();
      }
    }
  }

  return {
    node, refresh,
    /** The names of devices with permissions of the other kind: those that may use this computer, and those this one may use. */
    learn({ here, there }) {
      const list = (names) => [...new Set(names)].join(" and ");
      setText(above, [here.length && `What else ${list(here)} may use here is set above, under “What other computers may use here”.`,
        there.length && `Other use of the accounts on ${list(there)} is set above, under “Accounts on other devices”.`].filter(Boolean).join(" "));
      above.hidden = !above.textContent;
    },
    show() {
      if (shown) return;
      shown = true;
      refresh();
    },
    hide() {
      shown = reading = false;
      revision++;
      clear();
      setText(status, "");
    },
  };
}
