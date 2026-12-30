// A separate, temporary conversation. The host chooses the account and model.
import { get, post } from "./api.js";
import { openDialog } from "./dialog.js";
import { el, fill, setText, stateBox } from "./dom.js";

const PATH = "/paired-qwen";
const CHANGED = "This device or its Qwen sharing changed. Close this chat and check Accounts.";
const MAX_BYTES = 64 * 1024;
const bytes = (text) => new TextEncoder().encode(text).length;
const open = (dialog) => dialog.open && dialog.isConnected;

function shared(row) {
  return row?.online === true && typeof row.name === "string" && row.name.trim()
    && typeof row.id === "string" && /^d-[0-9a-f]{32}$/.test(row.id)
    && typeof row.binding === "string" && /^[0-9a-f]{64}$/.test(row.binding)
    && typeof row.grant === "string" && /^[0-9a-f]{32}$/.test(row.grant)
    && typeof row.model === "string" && /^qwen[a-z0-9.-]+$/.test(row.model);
}

async function devices(signal) {
  const { outbound, roster_error } = await get(PATH, { signal });
  if (roster_error || !Array.isArray(outbound)) throw new Error();
  const ids = new Set();
  for (const row of outbound) {
    if (ids.has(row?.id)) throw new Error();
    ids.add(row?.id);
  }
  return outbound.filter(shared);
}

function matches(rows, target) {
  return shared(target) && rows.some((row) => row.id === target.id && row.name === target.name
    && row.binding === target.binding && row.grant === target.grant && row.model === target.model);
}

function destination(row) {
  return el("span", { class: "setup-question" }, el("strong", {}, el("bdi", { text: row.name })),
    " · Qwen web · ", el("span", { class: "mono", text: row.model }), el("br"), el("span", { class: "mono muted", text: row.id }));
}

export function openDeviceChat(row) {
  if (document.querySelector("dialog.device-qwen[open]")) return;
  const target = row === undefined ? undefined : { ...row };
  openDialog("Qwen on device", (dlg) => {
    const { dialog } = dlg;
    dialog.classList.add("device-qwen");
    const controller = new AbortController();
    dialog.addEventListener("close", () => controller.abort());
    const close = el("button", { class: "btn", type: "button", text: "Close", onclick: dlg.close });
    const state = stateBox();
    const body = el("div", {}, state.node);
    const actions = el("div", { class: "toolbar", hidden: true });

    function review(selected) {
      fill(body, el("div", { class: "chat-notice is-code" }, destination(selected)),
        el("p", { class: "callout", text: "Each send shares the full text history of this dialog with this device and Qwen. "
          + "This uses the host account’s quota. Its Qwen history and memory may affect replies." }),
        el("p", { text: "The login stays on the host. No files, API keys or tools. Closing clears this dialog, not Qwen history." }));
      const start = el("button", { class: "btn btn-primary", type: "button", text: "Start chat", onclick() {
        if (open(dialog) && dialog.contains(start)) conversation(dialog, body, actions, selected);
      } });
      fill(actions, start);
      actions.hidden = false;
      close.focus();
    }

    async function load() {
      state.loading("Checking paired devices");
      try {
        const rows = await devices(controller.signal);
        if (!open(dialog)) return;
        if (target !== undefined) {
          if (matches(rows, target)) review(target);
          else state.empty("Device unavailable", CHANGED);
        } else if (!rows.length) {
          state.empty("No shared Qwen accounts online", "Check Accounts for paired devices and ask the host to share Qwen with this device.");
        } else {
          fill(body, el("p", { text: "Choose a device sharing Qwen" }), el("div", { class: "chat-suggestions" }, rows.map((item) => {
            const choose = el("button", { type: "button", class: "suggestion", onclick() {
              if (open(dialog) && dialog.contains(choose)) review(item);
            } }, destination(item));
            return choose;
          })));
        }
      } catch (error) {
        if (!open(dialog)) return;
        if (error.status === 403) state.error("Open Neura directly on this computer to use Qwen sharing.");
        else if (error.status === 404) state.error("Update and restart Neura on both devices to use Qwen sharing.");
        else state.error("Could not check paired hosts. See Accounts.", load);
      }
    }
    load();
    return { body: [body], actions: [close, actions], focus: close };
  });
}

function conversation(dialog, body, actions, row) {
  const history = [];
  let used = 0;
  let request = null;
  let locked = false;
  const log = el("div", { class: "chat-log", role: "log", "aria-label": "Device conversation", tabindex: "0" });
  const scroll = el("div", { class: "chat-scroll", hidden: true }, log);
  scroll.style.maxHeight = "42dvh";
  const input = el("textarea", { class: "chat-input", rows: "3", placeholder: "Message Qwen on this device",
    "aria-label": "Message Qwen on this device", autocomplete: "off", spellcheck: "false" });
  const status = el("p", { class: "inline-note", role: "status" });
  const send = el("button", { class: "btn btn-primary", type: "button", text: "Send", onclick: submit });
  const stop = el("button", { class: "btn", type: "button", text: "Stop", hidden: true, onclick() {
    if (!request) return;
    request.abort();
    ready("Stopped. This cannot recall a message already sent.");
  } });
  fill(body, el("div", { class: "chat-notice is-code" }, destination(row)), scroll,
    el("div", { class: "composer-box" }, input), el("div", { class: "composer-hint" }, status));
  fill(actions, stop, send);
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    if (!event.repeat) submit();
  });
  dialog.addEventListener("close", () => {
    request?.abort();
    history.length = 0;
    input.value = "";
    log.replaceChildren();
  });
  ready();

  function ready(message = "") {
    request = null;
    input.disabled = send.disabled = locked;
    stop.hidden = true;
    status.className = message ? "inline-error" : "inline-note";
    setText(status, message || "Enter to send · Shift + Enter for a new line · Each send includes this chat’s history.");
    if (!locked) input.focus();
  }

  async function submit() {
    if (request || locked || !open(dialog)) return;
    const content = input.value;
    if (!content.trim()) return ready("Enter a message first.");
    const size = bytes(content);
    if (used + size > MAX_BYTES) return ready("Shorten your message. The full text history must fit in 64 KiB.");
    const controller = new AbortController();
    request = controller;
    const { signal } = controller;
    input.disabled = send.disabled = true;
    stop.hidden = false;
    status.className = "inline-note";
    setText(status, "Checking device and sharing…");
    const active = () => open(dialog) && dialog.contains(input) && !signal.aborted;
    const shouldSend = () => active() && input.value === content;
    let sending = false;
    let message = "The draft changed. Review it before sending.";
    try {
      const rows = await devices(signal);
      if (!shouldSend()) return;
      if (!matches(rows, row)) {
        locked = true;
        message = CHANGED;
        return;
      }
      const turn = { role: "user", content };
      setText(status, "Waiting for Qwen…");
      sending = true;
      const reply = await post(`${PATH}/chat`, { device: row.id, binding: row.binding, grant: row.grant, model: row.model,
        messages: [...history, turn], confirm: true }, { signal, timeout: 180000, retryToken: false, shouldSend });
      if (!shouldSend()) return;
      if (typeof reply?.text !== "string" || !reply.text.trim()) throw new Error();
      const received = bytes(reply.text);
      if (received > MAX_BYTES) throw new Error();
      message = "";
      history.push(turn, { role: "assistant", content: reply.text });
      used += size + received;
      input.value = "";
      log.append(el("article", { class: "msg msg-user", "aria-label": "You" }, el("div", { class: "msg-bubble msg-text", text: content })),
        el("article", { class: "msg msg-assistant", "aria-label": "Qwen" }, el("div", { class: "msg-main" },
          el("strong", { class: "msg-model", text: "Qwen" }), el("div", { class: "msg-text", text: reply.text }))));
      scroll.hidden = false;
      scroll.scrollTop = scroll.scrollHeight;
      if (history.length >= 32 || used >= MAX_BYTES) {
        locked = true;
        message = "Chat limit reached (32 messages or 64 KiB). Close and start a new chat.";
      }
    } catch (error) {
      if (error.code === "bad_ui_token") message = "Neura restarted. Nothing sent to the host. Refresh the page before trying again.";
      else message = sending ? "No reply received. The host may have received your message. Check Accounts before sending again."
        : "Could not check paired hosts. Nothing sent. See Accounts.";
    } finally {
      if (active()) ready(message);
    }
  }
}
