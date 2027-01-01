// When a turn moves to another account, with switches and sliders on the Accounts tab: the rows of GET /settings that matter
// for it. Every change is saved by itself; a slider once, when it is let go of.

import { get, post } from "./api.js";
import { append, el, fill, setText, toggle } from "./dom.js";
import { ROTATE, ROTATE_ON, eventChoices } from "./rotation.js";

export const CODE_MODE = "QWEN_CODE_MODE";
export const CAPTCHA_WAIT = "QWEN_PROXY_ROTATE_CAPTCHA_WAIT";
const CAPTCHA = "QWEN_PROXY_ROTATE_CAPTCHA";
const RESERVE = "QWEN_CODE_RESERVE";
const COUNT_RESERVE = "QWEN_PROXY_ROTATE_RESERVE";
const ORDER = "QWEN_PROXY_ROTATE_ORDER";
const RETURN = "QWEN_PROXY_ROTATE_RETURN";
const KEY_MS = 700; // after the last arrow key: a held key is one change, not thirty

const isOn = (value) => /^(true|1|yes|on)$/i.test(String(value ?? ""));
const valueOf = (row) => row.pending ?? row.value ?? row.default ?? "";

/** A range that says its value and calls `save(value)` once: when it is let go of, or a moment after the last key. */
export function slider({ id, label, min, max, step = 1, text, save }) {
  const out = el("output", { class: "num range-value", for: id });
  const input = el("input", { type: "range", class: "range", id, min, max, step, "data-key": id });
  let saved = null;
  let moving = false;
  let keys = false;
  let timer = null;

  function show() {
    setText(out, text(input.value));
    input.setAttribute("aria-valuetext", text(input.value));
    input.style.backgroundSize = `${(100 * (input.value - min)) / (max - min)}% 4px, 100% 4px`;
  }
  function finish() {
    clearTimeout(timer);
    timer = null;
    moving = false;
    if (input.value === saved) return;
    saved = input.value;
    save(saved);
  }
  input.addEventListener("pointerdown", () => { keys = false; });
  input.addEventListener("keydown", () => { keys = true; });
  input.addEventListener("input", () => {
    moving = true;
    show();
  });
  input.addEventListener("change", () => {
    clearTimeout(timer);
    if (keys) timer = setTimeout(finish, KEY_MS);
    else finish();
  });
  input.addEventListener("blur", () => timer !== null && finish());

  return {
    input,
    node: el("div", { class: "range-field" }, el("label", { for: id, text: label }), out, input),
    /** The value the server has; one that is being chosen right now stays. */
    set(value) {
      if (moving) return;
      if (Number(value) % step) input.setAttribute("step", "1"); // set by hand between two steps
      input.value = String(value);
      saved = input.value;
      show();
    },
  };
}

/** Buttons of which one is pressed. `choices`: [value, words]. */
export function choice(label, choices, pick, key) {
  const buttons = choices.map(([value, words]) => el("button", { class: "seg-btn", type: "button", text: words, "data-key": `${key}:${value}`, onclick: () => pick(value) }));
  return {
    node: el("div", { class: "segmented node-choice", role: "group", "aria-label": label }, buttons),
    set(value, off) {
      choices.forEach(([own], index) => {
        buttons[index].setAttribute("aria-pressed", String(own === value));
        buttons[index].disabled = off;
      });
    },
  };
}

/**
 * `saved()`: after a change, to read the accounts again. `loaded()`: the values are read. `backup`: the switch for the backup model, of
 * nodes.js. They are read when the card is opened, or by `load()`.
 */
export function createSwap({ saved, loaded, backup, openSettings = null }) {
  const body = el("div", { class: "swap-body" });
  const status = el("div", { class: "inline-note", role: "status" });
  const node = el("details", { class: "card swap", hidden: true, ontoggle: () => node.open && load() },
    el("summary", { "data-key": "swap" }, el("strong", { text: "Adjust moving" }), el("span", { class: "muted", text: "Limits, captcha wait, reserve, order and backup model" })), body, status);
  let rows = new Map();
  let parts = null; // the controls, made once: a poll must not take a slider out of a hand
  let saving = 0;
  let queue = Promise.resolve();
  let reads = 0;

  const row = (key) => rows.get(key);
  const fixed = (key) => Boolean(row(key)?.locked || row(key)?.overridden);

  function save(key, value) {
    saving++;
    status.className = "inline-note";
    setText(status, "Saving");
    queue = queue.then(async () => {
      try {
        const result = await post("/settings", { key, value });
        status.className = result.applied === false ? "inline-note" : "inline-ok";
        setText(status, result.applied === false ? `Saved, but not in use yet: ${result.note ?? "it waits for a restart"}.` : "Saved.");
      } catch (error) {
        status.className = "inline-error";
        setText(status, `Not saved: ${error.message}`);
      } finally {
        saving--;
      }
      if (saving) return;
      await load();
      await saved();
    });
  }

  /** A control with what it means below it, and why it cannot be changed. */
  function part(key, control, hint, sync) {
    const why = el("p", { class: "inline-note" });
    return { key, sync() {
      sync(valueOf(row(key)), fixed(key));
      setText(why, fixed(key) ? "Set outside the dashboard, which cannot change it." : "");
    }, node: el("div", { class: "swap-part" }, control, hint && el("p", { class: "inline-note", text: hint }), why) };
  }

  function switchPart(key, label, hint) {
    const box = toggle(label, false, () => save(key, box.checked ? "true" : "false"), { "data-key": key });
    return part(key, el("label", { class: "check" }, box, el("span", { text: label })), hint, (value, off) => {
      box.checked = isOn(value);
      box.disabled = off;
    });
  }

  function build() {
    const field = el("input", { type: "hidden" });
    const events = eventChoices(field, "Limits that move a turn", () => save(ROTATE_ON, field.value), { switches: true });
    const captcha = choice("At a captcha", [["never", "Wait for you"], ["wait", "Wait, then move"], ["now", "Move at once"]], (value) => save(CAPTCHA, value), CAPTCHA);
    const order = choice("Order of the accounts", [["list", "Your order"], ["least_used", "Least used first"]], (value) => save(ORDER, value), ORDER);
    const range = (key, min, max, step) => ({ min: row(key).min ?? min, max: row(key).max ?? max, step: row(key).step ?? step });
    const wait = row(CAPTCHA_WAIT) && slider({ id: CAPTCHA_WAIT, label: "Wait at a captcha before moving", ...range(CAPTCHA_WAIT, 30, 180, 10),
      text: (value) => `${value} seconds`, save: (value) => save(CAPTCHA_WAIT, value) });
    const reserve = row(RESERVE) && slider({ id: RESERVE, label: "Weekly Qwen Code reserve", ...range(RESERVE, 0, 100, 1),
      text: (value) => `Keep ${value}%`, save: (value) => save(RESERVE, value) });
    const made = [
      ["Limits", part(ROTATE_ON, events.node, null, (value, off) => {
        field.value = String(value);
        field.disabled = off;
        events.sync();
      }), switchPart(COUNT_RESERVE, "Qwen Code reserve", "The next account's allowance is used before anyone's reserve.")],
      ["Captchas", part(CAPTCHA, captcha.node, "The captcha stays open for the person at that computer either way.", captcha.set),
        wait && part(CAPTCHA_WAIT, wait.node, "Only used with “Wait, then move”. A turn that no other account can take still waits 3 minutes.", (value, off) => {
          wait.set(value);
          wait.input.disabled = off || valueOf(row(CAPTCHA) ?? {}) !== "wait";
        })],
      ["Reserve", reserve && part(RESERVE, reserve.node, "Qwen reports how much of the weekly Agent limit is left. At or below this part, automatic turns go elsewhere. A code/ model still uses it.", (value, off) => {
        reserve.set(value);
        reserve.input.disabled = off;
      })],
      ["Order", part(ORDER, order.node, "Your order is the one in the lists below.", order.set),
        switchPart(RETURN, "Go back to the first account once it works again", "With your next message. Its whole history is then sent again.")],
    ];
    parts = made.flatMap(([, ...own]) => own).filter((item) => item && row(item.key));
    const sections = new Map(made.map(([title, ...own]) => {
      const there = own.filter((item) => parts.includes(item));
      return [title, there.length > 0 && el("section", { "aria-label": title }, el("h4", { class: "subhead", text: title }), there.map((item) => item.node))];
    }));
    const column = (...titles) => el("div", { class: "swap-column" }, titles.map((title) => sections.get(title)));
    fill(body, column("Limits", "Reserve"), append(column("Captchas", "Order"), [backup]), el("p", { class: "inline-note swap-wide" }, "There is no slider for the chat limit: Qwen does not report chat use, Neura only has an estimate. ",
      openSettings && el("button", { class: "btn-link", type: "button", text: "All settings for this", onclick: () => openSettings(ROTATE) })));
  }

  async function load() {
    const read = ++reads;
    let data;
    try {
      data = await get("/settings");
    } catch (error) {
      if (!parts) fill(body, el("p", { class: "inline-error", role: "alert", text: `Could not read the settings: ${error.message}. Close this and open it again.` }));
      return;
    }
    if (read !== reads || saving) return;
    rows = new Map((Array.isArray(data.groups) ? data.groups : []).flatMap((group) => group.settings ?? []).map((setting) => [setting.key, setting]));
    if (!rows.has(ROTATE_ON)) {
      fill(body, el("p", { class: "inline-note", text: "This version of Neura has no settings for it." }));
      parts = null;
      return;
    }
    if (!parts) build();
    for (const item of parts) if (rows.has(item.key)) item.sync();
    loaded();
  }

  return {
    node, load,
    /** The value of a setting as last read, or null. */
    value: (key) => (rows.has(key) ? String(valueOf(row(key))) : null),
  };
}
