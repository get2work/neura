// The live captcha of this computer's Chrome on the phone. The person solves it: each event of the finger goes out once and at
// once, with its own position and time. Nothing here adds, drops, smooths or delays one, or looks at the picture.

import { streamUrl } from "./api.js";
import { el, setText } from "./dom.js";

const PING_MS = 1000; // while pressed, the computer lets go of the mouse after 2 s without one
const SILENT_MS = 4000; // it answers each ping, so a longer silence is a dead line

// `end`: the computer closes after it; `again`: connecting once more can help.
const STATES = {
  __proto__: null,
  connecting: { text: "Connecting to the computer." },
  live: { text: "Slide it as you would at the computer. Nobody should move the mouse there meanwhile." },
  changed: { text: "The captcha changed. Look at it again and start over." },
  loading: { text: "The page at the computer is loading again." },
  solved: { text: "Solved. What was waiting for it goes on now.", end: true },
  blocked: { text: "Qwen blocked it. Wait a while, then look at it at the computer.", end: true },
  elsewhere: { text: "This one has to be solved at the computer.", end: true },
  gone: { text: "There is no captcha at the computer now.", end: true },
  busy: { text: "Another device has it open. Only one can at a time.", end: true, again: true },
  expired: { text: "This view has ended. It does after a pause, and after 10 minutes at the latest. Connect again to go on.", end: true, again: true },
  refused: { text: "The computer refused this device. Only devices on its WireGuard network can open it.", end: true },
  off: { text: "This is switched off at the computer.", end: true },
  lost: { text: "Chrome at the computer does not answer.", end: true, again: true },
  cut: { text: "The connection broke off. Is WireGuard still on?", end: true, again: true },
  // Also what a device gets that the computer does not let in: a browser does not say why a socket never opened.
  unopened: { text: "The connection could not be opened. Switch WireGuard on, and open this page at the computer’s own WireGuard address, as the link of an alert does.", end: true, again: true },
};

/** `closed(state)`: the person is done with it, or left; `state` is the last one. */
export function createCaptchaView({ closed }) {
  const heading = el("h1", { id: "captcha-view-title", tabindex: "-1" });
  const whose = el("p", { class: "muted" });
  const canvas = el("canvas", { class: "captcha-picture", role: "img", "aria-label": "Live picture of the captcha", hidden: true });
  const wait = el("span", { class: "spinner", "aria-hidden": "true" });
  const stage = el("div", { class: "captcha-stage" }, wait, canvas);
  const says = el("p", { class: "captcha-says", role: "status", "aria-live": "polite" });
  const reload = el("button", { class: "btn", type: "button", text: "Reload the page", onclick: () => send({ t: "reload" }) });
  const again = el("button", { class: "btn btn-primary", type: "button", text: "Connect again", onclick() {
    connect();
    heading.focus();
  } });
  const done = el("button", { class: "btn", type: "button", text: "Done", onclick: () => close() });
  const node = el("section", { class: "captcha-view", "aria-labelledby": heading.id, hidden: true },
    el("div", { class: "captcha-head" }, heading, whose), stage, says, el("div", { class: "captcha-actions" }, reload, again, done));

  let asked = null; // { account, label, computer } while the view is open
  let socket = null;
  let state = null;
  let ping = null;
  let silence = null;
  let pointer = null; // the one that is down
  let shown = null; // the number of the picture on the canvas
  let frames = 0; // pictures that came, and the newest of them that was drawn
  let drawn = 0;

  function name({ computer, label }) {
    setText(heading, computer ? `Captcha on ${computer}` : "Captcha");
    setText(whose, label ? `Account ${label}` : "");
    whose.hidden = !label;
  }

  function enter(next) {
    state = next;
    const { text, end = false, again: retry = false } = STATES[next];
    node.dataset.state = next;
    setText(says, text);
    stage.hidden = end;
    node.classList.toggle("is-over", end);
    reload.hidden = end;
    reload.disabled = next === "connecting" || next === "loading";
    again.hidden = !retry;
    if (end) drop();
  }

  /** Forgets the connection and the picture. */
  function drop() {
    clearInterval(ping);
    clearTimeout(silence);
    ping = null;
    const old = socket;
    socket = pointer = shown = null;
    drawn = ++frames; // one still being decoded is not drawn any more
    canvas.hidden = true;
    canvas.width = canvas.height = 0;
    wait.hidden = false;
    old?.close();
  }

  /** Not while the page is hidden: a phone stops it there, and the answers are read only once it is back. */
  function heard() {
    clearTimeout(silence);
    if (!document.hidden) silence = setTimeout(() => enter("cut"), SILENT_MS);
  }

  const send = (message) => socket?.send(JSON.stringify(message));

  function connect() {
    drop();
    enter("connecting");
    const own = new WebSocket(`${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}${streamUrl("/captcha-view/socket")}`);
    own.binaryType = "blob";
    let next = null; // the number of the picture that comes with the next binary message
    let opened = false;
    socket = own;
    own.onopen = () => {
      if (own !== socket) return;
      opened = true;
      send({ account: asked.account });
      ping = setInterval(() => send({ t: "ping" }), PING_MS);
      heard();
    };
    own.onmessage = ({ data }) => {
      if (own !== socket) return;
      heard();
      if (typeof data !== "string") {
        draw(data, next);
        return;
      }
      const message = JSON.parse(data);
      if (message.picture !== undefined) next = message.picture;
      else if (message.state in STATES) {
        name({ computer: message.computer ?? asked.computer, label: asked.label && (message.label ?? asked.label) });
        enter(message.state);
      }
    };
    own.onclose = () => {
      if (own === socket) enter(opened ? "cut" : "unopened");
    };
  }

  async function draw(jpeg, number) {
    const frame = ++frames;
    const bitmap = await createImageBitmap(jpeg).catch(() => null); // a damaged one is skipped; the next follows
    if (!bitmap) return;
    if (frame > drawn) {
      drawn = frame;
      if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
      if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
      canvas.getContext("2d").drawImage(bitmap, 0, 0);
      node.style.setProperty("--ratio", String(bitmap.width / bitmap.height));
      shown = number;
      canvas.hidden = false;
      wait.hidden = true;
    }
    bitmap.close();
  }

  // ---- the finger ----

  function pass(t, event) {
    const box = canvas.getBoundingClientRect();
    send({ t, u: (event.clientX - box.left) / box.width, v: (event.clientY - box.top) / box.height, at: event.timeStamp, picture: shown });
  }

  function cancel() {
    pointer = null;
    send({ t: "cancel" });
  }

  canvas.addEventListener("pointerdown", (event) => {
    if (pointer !== null || shown === null || event.button !== 0) return;
    pointer = event.pointerId;
    pass("down", event);
    event.preventDefault();
    canvas.setPointerCapture(pointer);
  });
  canvas.addEventListener("pointermove", (event) => {
    if (event.pointerId !== pointer) return;
    // Browsers give the events between two frames only on https and localhost; elsewhere there is this one.
    const all = event.getCoalescedEvents?.() ?? [];
    for (const one of all.length ? all : [event]) pass("move", one);
  });
  canvas.addEventListener("pointerup", (event) => {
    if (event.pointerId !== pointer) return;
    pass("up", event);
    pointer = null;
  });
  canvas.addEventListener("pointercancel", (event) => {
    if (event.pointerId === pointer) cancel();
  });
  // A long press on the picture would open the phone's menu and take the finger away.
  canvas.addEventListener("contextmenu", (event) => event.preventDefault());
  document.addEventListener("visibilitychange", () => {
    if (ping) heard();
    if (document.hidden && socket && state !== "connecting") cancel();
  });

  function close() {
    if (!asked) return;
    if (state !== "connecting") send({ t: "done" });
    asked = null;
    drop();
    node.hidden = true;
    closed(state);
  }

  return {
    node, close,
    open(what) {
      asked = what;
      name(what);
      node.hidden = false;
      connect();
      heading.focus();
    },
    isOpen: () => asked !== null,
  };
}
