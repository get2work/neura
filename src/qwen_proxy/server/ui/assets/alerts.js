// Phone alerts on the Settings tab: make a topic, subscribe the phone, send a test, choose where a tap leads. The topic is a
// secret: it comes only when asked for, is kept in this module's memory alone, and is forgotten when the tab is left.

import { get, post } from "./api.js";
import { el, fill, setBadge, setText } from "./dom.js";
import { ask, postAsking } from "./asking.js";
import { button, choiceList, copyLine, outcome, outside, runner } from "./setup_parts.js";

const TARGET = "QWEN_PROXY_NTFY_TARGET";
const DEVICE = "QWEN_PROXY_NTFY_DEVICE";
const SHARE = "QWEN_PROXY_SHARE_VERIFICATION";
const PUBLIC = "https://ntfy.sh";

function device() {
  const agent = globalThis.navigator?.userAgent ?? "";
  return /Android/i.test(agent) ? "android" : /iPhone|iPad/i.test(agent) ? "iphone" : null;
}

/** The ways to subscribe, the one for the phone in his hand first. */
function ways({ server, web, app }) {
  const own = device();
  const typed = `Tap + and enter the topic${server === PUBLIC ? "" : ` and, as its server, ${server}`}.`;
  const list = [
    ["android", "Android", own === "android" && String(app).startsWith("ntfy://")
      ? ["Install the ntfy app from Google Play, then ", el("a", { class: "btn btn-small", href: app, text: "Subscribe in the ntfy app" })]
      : [`Install the ntfy app from Google Play. ${typed} Or open this page on that phone: there it has a button that does it.`]],
    ["iphone", "iPhone", [`Install the ntfy app from the App Store. ${typed} Open this page on the phone to copy it from here.`]],
    ["web", "Without an app", ["Open ", String(web).startsWith("https://") ? outside(web, "the topic's web page") : "the topic's web page",
      " on the device and allow notifications. On an iPhone open it in Safari, choose Share, then Add to Home Screen, and allow them from that icon."]],
  ];
  return el("dl", { class: "setup-ways" }, list.sort((a, b) => (b[0] === own) - (a[0] === own)).map(([, name, text]) => el("div", {}, el("dt", { text: name }), el("dd", {}, text))));
}

/** `changed()`: the rows below have to be read again. `goTo(name)`: shows another card. */
export function createAlerts({ changed, goTo }) {
  let data = null;
  let reads = 0;
  let absent = false;
  let tunnel;
  let requests = 0;
  let target = null; // the choice being saved
  let draft = null;
  let labelled = false; // a label is set, if only to nothing: then alerts do not use the computer's own name

  const state = el("span", { class: "badge" });
  const says = el("span", { tabindex: "-1" });
  const told = outcome();
  const turnOn = button("Turn on alerts", () => makeTopic(), "btn btn-primary");
  const offNote = el("p", { class: "setup-note", text: "This makes a secret topic on ntfy.sh, a free service that passes alerts on to your phone. An alert says that you are needed and can link to this page. Nothing from your chats is in it." });
  const show = button("Subscribe a phone", () => subscribe());
  const test = button("Send a test alert", () => sendTest());
  const renew = button("New topic", () => makeTopic());
  const off = button("Turn off", () => turnOff());
  const actions = el("div", { class: "setup-actions" }, turnOn, show, test, renew, off);
  const steps = el("section", { class: "setup-steps", "aria-label": "Subscribe a phone", hidden: true });
  const targets = choiceList("alert-target", "Where a tap on the alert leads", pick);
  const toTunnel = button("Go to WireGuard", () => goTo("WireGuard"), "btn-link");

  const labelResult = outcome();
  labelResult.node.id = "alert-device-result";
  const shareResult = outcome();
  const label = el("input", { id: "alert-device", class: "input", type: "text", placeholder: "No name", autocomplete: "off", spellcheck: "false",
    "aria-describedby": "alert-device-hint alert-device-result", oninput() {
      draft = label.value === data.device ? null : label.value;
      saveLabel.disabled = draft === null;
      label.removeAttribute("aria-invalid");
      labelResult.say("");
    } });
  const saveLabel = el("button", { class: "btn", type: "submit", text: "Save label" });
  const ownName = button("Use this computer’s name", () => saveOption(DEVICE, null));
  const labelForm = el("form", { class: "field", hidden: true, onsubmit: submitLabel },
    el("label", { for: label.id, text: "Device label" }), el("div", { class: "setting-row" }, label, saveLabel, ownName),
    el("p", { class: "inline-note", id: "alert-device-hint", text: "The ntfy server and all subscribers see this label in alert titles and texts. It is this computer’s own name until you change it. Use a nonpersonal name, or clear it to send none." }), labelResult.node);
  const share = el("input", { id: "alert-share", type: "checkbox", role: "switch", class: "switch", autocomplete: "off",
    "aria-describedby": "alert-share-hint", onchange: () => saveOption(SHARE, String(share.checked)) });
  const shareLine = el("div", { class: "field", hidden: true }, el("label", { class: "check", for: share.id }, share, "Share Qwen verification status"),
    el("p", { class: "inline-note", id: "alert-share-hint", text: "Tell all paired hubs if Qwen needs you to solve a captcha here, even with phone alerts off. They get a yes or no, not account names or session access." }), shareResult.node);
  const elsewhere = el("p", { class: "setup-note" });
  const options = el("div", { class: "setup-form", hidden: true }, labelForm, shareLine, elsewhere);
  const body = el("div", { class: "setup-body" }, el("p", { class: "setup-state" }, state, says), offNote, actions, told.node, steps, targets.node, toTunnel, options);
  const node = el("div", { class: "setup", hidden: true }, body);
  const { run, busy } = runner(body, told, says);

  function draw() {
    const known = data.server !== null; // the visitor is trusted, even if the setting itself is out of reach
    setBadge(state, data.on ? "On" : "Off", data.on ? "ok" : "outline");
    setText(says, [data.on && known ? `Alerts go through ${data.server}.` : null, data.message].filter(Boolean).join(" ") || "No alerts go to your phone.");
    turnOn.hidden = offNote.hidden = data.on || !data.changeable;
    if (!data.on || !known) forget();
    show.hidden = test.hidden = !data.on || !known || !steps.hidden; // the steps have their own
    renew.hidden = off.hidden = !data.on || !data.changeable;
    actions.hidden = actions.children.length > 0 && [...actions.children].every((child) => child.hidden);
    targets.node.hidden = !data.on || !known;
    const choices = data.targets ?? [];
    targets.show(choices.map(({ value, label, needs, note }) => ({ value, label, hints: [needs], missing: note })), target ?? data.target);
    toTunnel.hidden = targets.node.hidden || !choices.some((choice) => choice.value === "verify" && choice.value === data.target && !choice.ready);
    drawOptions();
  }

  function take(fresh) {
    reads++;
    if (fresh.device !== data?.device && (draft === null || typeof fresh.device !== "string")) {
      labelResult.say("");
      label.removeAttribute("aria-invalid");
    }
    if (fresh.share_verification !== data?.share_verification) shareResult.say("");
    data = fresh;
    node.hidden = false;
    draw();
  }

  /** `settings`: the rows of GET /settings by key, when they were just read. */
  async function load(settings) {
    if (settings) labelled = (settings.get(DEVICE)?.source ?? "default") !== "default";
    if (absent || busy()) return;
    const own = ++reads;
    try {
      const fresh = await get("/alerts");
      if (own === reads) take(fresh);
    } catch (error) {
      if (own !== reads) return;
      absent = error.status === 404; // an older server
      if (absent) node.hidden = true;
      else if (!data) {
        node.hidden = false;
        actions.hidden = offNote.hidden = targets.node.hidden = toTunnel.hidden = true;
        setText(says, `Could not read the phone alerts: ${error.message}`);
      }
    }
  }

  // ---- the topic ----

  function forget() {
    requests++;
    steps.hidden = true;
    fill(steps);
    if (data?.on && data.server) show.hidden = test.hidden = actions.hidden = false;
  }

  function showTopic(topic) {
    const title = el("h4", { tabindex: "-1", text: "Subscribe a phone" });
    const answer = outcome();
    const again = button("Send a test alert", () => sendTest(answer), "btn btn-primary");
    steps.hidden = false;
    fill(steps, title,
      el("p", {}, el("strong", { text: "1. Give the phone this topic." }), " Anybody who knows it can read your alerts and send you some, so show it to nobody."),
      copyLine(topic.topic, "the topic"), ways(topic),
      el("p", {}, el("strong", { text: "2. Allow notifications" }), " when the phone asks."),
      el("p", {}, el("strong", { text: "3. Try it." })),
      el("div", { class: "setup-actions" }, again, button("Hide the topic", () => {
        forget();
        draw();
        show.focus();
      })), answer.node);
    draw();
    return title;
  }

  const makeTopic = () => run("Making a topic", async () => {
    const request = ++requests;
    const answer = await postAsking("/alerts/topic", {}, { title: "Make a new topic?", yes: "Make a new topic" });
    if (!answer) return null;
    const { subscribe: topic, ...rest } = answer;
    take(rest);
    changed();
    return topic && request === requests ? showTopic(topic) : null;
  });

  const subscribe = () => run("Reading the topic", async () => {
    const request = ++requests;
    const topic = await post("/alerts/subscribe");
    return request === requests ? showTopic(topic) : null;
  });

  const sendTest = (where = told) => run("", async () => {
    where.say("Sending");
    try {
      const { ok, message } = await post("/alerts/test");
      where.say(message, ok ? "ok" : "error");
    } catch (error) {
      where.say(error.message, "error");
    }
  });

  const turnOff = () => run("", async () => {
    const text = "The topic is forgotten: for alerts later on, every phone has to subscribe to a new one."
      + (data.share_verification ? " Verification sharing stays on." : "");
    if (!await ask("Turn off phone alerts?", text, "Turn off")) return null;
    take(await post("/alerts/off"));
    changed();
    return turnOn;
  });

  // ---- host settings, independent of the ntfy topic ----

  function drawOptions() {
    // An older server omits these fields. An untrusted visitor gets null, even with alerts on.
    labelForm.hidden = typeof data.device !== "string";
    shareLine.hidden = typeof data.share_verification !== "boolean";
    options.hidden = labelForm.hidden && shareLine.hidden;
    if (labelForm.hidden || draft === data.device) draft = null;
    const value = labelForm.hidden ? "" : draft ?? data.device;
    if (label.value !== value) label.value = value;
    const overrides = data.overridden ?? {};
    label.disabled = labelForm.hidden || Boolean(overrides.device);
    saveLabel.disabled = label.disabled || draft === null;
    ownName.hidden = label.disabled || !labelled;
    share.checked = !shareLine.hidden && data.share_verification;
    share.disabled = shareLine.hidden || Boolean(overrides.share_verification);
    setText(elsewhere, [!labelForm.hidden && overrides.device && `Device label is set ${overrides.device}.`,
      !shareLine.hidden && overrides.share_verification && `Verification sharing is set ${overrides.share_verification}.`].filter(Boolean).join(" "));
  }

  function submitLabel(event) {
    event.preventDefault();
    if (saveLabel.disabled) return;
    if (label.value && (!/^[a-zA-Z0-9 ._-]{1,32}$/.test(label.value) || !label.value.trim())) {
      label.setAttribute("aria-invalid", "true");
      labelResult.say("Use 1 to 32 letters (A-Z, a-z), digits, spaces, hyphens, dots or underscores, or clear the label.", "error");
      label.focus();
      return;
    }
    saveOption(DEVICE, label.value);
  }

  function saveOption(key, value) {
    const naming = key === DEVICE;
    const input = naming ? label : share;
    if (input.disabled) return;
    const result = naming ? labelResult : shareResult;
    return run("", async () => {
      reads++;
      result.say("Saving");
      try {
        const title = naming ? "Change the device label?" : "Change verification sharing?";
        const answer = await postAsking("/settings", { key, value }, { title });
        if (!answer) result.say("Not changed.");
        else if (!answer.ok) result.say(`Not saved: ${answer.message ?? "No confirmation from Neura."}`, "error");
        else {
          if (answer.applied === false || answer.restart) {
            const note = answer.note ?? (answer.restart ? "restart required." : "another source of this setting wins.");
            result.say(`Saved, but not in use: ${note}`);
          } else if (naming && value === null) {
            labelled = false;
            draft = null;
            label.removeAttribute("aria-invalid");
            const fresh = await get("/alerts").catch(() => null); // only the server knows that name
            if (fresh) take(fresh);
            result.say("Alerts use this computer’s own name again.", "ok");
          } else if (naming) {
            labelled = true;
            data.device = value;
            if (label.value === data.device) result.say(value ? "Device label saved." : "Device label cleared.", "ok");
          } else {
            data.share_verification = value === "true";
            result.say(`Verification sharing is ${data.share_verification ? "on" : "off"}.`, "ok");
          }
          changed();
        }
      } catch (error) {
        if (error.network) {
          result.say(`Could not confirm the change: ${error.message}`, "error");
          changed();
        } else result.say(`Not saved: ${error.fields?.value ?? error.message}`, "error");
      }
      drawOptions();
      return input;
    });
  }

  // ---- where a tap leads ----

  /** Arrow keys can change the choice faster than a save finishes. Save the last choice last. */
  async function pick(value) {
    const saving = target !== null;
    target = value;
    if (saving) return;
    told.say("Saving");
    try {
      let sent;
      let answer;
      do {
        sent = target;
        answer = await postAsking("/settings", { key: TARGET, value: sent }, { title: "Change where a tap leads?" });
      } while (answer && target !== sent);
      told.say(!answer ? "" : answer.applied === false ? `Saved, but not in use: ${answer.note ?? "another source of this setting wins"}.` : "Saved. The next alert has it.", answer?.applied === false ? "note" : "ok");
    } catch (error) {
      told.say(`Not saved: ${error.message}`, "error");
    }
    target = null;
    await load();
    draw();
    changed();
  }

  return {
    node, load, forget,
    /** Whether the link of an alert works hangs on the tunnel. */
    learn(status) {
      const now = status.server?.wireguard?.state ?? null;
      if (data && tunnel !== undefined && tunnel !== now) load();
      tunnel = now;
    },
    /** Not when he only went to the ntfy app for a moment. */
    hide() {
      if (!document.hidden) forget();
    },
    unsaved: () => draft === null ? [] : ["Device label"],
  };
}
