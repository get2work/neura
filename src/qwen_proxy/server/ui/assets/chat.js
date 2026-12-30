// Chat tab: talk to the proxy's own models through POST /v1/chat/completions, as an agent would. The conversation
// (attachments and the optional API key included) lives in this page's memory only, so a reload starts over; only
// the chosen model is remembered in localStorage. Replies stream as SSE; the reasoning shows collapsed above the
// answer; Markdown is built as DOM (markdown.js). Nothing a reply holds may leave the tab stuck: a reply the renderer
// cannot format shows as plain text, and every path that set the tab busy sets it back, whatever threw.

import { el, fill, setText, copyButton, fmtInt, fmtDuration, fmtSpan, fmtBytes, plural } from "./dom.js";
import { icon } from "./icons.js";
import { render as markdown, settled } from "./markdown.js";
import { MAX_DOCUMENTS, MAX_IMAGES, MAX_FILE_BYTES, LOCAL_IMAGES, LIMITS_TEXT, attachment, filesFrom, read, cancel, part, chip, sentList, isText } from "./attachments.js";
import { MODEL_LIMIT, WEB_CHECK, WEB_VERIFY, baseOf, limitFor, limitName, untilText, backText, clockText, liveText } from "./limits.js";
import { chatRoutes, routeOf } from "./chat_routes.js";
import { openDeviceChat } from "./device_qwen_chat.js";

const VISION_LIMITS = `up to ${MAX_IMAGES} PNG, JPEG, GIF or WebP images per message, ${fmtBytes(MAX_FILE_BYTES)} each`;
const QUIET_MS = 4000;
// A streaming reply is redrawn at most every RENDER_MS, and less often when a redraw takes long (4x its cost, up to
// MAX_RENDER_MS), so a big reply cannot keep the page busy.
const RENDER_MS = 60;
const MAX_RENDER_MS = 1000;
const NOT_FORMATTED = "Could not format this reply, so it is shown as plain text.";
const SUGGESTIONS = [
  "Explain what a reverse proxy does, in three sentences.",
  "Write a Python function that retries an HTTP call with exponential backoff.",
  "What can you tell me about yourself and your context window?",
];
// Titles for the error replies the proxy sends (errors.py codes); anything else shows the proxy's own message.
const ERROR_TITLES = {
  __proto__: null,
  quota_exhausted: "Qwen's chat limit is used up",
  upload_quota_exhausted: "Qwen's file-upload limit is used up",
  rate_limit_exceeded: "Qwen is rate limiting",
  captcha_required: "Qwen wants a captcha solved",
  qwen_blocked: "Proxy web session cooldown",
  model_not_found: "That model is not available",
  invalid_api_key: "Qwen refused the login",
  upstream_timeout: "Qwen did not answer in time",
  upstream_error: "Qwen's reply broke off",
};

function localError(code, status) {
  if (code === "local_context") return "This conversation exceeds the local context limit";
  if (code === "local_timeout") return "The local model timed out";
  if (code === "local_unavailable" || code === "model_not_found") return "Local model unavailable";
  if (code === "provider_busy" || code === "local_busy" || status === 429) return "Local server busy";
  return "Local request failed";
}

// getRandomValues works over a private HTTP connection as well as on loopback.
function newAgent() {
  return "chat-" + crypto.getRandomValues(new Uint32Array(4)).join("-");
}

/** Runs `fn`; a throw is logged and goes no further, so one broken piece cannot leave the chat stuck. */
function safely(what, fn) {
  try {
    return fn();
  } catch (error) {
    console.error(`chat: ${what} failed`, error);
    return undefined;
  }
}

const hasFiles = (event) => [...(event.dataTransfer?.types ?? [])].includes("Files");

// A screenshot pasted from the clipboard is always "image.png": give it a name that tells pastes apart.
function pastedName(file) {
  if (file.name && file.name !== "image.png") return file.name;
  const stamp = new Date().toTimeString().slice(0, 8).replaceAll(":", "");
  return `pasted-${stamp}.${(file.type.split("/")[1] || "png").replace("jpeg", "jpg")}`;
}

export function createChat(panel, { onCaptcha = null, onBusy = null, onLimit = null, usage = null, showRequests = null } = {}) {
  const messages = [];
  const pending = [];
  const chips = new Map();
  let agent = newAgent();
  let busy = false;
  let controller = null;
  let follow = true;
  let captcha = null;
  let apiKey = "";
  let keyChanged = false;
  let checkingKey = null;
  let waitingToSend = null;
  let dropped = "";
  let acknowledged = null;
  const countdowns = new Set();

  // ---- header: the model picker, the API key and New chat ----

  const auth = () => (apiKey ? { Authorization: `Bearer ${apiKey}` } : {});
  const routes = chatRoutes({ auth,
    kept: () => messages.length || pending.length || input.value !== "",
    clear() {
      // An earlier Qwen catalog read must not hold Send after switching away and back.
      checkingKey = null;
      keyChanged = false;
      clearThread();
    },
    changed() {
      syncRoute();
      syncAttachments();
      syncLimits();
    },
  });
  const { picker } = routes;
  const vision = () => routes.card()?.capabilities?.vision === true;
  const newButton = el("button", { class: "btn btn-sm", type: "button", "aria-label": "New chat", onclick: () => reset() },
    icon("plus", { size: 15 }), el("span", { class: "btn-text", text: "New chat" }));
  const keyText = el("span", { class: "btn-text", text: "API key" });
  const keyButton = el("button", { class: "btn btn-sm key-btn", type: "button", "aria-expanded": "false", "aria-controls": "chat-key-row",
    title: "A Qwen API key for servers without a login of their own", onclick: () => showKey(keyRow.hidden) }, icon("key", { size: 15 }), keyText);
  const keyInput = el("input", { class: "input mono", id: "chat-key", type: "password", autocomplete: "off", spellcheck: "false",
    placeholder: "refresh|access pair or access token", "aria-describedby": "chat-key-note",
    oninput: changeKey, onchange() {
      changeKey();
      refreshKey();
    } });
  const keyRow = el("div", { class: "chat-key", id: "chat-key-row", hidden: true },
    el("label", { for: "chat-key", text: "Qwen API key" }), keyInput,
    el("button", { class: "btn btn-sm", type: "button", text: "Clear", onclick: () => {
      keyInput.value = "";
      changeKey();
      refreshKey();
      keyInput.focus();
    } }),
    el("p", { class: "inline-note", id: "chat-key-note", text: "Changing or clearing the key starts a new chat and clears the draft and files. "
      + "Only for a server without a Qwen login. Sent to /v1 as Authorization: Bearer, kept in memory until reload." }));
  // Under the picker while the chosen model is one Qwen refuses now; it can still be sent (the limit may be over).
  const limitText = el("span", { class: "chat-limit-text" });
  const limitNote = el("div", { class: "chat-limit", id: "chat-limit", role: "note", hidden: true }, icon("alert", { size: 16 }), limitText,
    el("button", { class: "btn-link", type: "button", text: "Pick another model", onclick: () => picker.focus() }));
  const routeBadge = el("span", { class: "badge" });
  const routeText = el("span");
  const notice = el("div", { class: "chat-notice", role: "note" }, icon("bolt", { size: 16 }), routeText,
    showRequests ? el("button", { class: "btn-link", type: "button", text: "View requests", onclick: showRequests }) : null);

  // ---- the conversation ----

  const log = el("div", { class: "chat-log", role: "log", "aria-label": "Conversation", "aria-live": "off", tabindex: "0" });
  const attachHint = el("p", { class: "muted" });
  const empty = el("div", { class: "chat-empty" },
    el("div", { class: "chat-empty-mark", "aria-hidden": "true" }, el("span", { class: "brand-mark" })),
    el("h3", { text: "Welcome to Neura" }),
    attachHint,
    el("div", { class: "chat-suggestions" }, SUGGESTIONS.map((text) =>
      el("button", { class: "suggestion", type: "button", text, onclick: () => {
        input.value = text;
        grow();
        input.focus();
      } }))));
  const scroller = el("div", { class: "chat-scroll" }, empty, log);
  const announcer = el("div", { class: "visually-hidden", role: "status", "aria-live": "polite" });
  const toBottom = el("button", { class: "fresh-pill chat-bottom", type: "button", hidden: true, onclick: () => {
    follow = true;
    scrollDown();
    toBottom.hidden = true;
  } }, icon("down", { size: 15 }), "Newest");
  const dropHint = el("span");
  const dropZone = el("div", { class: "drop-zone", hidden: true, "aria-hidden": "true" },
    el("div", { class: "drop-card" }, icon("upload", { size: 28 }), el("strong", { text: "Drop to attach" }), dropHint));

  // ---- the composer ----

  const input = el("textarea", { class: "chat-input", id: "chat-input", rows: "1", placeholder: "Message the model",
    "aria-label": "Message", "data-shortcut": "/", spellcheck: "true", oninput: () => grow() });
  const fileInput = el("input", { type: "file", multiple: true, hidden: true, tabindex: "-1", "aria-hidden": "true",
    onchange: () => {
      add([...fileInput.files].map((file) => ({ file })));
      fileInput.value = "";
      input.focus();
    } });
  const attachButton = el("button", { class: "icon-btn composer-attach", type: "button", "aria-label": `Attach files (${LIMITS_TEXT})`,
    title: `Attach files: ${LIMITS_TEXT}`, "aria-keyshortcuts": "Control+U", onclick: () => fileInput.click() }, icon("attach", { size: 18 }));
  const sendButton = el("button", { class: "send-btn", type: "button", "aria-label": "Send", title: "Send (Enter)", onclick: () => submit() }, icon("send", { size: 18 }));
  const stopButton = el("button", { class: "send-btn is-stop", type: "button", "aria-label": "Stop the reply", title: "Stop (Esc)", hidden: true, onclick: () => stop() }, icon("stop", { size: 16 }));
  const tray = el("ul", { class: "att-tray", "aria-label": "Attachments", hidden: true });
  const attNote = el("div", { class: "att-note", "aria-live": "polite", hidden: true });
  const box = el("div", { class: "composer-box" }, tray, el("div", { class: "composer-row" }, attachButton, input, sendButton, stopButton));
  const shortcut = el("span", {}, el("kbd", { text: "Ctrl" }), "+", el("kbd", { text: "U" }), " attach");
  const reload = el("span", { class: "muted" });
  const composer = el("div", { class: "composer" }, box, attNote, fileInput,
    el("div", { class: "composer-hint" },
      el("span", {}, el("kbd", { text: "Enter" }), " send ", el("kbd", { text: "Shift" }), "+", el("kbd", { text: "Enter" }), " new line ",
        el("kbd", { text: "Esc" }), " stop ", shortcut),
      el("span", { class: "spacer" }), reload));

  panel.append(
    el("div", { class: "chat-head" },
      el("div", { class: "panel-title" }, el("h2", { text: "Chat" })),
      el("div", { class: "chat-model" }, routes.provider, picker, routeBadge),
      el("span", { class: "spacer" }),
      el("button", { class: "btn btn-sm", type: "button", text: "Qwen on device", "aria-haspopup": "dialog", onclick: () => openDeviceChat() }),
      keyButton, newButton),
    routes.status,
    limitNote,
    keyRow,
    notice,
    el("div", { class: "chat-body" }, scroller, toBottom),
    composer, announcer, dropZone);

  scroller.addEventListener("scroll", () => {
    follow = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40;
    if (follow) toBottom.hidden = true;
  }, { passive: true });

  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      submit();
    } else if (event.key === "Escape" && busy) {
      event.preventDefault();
      stop();
    }
  });
  panel.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && busy && event.target !== input) stop();
    if (event.key.toLowerCase() === "u" && (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey) {
      event.preventDefault();
      fileInput.click();
    }
  });

  // Files: dropped anywhere on the tab, or pasted into the message box.
  let dragDepth = 0;
  panel.addEventListener("dragenter", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth++;
    dropZone.hidden = attachButton.disabled;
  });
  panel.addEventListener("dragover", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  });
  panel.addEventListener("dragleave", (event) => {
    if (!hasFiles(event)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) dropZone.hidden = true;
  });
  panel.addEventListener("drop", (event) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth = 0;
    dropZone.hidden = true;
    add(filesFrom(event.dataTransfer));
    input.focus();
  });
  // A file dropped beside the drop area would make the browser open it in place of the dashboard.
  for (const type of ["dragover", "drop"]) {
    document.addEventListener(type, (event) => {
      if (hasFiles(event) && !event.defaultPrevented) event.preventDefault();
    });
  }
  input.addEventListener("paste", (event) => {
    const files = filesFrom(event.clipboardData);
    if (!files.length) return;
    // Copying from an office app puts the text and a picture of it on the clipboard: paste the text as usual then.
    if (![...event.clipboardData.types].includes("text/plain")) event.preventDefault();
    add(files.map(({ file }) => ({ file, name: pastedName(file) })));
  });

  onCaptcha?.((value) => {
    captcha = value;
    for (const message of messages) if (message.waiting) message.paint();
  });

  function grow() {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 240)}px`;
  }

  function scrollDown() {
    scroller.scrollTop = scroller.scrollHeight;
  }

  function keepDown() {
    if (follow) scrollDown();
    else if (busy) toBottom.hidden = false;
  }

  function setBusy(value) {
    busy = value;
    sendButton.hidden = value;
    stopButton.hidden = !value;
    keyButton.disabled = keyInput.disabled = keyRow.querySelector("button").disabled = value || routes.local();
    routes.setBusy(value);
    safely("telling the page the chat is busy", () => onBusy?.(value));
  }

  // ---- the API key ----

  function showKey(open) {
    keyRow.hidden = !open;
    keyButton.setAttribute("aria-expanded", String(open));
    if (open) keyInput.focus();
  }

  function clearThread(focus = true) {
    reset(focus);
    clearPending();
    input.value = "";
    grow();
  }

  function changeKey() {
    if (routes.local()) return;
    const next = keyInput.value.trim();
    if (next === apiKey) return;
    apiKey = next;
    syncKey();
    clearThread(false);
    keyChanged = true;
    checkingKey = null;
    routes.invalidate("Finish editing the key to reload Qwen models.");
  }

  // Do not send each partial key as the user types it.
  function refreshKey() {
    if (!keyChanged || busy || routes.local()) return;
    keyChanged = false;
    const read = routes.load();
    checkingKey = read;
    read.finally(() => { if (checkingKey === read) checkingKey = null; });
  }

  function syncKey() {
    keyButton.classList.toggle("is-set", Boolean(apiKey));
    setText(keyText, apiKey ? "API key set" : "API key");
    // The text is hidden in a narrow window; the name must not be.
    keyButton.setAttribute("aria-label", apiKey ? "API key, set" : "API key");
  }

  // ---- attachments ----

  function add(entries) {
    if (!entries.length) return;
    dropped = "";
    acknowledged = null;
    const over = { file: 0, image: 0 };
    const caps = { file: MAX_DOCUMENTS, image: MAX_IMAGES };
    for (const entry of entries) {
      const att = safely("checking a file", () => attachment(entry.file, { ...entry, local: routes.local(), vision: vision() }));
      if (!att) continue;
      // Qwen takes 5 files and 5 images a message, as chat.qwen.ai does; refused ones count, they are removed first.
      if (pending.filter((a) => a.kind === att.kind).length >= caps[att.kind]) over[att.kind]++;
      else {
        pending.push(att);
        const view = chip(att, removeAttachment);
        chips.set(att.id, view);
        tray.append(view.node);
        if (att.state === "reading") read(att, () => safely("showing a file's progress", syncAttachments));
      }
    }
    dropped = [
      over.file ? `Only ${MAX_DOCUMENTS} files besides images fit in one message: ${plural(over.file, "file was", "files were")} not added.` : "",
      over.image ? `Only ${MAX_IMAGES} images fit in one message: ${plural(over.image, "image was", "images were")} not added.` : "",
    ].filter(Boolean).join(" ");
    syncAttachments();
  }

  function removeAttachment(att) {
    const at = pending.indexOf(att);
    if (at < 0) return;
    if (att.state === "reading") cancel(att);
    pending.splice(at, 1);
    chips.get(att.id)?.node.remove();
    chips.delete(att.id);
    dropped = "";
    // Focus stays in the tray: on the chip that took this one's place, else the one before, else the message box.
    const next = pending[at] ?? pending[at - 1];
    (next ? chips.get(next.id).remove : input).focus();
    syncAttachments();
  }

  /** Files a code/ model would be refused: the Qwen Code route takes images and text it can inline, nothing else. */
  function refusedByRoute() {
    if (routes.local() || routeOf(picker.value || "") !== "code") return [];
    return pending.filter((att) => att.state !== "error" && att.kind !== "image" && !isText(att));
  }

  // Also check earlier turns: vision can be turned off in Local settings between messages.
  function localConflict() {
    if (!routes.local() || !routes.ready()) return "";
    const unsupported = (att) => !vision() || att.kind !== "image" || !LOCAL_IMAGES.includes(att.mime);
    if (messages.some((m) => m.attachments?.some(unsupported))) return "This local model cannot read images in this conversation. Enable vision or start a new chat.";
    if (pending.some(unsupported)) return vision() ? "Local chat takes text and inline images only. Remove unsupported files." : "This local model takes text only. Remove attachments to send.";
    return "";
  }

  function syncAttachments() {
    const refused = new Set(refusedByRoute());
    for (const att of pending) chips.get(att.id)?.update({ warn: refused.has(att) ? "refused by Qwen Code" : null });
    tray.hidden = !pending.length;
    box.classList.toggle("has-attachments", pending.length > 0);
    const reading = pending.filter((att) => att.state === "reading");
    const broken = pending.filter((att) => att.state === "error");
    const parts = [];
    let tone = "info";
    if (dropped) {
      parts.push(dropped);
      tone = "warn";
    }
    const conflict = localConflict();
    if (conflict) {
      parts.push(conflict);
      tone = "bad";
    } else if (broken.length) {
      parts.push(`${names(broken)} cannot be sent: remove ${broken.length === 1 ? "it" : "them"} to send the message.`);
      tone = "bad";
    }
    if (refused.size) {
      parts.push(`${picker.value} goes through Qwen Code, which takes images and text files only; the proxy will refuse ${names([...refused])}. `
        + (acknowledged === conflictKey() ? "Press Send again to send it anyway." : "Pick a web model or remove the file."));
      if (tone !== "bad") tone = "warn";
    }
    if (reading.length) {
      const total = reading.reduce((sum, att) => sum + att.size, 0);
      const done = reading.reduce((sum, att) => sum + att.loaded, 0);
      parts.push(`Reading ${plural(reading.length, "file")}: ${fmtBytes(done)} of ${fmtBytes(total)}. Send waits until they are read.`);
    }
    // Send stays focusable while files are read or refused (pressing it says why), but looks and reads unavailable.
    const blocked = reading.length > 0 || broken.length > 0 || Boolean(conflict) || !routes.ready();
    box.classList.toggle("is-blocked", blocked);
    sendButton.setAttribute("aria-disabled", String(blocked));
    sendButton.title = !routes.ready() ? "Pick an available model first" : conflict || (broken.length
      ? "Remove the files that cannot be sent first" : reading.length ? "Waiting for the files to be read" : "Send (Enter)");
    attNote.hidden = !parts.length;
    attNote.className = `att-note is-${tone}`;
    setText(attNote, parts.join(" "));
    // The tray and the note take room from the conversation: keep its end in view when it was.
    if (follow) scrollDown();
  }

  function names(list) {
    const all = list.map((att) => att.name);
    if (all.length > 3) return `${all.slice(0, 2).join(", ")} and ${all.length - 2} more`;
    return all.length > 1 ? `${all.slice(0, -1).join(", ")} and ${all.at(-1)}` : all[0];
  }

  function conflictKey() {
    const refused = refusedByRoute();
    return refused.length ? `${picker.value}:${refused.map((att) => att.id).join(",")}` : null;
  }

  function clearPending() {
    for (const att of pending) if (att.state === "reading") cancel(att);
    pending.length = 0;
    chips.clear();
    tray.replaceChildren();
    dropped = "";
    acknowledged = null;
    syncAttachments();
  }

  // ---- models ----

  function syncRoute() {
    const id = routes.card()?.id;
    const route = id ? routeOf(id) : null;
    const local = routes.local();
    keyButton.hidden = local;
    keyButton.disabled = keyInput.disabled = keyRow.querySelector("button").disabled = busy || local;
    if (local) showKey(false);
    setText(reload, local ? "Reloading clears this conversation." : "Reloading clears this view, not your Qwen history.");
    fileInput.disabled = attachButton.disabled = shortcut.hidden = local && !vision();
    if (local) fileInput.setAttribute("accept", LOCAL_IMAGES.join(","));
    else fileInput.removeAttribute("accept");
    const limits = local ? VISION_LIMITS : LIMITS_TEXT;
    const kind = local ? "images" : "files";
    const attachTitle = attachButton.disabled ? "Images require a local vision model" : `Attach ${kind} (${limits})`;
    attachButton.setAttribute("aria-label", attachTitle);
    attachButton.title = attachTitle;
    setText(dropHint, limits);
    setText(attachHint, attachButton.disabled ? (id ? "This local model accepts text only." : "Choose an available local model to chat.")
      : `Attach ${local ? "images" : "images and files"} with the clip, by dropping them here or by pasting (${limits}).`);
    routeBadge.hidden = notice.hidden = !route;
    notice.classList.toggle("is-code", route === "code");
    if (local) {
      routeBadge.className = "badge badge-accent";
      setText(routeBadge, vision() ? "Local vision" : "Local text");
      const card = routes.card();
      const context = card?.context_length ? ` Context: ${fmtInt(card.context_length)} tokens.` : "";
      const output = card?.max_output_tokens ? ` Max output: ${fmtInt(card.max_output_tokens)} tokens.` : "";
      fill(routeText, el("strong", { class: "mono", text: routes.destination() }),
        ` · Each turn sends the full conversation${vision() ? ", including images," : ""} to this device.${context}${output} `,
        el("a", { class: "btn-link", href: "#local", text: "Local settings" }));
    } else if (route === "code") {
      routeBadge.className = "badge badge-accent";
      setText(routeBadge, "Qwen Code");
      setText(routeText, "Messages to code/ models go through api.qwen.ai and count against the weekly Agent limit, the same one your agents' Qwen Code turns use. It takes images and text files.");
    } else {
      routeBadge.className = "badge badge-outline";
      setText(routeBadge, route === "project" ? `project ${id.split("@")[1]}` : "web chat");
      setText(routeText, "Messages here go to Qwen like your agents' turns: they count against the same Qwen chat limit and show up in Requests.");
    }
  }

  const limitsNow = () => usage?.limits() ?? [];

  /** Marks the picker's options of models Qwen refuses now, and says so under the picker for the chosen one. */
  function syncLimits() {
    const limits = limitsNow();
    for (const option of routes.local() ? [] : picker.querySelectorAll("option")) {
      if (!option.value) continue; // the placeholder for a model no longer in the catalog
      const entry = limitFor(option.value, limits);
      const when = entry ? clockText(entry.recovers_at) : "";
      setText(option, entry ? `${option.value} · limit reached${when ? `, back ${when}` : ""}` : option.value);
      option.classList.toggle("is-limited", Boolean(entry));
    }
    const entry = !routes.local() && picker.value ? limitFor(picker.value, limits) : null;
    limitNote.hidden = !entry;
    picker.classList.toggle("is-limited", Boolean(entry));
    if (entry) picker.setAttribute("aria-describedby", "chat-limit");
    else picker.removeAttribute("aria-describedby");
    if (!entry) return;
    fill(limitText, `${limitName(entry)} limit reached: Qwen refuses ${picker.value} `,
      entry.recovers_at ? [`until ${clockText(entry.recovers_at)} (`, liveText((now) => backText(entry, now)), ")"] : "for now (reset time unknown)",
      ". The other models still work.");
  }
  usage?.onChange(() => safely("marking the limited models", syncLimits));

  // ---- messages ----

  function userNode(message) {
    return el("article", { class: "msg msg-user", "aria-label": "You" },
      message.attachments.length ? sentList(message.attachments) : null,
      message.text ? el("div", { class: "msg-bubble" }, el("div", { class: "msg-text", text: message.text })) : null,
      el("div", { class: "msg-tools" }, message.text ? copyButton(message.text, "Copy the message") : null));
  }

  function assistantMessage(model) {
    const message = {
      role: "assistant", model, local: routes.local(), content: "", reasoning: "", answeredBy: null, usage: null, error: null, sending: null,
      stopped: false, waiting: true, quietSince: 0, sent: performance.now(), firstByte: null, firstToken: null, firstAnswer: null, done: null,
      lastPaint: 0, frame: 0, interval: RENDER_MS,
    };
    const status = el("div", { class: "msg-status", role: "status" });
    const reasoningCount = el("span", { class: "num" });
    const reasoningWord = el("span", { class: "reasoning-word" });
    // The reasoning only grows: its text node gets the new part, not the whole text again.
    const reasoningText = document.createTextNode("");
    let reasoningShown = 0;
    const reasoningBody = el("div", { class: "reasoning-body" }, reasoningText);
    const reasoning = el("details", { class: "reasoning", hidden: true },
      el("summary", {}, icon("chevron", { size: 14, className: "reasoning-chevron" }), reasoningWord, reasoningCount),
      reasoningBody);
    const body = el("div", { class: "msg-md" });
    const meta = el("div", { class: "msg-meta num" });
    const tools = el("div", { class: "msg-tools", hidden: true });
    const source = message.local ? `${model} · ${routes.destination()}` : model;
    const node = el("article", { class: "msg msg-assistant", "aria-label": `Reply from ${source}` },
      el("div", { class: "msg-avatar", "aria-hidden": "true" }, el("span", { class: "brand-mark is-small" })),
      el("div", { class: "msg-main" },
        el("div", { class: "msg-head" }, el("span", { class: "msg-model mono", text: source })),
        status, reasoning, body, meta, tools));
    message.node = node;

    // While the reply streams, its finished blocks are rendered once (up to `settledAt`) and only the rest (`tail`)
    // again on each paint; the whole reply is rendered once more when it is done.
    const settledEnd = settled();
    let settledAt = 0;
    let tail = [];
    let unformatted = false;
    let broken = false;

    function formatted(text) {
      const fragment = document.createDocumentFragment();
      try {
        fragment.append(markdown(text));
      } catch (error) {
        console.error("chat: could not format a reply", error);
        unformatted = true;
        fragment.replaceChildren(el("div", { class: "msg-text", text }));
      }
      return fragment;
    }

    function drawBody() {
      if (message.done) {
        unformatted = false;
        const content = message.content ? formatted(message.content) : null;
        fill(body, content, unformatted ? el("p", { class: "inline-note msg-plain", text: NOT_FORMATTED }) : null);
        if (message.error) renderError(message, body);
        return;
      }
      for (const node of tail) node.remove();
      const end = settledEnd(message.content);
      if (end > settledAt) {
        body.append(formatted(message.content.slice(settledAt, end)));
        settledAt = end;
      }
      const rest = formatted(message.content.slice(settledAt));
      tail = [...rest.childNodes];
      body.append(rest);
    }

    // Last resort when drawing failed some other way: the text as it is, and the error card.
    function drawPlain() {
      fill(body, el("div", { class: "msg-text", text: message.content }), el("p", { class: "inline-note msg-plain", text: NOT_FORMATTED }));
      if (message.done && message.error) safely("showing the error", () => renderError(message, body));
      if (message.done) safely("showing the reply's figures", () => renderMeta(message, meta, tools));
    }

    message.paint = (force = false) => {
      const now = performance.now();
      if (!force && now - message.lastPaint < message.interval) {
        if (!message.frame) message.frame = setTimeout(() => {
          message.frame = 0;
          message.paint(true);
        }, message.interval);
        return;
      }
      clearTimeout(message.frame);
      message.frame = 0;
      message.lastPaint = now;
      if (!broken) {
        try {
          draw(now);
        } catch (error) {
          console.error("chat: could not show a reply", error);
          broken = true;
        }
      }
      if (broken) safely("showing a reply as text", drawPlain);
      message.interval = Math.min(MAX_RENDER_MS, Math.max(RENDER_MS, (performance.now() - now) * 4));
    };

    function draw(now) {
      // Reasoning: collapsed; its summary says how much and for how long.
      reasoning.hidden = !message.reasoning;
      if (message.reasoning) {
        if (message.reasoning.length > reasoningShown) reasoningText.appendData(message.reasoning.slice(reasoningShown));
        reasoningShown = message.reasoning.length;
        const thinking = message.firstAnswer === null && !message.done;
        reasoning.classList.toggle("is-live", thinking);
        setText(reasoningWord, thinking ? "Thinking" : "Reasoning");
        const span = (message.firstAnswer ?? message.done ?? now) - message.firstToken;
        setText(reasoningCount, ` · ${plural(message.reasoning.length, "character")} · ${fmtDuration(span)}`);
      }
      drawBody();
      body.classList.toggle("is-streaming", !message.done && Boolean(message.content));
      // Waiting: say what the line is doing, and a captcha when the proxy reports one.
      if (message.waiting && !message.error) {
        const waited = (now - message.sent) / 1000;
        let text = message.firstByte === null ? (message.sending ? `Sending ${message.sending}` : "Sending") : "Waiting for Qwen";
        if (message.local) text = `Waiting for the local model${waited >= 2 ? ` · ${fmtSpan(waited)}` : ""}`;
        else if (captcha?.blocked) text = "The proxy reported a web verification block. See the banner above.";
        else if (captcha?.pending) text = `Qwen wants a captcha solved; this reply continues once it is (${captcha.solver?.solving ? "the proxy is solving it" : "see the banner above"}).`;
        else if (message.quietSince && now - message.quietSince > QUIET_MS) text = `Qwen is quiet; the proxy keeps the line open (${fmtSpan(waited)})`;
        else if (waited >= 2) text = `${text} · ${fmtSpan(waited)}`;
        fill(status, el("span", { class: "typing", "aria-hidden": "true" }, el("i"), el("i"), el("i")), el("span", { text }));
        status.hidden = false;
      } else {
        status.hidden = true;
      }
      if (message.done) renderMeta(message, meta, tools);
    }
    return message;
  }

  /** Models to offer instead of one Qwen refuses: the same route, not limited, base ids first. */
  function alternatives(failed, qwenModel) {
    const limits = limitsNow();
    const out = new Set([baseOf(failed), baseOf(qwenModel)].filter(Boolean));
    const route = routeOf(failed);
    const project = failed.split("@")[1];
    return routes.models()
      .filter((id) => routeOf(id) === route && id.split("@")[1] === project && !out.has(baseOf(id)) && !limitFor(id, limits))
      .sort((a, b) => Number(/-(thinking|fast|nothink)(@|$)/.test(a)) - Number(/-(thinking|fast|nothink)(@|$)/.test(b)))
      .slice(0, 2);
  }

  function switchTo(id, failed) {
    if (busy || !routes.models().includes(id) || messages.at(-1) !== failed) return;
    const user = messages[messages.indexOf(failed) - 1];
    clearThread();
    routes.alternative(id);
    messages.push(user);
    log.append(user.node);
    showEmpty();
    start();
  }

  /** The card for a model Qwen refuses: which one, when it is back, and other models to send to. */
  function limitCard(message, retry, edit) {
    const { text, model, recoversAt, retryAfter } = message.error;
    const entry = { model: model || baseOf(message.model) || message.model, message: text,
      recovers_at: recoversAt ?? (retryAfter ? new Date(Date.now() - (performance.now() - message.done) + retryAfter * 1000).toISOString() : null) };
    const others = alternatives(message.model, model);
    retry.title = "Send it to the same model again";
    const pick = el("button", { class: "btn-link", type: "button", text: "Choose another model", onclick: () => picker.focus() });
    return el("div", { class: "msg-error is-limit", role: "alert" },
      el("div", { class: "msg-error-head" }, icon("alert", { size: 16 }), el("strong", { text: `${limitName(entry)} limit reached` }),
        el("span", { class: "badge badge-warn num", text: "429" }), el("span", { class: "mono muted small", text: MODEL_LIMIT })),
      el("div", { class: "msg-error-text", text }),
      el("div", { class: "msg-error-when" }, entry.recovers_at
        ? [`Back at ${clockText(entry.recovers_at)} (`, liveText((now) => {
          const until = untilText(entry.recovers_at, now);
          return until === "now" ? "now" : `in ${until}`;
        }), ")."]
        : "Qwen did not say when it resets.", " Other models still work."),
      el("div", { class: "msg-error-actions" },
        others.length ? el("span", { class: "inline-note", text: "Switching clears your draft and starts a new chat with just this message." }) : null,
        others.map((id, index) => el("button", { class: `btn btn-sm${index ? "" : " btn-primary"}`, type: "button", onclick: () => switchTo(id, message) },
          "Send to ", el("span", { class: "mono", text: id }))),
        pick, retry, edit));
  }

  function renderError(message, body) {
    const { status, code, text, retryAfter } = message.error;
    const title = message.local ? localError(code, status) : ERROR_TITLES[code] ?? (status ? `The proxy answered ${status}` : "The request failed");
    const wait = el("span", { class: "num" });
    const retry = el("button", { class: "btn btn-sm", type: "button", onclick: () => retryFrom(message) }, icon("refresh", { size: 15 }), "Retry");
    // A refused request (a file the route cannot take, a bad id) is fixed in the message, not by sending it again.
    const edit = el("button", { class: "btn btn-sm", type: "button", title: "Put this message and its attachments back in the box; later turns are removed",
      onclick: () => editFrom(message) }, "Edit and send again");
    if (!message.local && code === MODEL_LIMIT) {
      body.append(limitCard(message, retry, edit));
      return;
    }
    const key = !message.local && status === 401 && !apiKey
      ? el("button", { class: "btn-link", type: "button", text: "Set an API key", onclick: () => showKey(true) }) : null;
    const card = el("div", { class: "msg-error", role: "alert" },
      el("div", { class: "msg-error-head" }, icon("alert", { size: 16 }), el("strong", { text: title }),
        status ? el("span", { class: "badge badge-bad num", text: String(status) }) : null,
        code ? el("span", { class: "mono muted small", text: code }) : null),
      el("div", { class: "msg-error-text", text }),
      el("div", { class: "msg-error-actions" }, retry, edit, key, retryAfter ? wait : null));
    body.append(card);
    if (retryAfter) countdown(message.done + retryAfter * 1000, retryAfter, wait, retry, code === "qwen_blocked", message.local);
  }

  // Counts down to the time the proxy named, then points at Retry. It stops when its card leaves the page (a repaint,
  // Retry, Edit) and when a new chat starts.
  function countdown(until, seconds, wait, retry, blocked, local) {
    let timer = 0;
    let counted = false;
    const tick = () => {
      countdowns.delete(timer);
      if (!wait.isConnected) return;
      const ms = until - performance.now();
      const left = Math.max(0, Math.ceil(ms / 1000));
      if (left) {
        setText(wait, `Retry-After ${seconds} s: ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")} left`);
        counted = true;
        timer = setTimeout(tick, ms - (left - 1) * 1000);
        countdowns.add(timer);
        return;
      }
      const next = local ? ". Try the local model again." : blocked ? `. ${WEB_CHECK}` : ": Qwen should take it now";
      setText(wait, `Retry-After ${seconds} s has passed${next}`);
      retry.classList.add("btn-primary");
      if (counted) setText(announcer, "The wait is over: the reply can be retried");
    };
    tick();
  }

  function renderMeta(message, meta, tools) {
    const parts = [];
    if (message.answeredBy && message.answeredBy !== message.model) parts.push(el("span", { title: "The model that answered" }, "answered by ", el("span", { class: "mono", text: message.answeredBy })));
    if (message.firstToken !== null) {
      parts.push(el("span", { title: "From sending to the first reasoning or answer text" }, `first token ${fmtDuration(message.firstToken - message.sent)}`));
    }
    parts.push(el("span", { title: "From sending to the end of the reply" }, `total ${fmtDuration(message.done - message.sent)}`));
    const { prompt_tokens: prompt, completion_tokens: completion } = message.usage ?? {};
    if (Number.isFinite(prompt) && Number.isFinite(completion) && prompt + completion > 0) {
      const kind = message.usage.estimated ? "estimated" : "measured";
      parts.push(el("span", { title: "Tokens as the proxy reported them" },
        `${fmtInt(prompt)} in · ${fmtInt(completion)} out (${kind})`));
      const from = message.firstToken ?? message.sent;
      const seconds = (message.done - from) / 1000;
      if (seconds > 0.2 && completion) parts.push(el("span", { title: "Output tokens per second after the first token" }, `${fmtInt(Math.round(completion / seconds))} tok/s`));
    } else if (message.estimatedInput) {
      parts.push(el("span", { text: `${fmtInt(message.estimatedInput)} in (estimated) · output usage unavailable` }));
    } else if (!message.error) {
      parts.push(el("span", { class: "muted", text: "token usage unavailable" }));
    }
    if (message.maxTokens) parts.push(el("span", { text: `output cap ${fmtInt(message.maxTokens)} tokens` }));
    if (message.local && message.finish === "length") parts.push(el("span", { class: "badge badge-warn", text: "output limit reached" }));
    if (message.stopped) parts.unshift(el("span", { class: "badge badge-warn", text: "stopped" }));
    fill(meta, parts.map((part, index) => [index ? el("span", { class: "meta-sep", "aria-hidden": "true", text: "·" }) : null, part]));
    meta.hidden = false;
    tools.hidden = !message.content;
    if (!tools.childElementCount && message.content) tools.append(copyButton(() => message.content, "Copy the reply as Markdown"));
  }

  function showEmpty() {
    empty.hidden = messages.length > 0;
    log.hidden = messages.length === 0;
  }

  // ---- sending ----

  function history() {
    // What the model sees: the turns so far, without failed replies; a stopped reply counts as what was said. A user
    // turn's content is the very value first sent (attachments included): the proxy reuses its Qwen chat only while
    // the earlier messages come back unchanged.
    return messages
      .filter((m) => m.role === "user" || (m.content && !m.error))
      .map((m) => ({ role: m.role, content: m.content }));
  }

  function submit() {
    const text = input.value.trim();
    if (busy || waitingToSend || (!text && !pending.length)) return;
    if (!routes.local() && (keyChanged || checkingKey)) {
      refreshKey();
      const read = checkingKey;
      const files = pending.slice();
      waitingToSend = read;
      read.then((loaded) => {
        if (waitingToSend !== read) return;
        waitingToSend = null;
        if (loaded && input.value.trim() === text && pending.length === files.length
            && files.every((file, i) => file === pending[i])) submit();
      });
      return;
    }
    if (!routes.ready()) {
      routes.focus();
      return;
    }
    if (localConflict() || pending.some((att) => att.state === "reading" || att.state === "error")) {
      syncAttachments();
      attNote.classList.add("is-shaken");
      setTimeout(() => attNote.classList.remove("is-shaken"), 400);
      const broken = pending.find((att) => att.state === "error");
      if (broken) chips.get(broken.id).remove.focus();
      return;
    }
    const conflict = conflictKey();
    if (conflict && acknowledged !== conflict) {
      acknowledged = conflict;
      syncAttachments();
      return;
    }
    // Earlier error cards no longer describe the last turn and cannot safely retry it.
    if (messages.at(-1)?.error) {
      for (const button of messages.at(-1).node.querySelectorAll(".msg-error-actions button")) button.hidden = true;
    }
    const sent = pending.slice();
    for (const att of sent) att.file = null;
    pending.length = 0;
    chips.clear();
    tray.replaceChildren();
    acknowledged = null;
    dropped = "";
    syncAttachments();
    input.value = "";
    grow();
    const content = sent.length ? [...(text ? [{ type: "text", text }] : []), ...sent.map(part)] : text;
    const message = { role: "user", text, content, attachments: sent };
    message.node = userNode(message);
    messages.push(message);
    log.append(message.node);
    showEmpty();
    follow = true;
    start();
  }

  function retryFrom(failed) {
    if (busy || !routes.ready() || messages.at(-1) !== failed || localConflict()) return;
    messages.pop();
    failed.node.remove();
    follow = true;
    start();
  }

  function editFrom(failed) {
    if (busy) return;
    const at = messages.indexOf(failed);
    const user = messages[at - 1];
    if (!user || user.role !== "user") return;
    for (const message of messages.splice(at - 1)) message.node.remove();
    clearPending();
    input.value = user.text;
    grow();
    for (const att of user.attachments) {
      pending.push(att);
      const view = chip(att, removeAttachment);
      chips.set(att.id, view);
      tray.append(view.node);
    }
    syncAttachments();
    showEmpty();
    setText(announcer, "The message is back in the box");
    input.focus();
  }

  // Nothing waits on a turn: what still escapes run() is logged here, not left as an unhandled rejection.
  function start() {
    run().catch((error) => console.error("chat: a turn failed", error));
  }

  async function run() {
    if (!routes.ready()) return;
    const model = routes.card().id;
    const local = routes.local();
    const stream = !local || routes.card()?.capabilities?.stream !== false;
    const activeAgent = agent;
    const reply = assistantMessage(model);
    // The tab is busy from here; the finally block below is the one way back, whatever throws in between.
    setBusy(true);
    controller = new AbortController();
    let files = 0;
    let shown = false;
    const ticker = setInterval(() => {
      if (reply.waiting) reply.paint(true);
    }, 1000);
    try {
      const request = history();
      const body = JSON.stringify({ model, agent_id: local ? undefined : agent, messages: request, stream });
      files = request.reduce((n, m) => n + (Array.isArray(m.content) ? m.content.filter((p) => p.type !== "text").length : 0), 0);
      // Every turn carries the whole history, so earlier attachments go out again: say how much is on its way.
      if (files) reply.sending = `${plural(files, "attachment")}, ${fmtBytes(body.length)} in all`;
      messages.push(reply);
      log.append(reply.node);
      shown = true;
      reply.paint(true);
      keepDown();
      const response = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: stream ? "text/event-stream" : "application/json", ...(local ? routes.headers() : auth()) },
        body,
        signal: controller.signal, cache: "no-store", credentials: local ? "omit" : "same-origin", referrerPolicy: "no-referrer", redirect: "error",
      });
      reply.firstByte = performance.now();
      if (local) {
        reply.estimatedInput = Number(response.headers.get("X-Local-Estimated-Prompt-Tokens"));
        reply.maxTokens = Number(response.headers.get("X-Local-Max-Tokens"));
      } else reply.answeredBy = response.headers.get("X-Qwen-Model");
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        const retryAfter = Number(response.headers.get("Retry-After"));
        reply.error = {
          status: response.status, code: data?.error?.code ?? null,
          text: data?.error?.message ?? (typeof data?.detail === "string" ? data.detail : `HTTP ${response.status}`),
          retryAfter: Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : null,
          model: typeof data?.error?.model === "string" ? data.error.model : null,
          recoversAt: typeof data?.error?.recovers_at === "string" ? data.error.recovers_at : null,
        };
        // The proxy now knows the chat limit is used up: the usage strip should say so too.
        if (!local && response.status === 429) safely("refreshing the usage", () => onLimit?.());
      } else if ((response.headers.get("Content-Type") ?? "").includes("text/event-stream")) {
        await readStream(response, reply);
      } else {
        // A server that ignored stream: true answers with one JSON object.
        const data = await response.json();
        const msg = data?.choices?.[0]?.message ?? {};
        reply.reasoning = typeof msg.reasoning_content === "string" ? msg.reasoning_content : "";
        reply.content = typeof msg.content === "string" ? msg.content : "";
        reply.usage = data?.usage ?? null;
        if (!local) reply.answeredBy = data?.qwen_model ?? reply.answeredBy;
        reply.finish = data?.choices?.[0]?.finish_reason;
        if (local && data?.error) reply.error = { code: data.error.code, text: data.error.message || "The local server returned an error." };
        reply.firstToken = performance.now();
      }
      if (local && !reply.content && !reply.error) reply.error = { text: "The local model returned no answer. Check its output limit in Local settings." };
    } catch (error) {
      if (error?.name === "AbortError") reply.stopped = true;
      else reply.error = { status: 0, code: null, text: error?.message === "Failed to fetch" ? "Neura is not responding." : String(error?.message ?? error), retryAfter: null };
    } finally {
      clearInterval(ticker);
      controller = null;
      reply.waiting = false;
      reply.done = performance.now();
      if (activeAgent !== agent) {
        setBusy(false);
        return;
      }
      if (reply.stopped && !reply.content && !reply.reasoning) {
        const stopped = local ? "Stopped before the local model answered." : "Stopped before Qwen answered.";
        reply.error = { status: 0, code: null, text: reply.firstByte === null && files ? "Stopped while sending." : stopped, retryAfter: null };
      }
      if (local && routes.ready() && routes.card()?.peer && reply.error) {
        if (reply.error.status === 403 || ["local_stale", "local_device"].includes(reply.error.code)) routes.load();
      }
      if (!local && reply.error?.code === "qwen_blocked") {
        reply.error.text = `The proxy paused web sends locally after a verification block. ${WEB_VERIFY} Wait for the cooldown before retrying.`;
      }
      if (!shown) {
        // It failed before it was shown: show it now, so the failure is seen.
        messages.push(reply);
        log.append(reply.node);
      }
      setBusy(false);
      reply.paint(true);
      safely("scrolling", keepDown);
      setText(announcer, reply.error ? `The reply failed: ${reply.error.text}` : reply.stopped ? "Reply stopped." : "Reply finished.");
      if (document.activeElement === document.body || document.activeElement === stopButton) input.focus();
    }
  }

  /** Reads the SSE body: `data:` events (chunks, the usage chunk, an error frame), `:` comments (keep-alives). */
  async function readStream(response, reply) {
    const reader = response.body.getReader();
    try {
      await readEvents(reader, reply);
    } finally {
      // Ends the response whichever way the reading stopped ([DONE], an error, Stop), so the connection is let go.
      reader.cancel().catch(() => {});
      reader.releaseLock();
    }
  }

  async function readEvents(reader, reply) {
    const decoder = new TextDecoder();
    let buffer = "";
    reply.quietSince = performance.now();
    for (;;) {
      const { value, done } = await reader.read();
      if (done) {
        if (reply.local && !reply.error && !reply.finish) reply.error = { text: "The local stream ended early." };
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      let cut;
      while ((cut = buffer.search(/\r?\n\r?\n/)) >= 0) {
        const event = buffer.slice(0, cut);
        buffer = buffer.slice(cut).replace(/^\r?\n\r?\n/, "");
        const data = event.split(/\r?\n/).filter((line) => line.startsWith("data:")).map((line) => line.slice(5).replace(/^ /, "")).join("\n");
        if (!data) continue; // a keep-alive comment: the line is open, Qwen is quiet
        if (data === "[DONE]") return;
        let chunk;
        try {
          chunk = JSON.parse(data);
        } catch {
          continue;
        }
        if (!chunk || typeof chunk !== "object") continue;
        if (chunk.error) {
          const err = typeof chunk.error === "object" ? chunk.error : { message: String(chunk.error) };
          reply.error = { status: reply.local ? err.status ?? null : null, code: err.code ?? null, text: err.message ?? "the stream ended with an error",
            retryAfter: (reply.local || err.code === "qwen_blocked") && Number.isFinite(err.retry_after) && err.retry_after > 0 ? err.retry_after : null,
            model: typeof err.model === "string" ? err.model : null, recoversAt: typeof err.recovers_at === "string" ? err.recovers_at : null };
          continue;
        }
        if (chunk.usage) reply.usage = chunk.usage;
        if (!reply.local && chunk.qwen_model) reply.answeredBy = chunk.qwen_model;
        if (chunk.choices?.[0]?.finish_reason) reply.finish = chunk.choices[0].finish_reason;
        const delta = chunk.choices?.[0]?.delta ?? {};
        const now = performance.now();
        if (typeof delta.reasoning_content === "string" && delta.reasoning_content) {
          reply.reasoning += delta.reasoning_content;
          reply.firstToken ??= now;
        }
        if (typeof delta.content === "string" && delta.content) {
          reply.content += delta.content;
          reply.firstToken ??= now;
          reply.firstAnswer ??= now;
        }
        if (Array.isArray(delta.tool_calls)) {
          // The chat sends no tools, so this is rare; show the call rather than drop it.
          for (const call of delta.tool_calls) reply.content += `\n\n\`tool call: ${call?.function?.name ?? "?"}\``;
        }
        if (reply.firstToken !== null) reply.waiting = false;
        reply.quietSince = now;
        reply.paint();
        keepDown();
      }
    }
  }

  function stop() {
    waitingToSend = null;
    controller?.abort();
  }

  function reset(focus = true) {
    stop();
    agent = newAgent();
    for (const timer of countdowns) clearTimeout(timer);
    countdowns.clear();
    messages.length = 0;
    log.replaceChildren();
    showEmpty();
    syncAttachments();
    setText(announcer, "New chat");
    if (focus) input.focus();
  }

  showEmpty();
  syncKey();
  return {
    show() {
      keyChanged = false;
      return routes.load();
    },
    hide() {
      routes.hide();
      waitingToSend = checkingKey = null;
    },
    reset,
    attach: () => fileInput.click(),
    busy: () => busy || Boolean(waitingToSend),
    /** Whether a reload of the page would lose something. */
    kept: () => messages.length > 0 || pending.length > 0 || input.value !== "" || keyInput.value !== "",
  };
}
