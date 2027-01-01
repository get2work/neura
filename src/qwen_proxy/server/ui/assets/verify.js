// Standalone #verify view. The heartbeat, cooldown clock and both write buttons belong to app.js.
import { get, put } from "./api.js";
import { createCaptchaView } from "./captcha_view.js";
import { el, setText, fmtTime, toggle, verifying } from "./dom.js";
import { icon } from "./icons.js";
import { WEB_CHECK } from "./limits.js";
import { DEFAULT } from "./rotation.js";
import { outcome, runner } from "./setup_parts.js";

const VIEW = "/captcha-view";
const DOUBT = "Qwen may not accept it. Nobody has tried it with a real captcha yet.";

/** Whether the page was opened by its address on a phone, as the link of an alert does; not by a link of the dashboard or a reload. */
const byLink = () => verifying() && window.matchMedia("(pointer: coarse)").matches
  && !["reload", "back_forward"].includes(performance.getEntriesByType("navigation")[0]?.type);

export function createVerify(panel, { focusButton, recheckButton, note, refresh }) {
  const heading = el("h1");
  const detail = el("p", { class: "muted" });
  const timer = el("div", { class: "verify-retry num", role: "timer", "aria-live": "off" });
  const updated = el("span", { class: "muted num" });
  const jump = el("a", { class: "btn btn-primary", href: "https://app.jumpdesktop.com/", target: "_blank", rel: "noopener noreferrer" },
    "Open Jump Desktop", icon("external", { size: 17 }), el("span", { class: "visually-hidden", text: " (new tab)" }));
  const start = el("div", { class: "verify-start" }, jump,
    el("p", { class: "muted", text: "No phone app needed. Requires Jump Desktop Connect 7+ on your Mac." }));
  const finish = el("div");
  const feedback = el("div", { class: "verify-feedback", role: "status" });
  const refreshLabel = el("span", { text: "Refresh status" });
  const refreshButton = el("button", { class: "btn", type: "button", onclick() {
    refreshButton.disabled = true;
    setText(refreshLabel, "Refreshing…");
    refresh();
  } }, icon("refresh"), refreshLabel);
  const lastStep = el("li");
  const steps = el("ol", { class: "verify-steps" },
    el("li", {}, "Choose ", el("strong", { text: "My Computers → your Mac" }), " or use your remote desktop app."),
    el("li", {}, "In Chrome, finish verification in ", el("strong", { text: "the proxy’s Qwen tab" }), " if prompted."),
    lastStep);

  const view = createCaptchaView({ closed(state) {
    wrap.hidden = false;
    panel.removeAttribute("data-viewing");
    if (state === "solved" || state === "gone") settle();
    offer();
    (solveButton.hidden || solve.hidden ? panel : solveButton).focus();
    refresh();
  } });
  const solveButton = el("button", { class: "btn btn-primary", type: "button", text: "Solve it here", onclick: open });
  const solveNote = el("p", { class: "muted" });
  const solve = el("div", { class: "verify-here", hidden: true }, solveButton, solveNote);
  const later = el("p", { class: "muted verify-later", hidden: true });

  // At the computer itself: the switch. The card and the view are put in once they are needed.
  const box = toggle("Captchas on your phone", false, () => card.run("Saving", async () => {
    try {
      take(await put(VIEW, { on: box.checked }));
      cardSays.say(data.on ? "Switched on." : "Switched off.", "ok");
    } finally {
      drawCard();
    }
  }), { "aria-describedby": "captcha-card-why" });
  const whyText = el("span");
  const toTunnel = el("a", { class: "btn-link", href: "#settings/phone", text: "WireGuard in Settings" });
  const why = el("p", { class: "inline-note", id: "captcha-card-why" }, whyText, " ", toTunnel);
  const cardSays = outcome();
  const cardTitle = el("h2", { id: "captcha-card-title", tabindex: "-1", text: "Solve it on your phone" });
  const cardBody = el("div", { class: "setup-body" },
    el("p", { text: "See and solve Qwen's captcha from your phone over WireGuard. You solve it yourself; Neura only passes on the picture and your finger." }),
    el("p", { text: "Any device on your WireGuard network can open it while the switch is on." }), el("p", { text: DOUBT }),
    el("div", {}, el("label", { class: "check" }, box, el("span", { text: "Captchas on your phone" })), why), cardSays.node);
  const cardNode = el("section", { class: "card verify-switch", "aria-labelledby": cardTitle.id }, cardTitle, cardBody);
  const card = runner(cardBody, cardSays, cardTitle);
  const desk = el("div");

  const wrap = el("div", { class: "verify-wrap" },
    el("div", { class: "verify-brand" }, el("span", { class: "brand-mark is-small", "aria-hidden": "true" }),
      el("span", { class: "brand-name", text: "Neura" }), el("span", { class: "muted", text: "Verification" })),
    el("div", { class: "card verify-card" },
      el("div", { role: "status", "aria-atomic": "true" }, heading, detail), timer,
      solve, start, feedback, steps, finish, refreshButton, later,
      el("a", { class: "btn-link verify-alerts", href: "#settings/phone", text: "Get an alert on your phone next time" })),
    desk,
    el("div", { class: "verify-foot" },
      el("a", { href: "#status", class: "btn-link" }, icon("overview", { size: 16 }), "Dashboard"), updated));
  panel.append(wrap);

  let who = "";
  let waiting = false; // for other accounts
  let id = null; // the added account it is about
  let last = null; // what update() was given
  let data = null; // GET /captcha-view
  let absent = false; // an older server
  let reads = 0;
  let linked = byLink(); // until the first answer: then the captcha of the alert opens by itself

  // ---- the captcha on this page ----

  function take(next) {
    reads++;
    data = { ...next, accounts: next.accounts ?? [] };
    if (data.here) drawCard();
    redraw();
    const opens = linked && !data.here && offered()?.solve && location.hash.slice("#verify/".length) === (id ?? "");
    linked = false;
    if (opens) open();
  }

  async function read() {
    if (absent || card.busy()) return;
    const own = ++reads;
    try {
      const next = await get(VIEW);
      if (own !== reads) return;
      if (typeof next.on === "boolean") take(next);
      else absent = true;
    } catch (error) {
      if (own === reads && error.status === 404) absent = true;
    }
  }

  /** What there is for the account shown, or null while the server has said nothing of it. */
  function offered() {
    if (!data || panel.dataset.state === "offline") return null;
    const account = data.on ? data.accounts.find((row) => row.id === (id ?? DEFAULT)) : undefined;
    return { on: data.on, here: data.here, label: id || data.accounts.length > 1 ? account?.label : null,
      solve: Boolean(account) && account.kind !== "elsewhere", elsewhere: account?.kind === "elsewhere" };
  }

  /** The captcha is over by the status: the list from before that is not to offer it once more. */
  function settle() {
    if (data) data.accounts = [];
  }

  function open() {
    const { label } = offered();
    wrap.hidden = true;
    if (!view.node.isConnected) panel.append(view.node);
    panel.setAttribute("data-viewing", "");
    view.open({ account: id ?? DEFAULT, computer: data.computer, label });
  }

  function drawCard() {
    if (!cardNode.isConnected) desk.append(cardNode);
    box.checked = data.on;
    box.disabled = !data.can_change || (!data.wireguard && !data.on); // off is always possible
    why.hidden = data.can_change && data.wireguard;
    toTunnel.hidden = !data.can_change || data.wireguard;
    setText(whyText, !data.can_change ? "It cannot be changed here, because QWEN_PROXY_CAPTCHA_VIEW is set outside this page."
      : data.on ? "WireGuard is off, so no phone can open it now. You can switch this off, but on again only with WireGuard:"
        : "WireGuard is off, and your phone comes in over it. Set it up first:");
  }

  // ---- the page ----

  function render(state, title, text, { quiet = false } = {}) {
    panel.dataset.state = state;
    setText(heading, title);
    setText(detail, text);
    const blocked = state === "cooldown";
    if (!blocked) setText(timer, "");
    const manual = blocked || state === "waiting";
    start.hidden = steps.hidden = !manual;
    focusButton.hidden = !manual || quiet;
    feedback.hidden = !manual && !waiting;
    recheckButton.hidden = !blocked;
    refreshButton.hidden = blocked || state === "connecting";
    refreshButton.disabled = false;
    setText(refreshLabel, "Refresh status");
    setText(lastStep, blocked ? "Refresh that tab, then return here and tap Recheck proxy tab."
      : "Return here. The status refreshes automatically.");
    offer();
  }

  /** The way to solve it on this phone, before the one over Jump Desktop. */
  function offer() {
    const now = offered();
    solve.hidden = !now?.solve;
    jump.classList.toggle("btn-primary", !now?.solve);
    solveButton.classList.toggle("btn-primary", !now?.here);
    setText(solveNote, now?.here ? "Shows it on this page, as your phone would." : `You solve it yourself. ${DOUBT}`);
    setText(later, !now || now.here ? "" : !now.on ? "To solve captchas on this phone, switch on “Captchas on your phone” on Neura’s Verification page at the computer."
      : now.elsewhere ? "This captcha cannot be shown here. It has to be solved at the computer."
        : !now.solve ? "When Qwen wants a captcha, you can solve it here on this phone." : "");
    later.hidden = !later.textContent;
  }

  function connecting() {
    who = "";
    waiting = false;
    last = null;
    setText(updated, "");
    render("connecting", "Connecting…", "Checking the proxy for a verification request.");
  }

  function enter() {
    focusButton.classList.remove("btn-primary");
    start.prepend(focusButton);
    finish.append(recheckButton);
    feedback.append(note);
    connecting();
  }

  /** `label`: the account it is about, when there are several; `solved`: that one is done; `others` wait too. */
  function update(captcha, about = {}) {
    if (last?.captcha?.pending && last.about.id === about.id && !captcha?.pending) settle();
    last = { captcha, about };
    setText(updated, `Updated ${fmtTime(new Date())}`);
    draw();
    if (!view.isOpen()) read();
  }

  function draw() {
    const { captcha, about: { label = null, solved = false, others = [] } } = last;
    id = last.about.id ?? null;
    who = label ? `Account ${label}. ` : "";
    waiting = others.length > 0;
    const here = offered();
    if (captcha?.blocked) {
      render("cooldown", "Web cooldown", `${who}The proxy paused web requests. Check Chrome for a verification prompt.`);
    } else if (captcha?.pending === true) {
      render("waiting", "Waiting for you", `${who}${captcha.login ? "Qwen needs you to log in. " : ""}${here?.solve && !here.here
        ? "Qwen wants a captcha solved. Do it here, or over Jump Desktop." : "Show Chrome on your Mac, then open Jump Desktop."}`);
    } else if (here?.solve) {
      render("waiting", "Waiting for you", `${who}Chrome shows a captcha, though no request waits for it.`, { quiet: true });
    } else if (solved) {
      render("solved", "Solved", `${who}There is nothing left to do for it.`);
    } else if (captcha?.pending === false) {
      render("idle", "No verification pending", `${who}No local cooldown. ${WEB_CHECK}`);
    } else {
      render("unknown", "Status unknown", "The proxy didn’t report a verification state. Checking again in 5 seconds.");
    }
  }

  function redraw() {
    // A cooldown has its own clock, which a second drawing of the same status would set back.
    if (last && !["cooldown", "elapsed", "offline"].includes(panel.dataset.state)) draw();
    else offer();
  }

  function countdown(left) {
    if (panel.dataset.state !== "cooldown") return;
    if (left === "now") render("elapsed", "Cooldown elapsed", `${who}${WEB_CHECK}`);
    else setText(timer, left ? `Retry in ${left}` : "Retry time unknown");
  }

  function fail() {
    render("offline", "Proxy offline", "Check WireGuard and make sure Neura is running. Retrying every 5 seconds.");
  }

  function leave() {
    linked = false;
    view.close();
  }

  return { enter, connecting, update, countdown, fail, leave };
}
