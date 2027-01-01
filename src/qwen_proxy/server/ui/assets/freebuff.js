// Providers tab: the Freebuff card. Neura asks it through its own Chat page in a separate Chrome, where the person signs in himself.
// An older server has no /freebuff route: no card.

import { get, post, put } from "./api.js";
import { el, fill, setText, setBadge, toggle, poller, copyButton, fmtInt, fmtTime, none, plural } from "./dom.js";
import { openDialog, field } from "./dialog.js";
import { clockText } from "./limits.js";
import { BAD_NAME } from "./projects.js";
import { button, copyLine, outcome, runner } from "./setup_parts.js";

const PATH = "/freebuff";
const MODEL = "freebuff/chat";
const POLL_MS = 60_000;
const SOON_MS = 2000;
const SIGN_IN_MS = 10 * 60_000; // after Open window the card follows the sign-in for so long
const OPEN_TIMEOUT = 120_000; // Chrome may have to start first, and the page is read before the answer

// [badge, its kind, the sentence]; `until` is a time as text, or "" when Freebuff shows none; `message` is the server's, used where
// it says more than the card.
const STATES = {
  __proto__: null,
  closed: ["Window closed", "warn", () => "The Freebuff window is closed."],
  starting: ["Starting", "accent", (until, message) => message || "The Freebuff window is opening."],
  ready: ["Ready", "ok", () => "Freebuff is ready for requests."],
  signed_out: ["Signed out", "warn", () => "Nobody is signed in to Freebuff."],
  busy: ["Busy", "accent", (until, message) => message || "Freebuff is answering a request."],
  queued: ["In their queue", "warn", (until) => `Freebuff makes requests wait in its own queue${until ? ` until ${until}` : ""}.`],
  limit: ["Limit reached", "warn", (until) => (until ? `The limit of this Freebuff account is reached until ${until}.`
    : "The limit of this Freebuff account is reached, and Freebuff shows no time for its end.")],
  verification: ["Needs you", "warn", () => "Freebuff asks for a verification, which you have to do yourself in its window."],
  banned: ["Restricted", "bad", (until, message) => message || "Freebuff has restricted this account, so Neura sends it nothing."],
  unknown: ["Unknown", "warn", (until, message) => message || "Neura does not recognise what the Freebuff window shows, so it sends nothing."],
};
const NEEDS_WINDOW = ["closed", "signed_out", "verification", "unknown"];
const NO_PAGE = ["closed", "starting", "signed_out"]; // no connected services to read there yet

const WARNINGS = [
  "Freebuff may use what is sent there for ads and for training.",
  "Use one account only.",
  "Freebuff may still restrict an account that a program drives, so ask them first.",
  "Services connected there (Gmail, Slack, Notion, Custom MCP) can act when a request reaches them.",
];

const paragraph = (text, className = "panel-sub") => el("p", { class: className, text });

export function createFreebuff() {
  let view = null;
  let absent = false;
  let reads = 0;
  let opened = -Infinity;
  let drawnOn = null;
  let drawnProjects = "";

  const title = el("h3", { id: "freebuff-title", tabindex: "-1", text: "Freebuff" });
  const badge = el("span", { class: "badge" });
  const stale = el("span", { class: "inline-error" });
  const says = outcome();

  // ---- the switch ----

  const box = toggle("Use Freebuff", false, () => work.run("Saving", async () => {
    try {
      take(await put(PATH, { on: box.checked }));
      says.say(view.on ? "Switched on." : "Switched off.", "ok");
    } finally {
      draw();
    }
  }), { id: "freebuff-on", "aria-describedby": "freebuff-hint freebuff-locked" });
  const locked = el("p", { class: "inline-note", id: "freebuff-locked" });
  const aboutTitle = el("summary");
  const about = el("details", { class: "fold" }, aboutTitle, el("ul", { class: "dialog-list" }, WARNINGS.map((text) => el("li", { text }))));

  // ---- the window ----

  const sentence = el("p", { role: "status" });
  const openButton = button("Open window", () => work.run("Opening the window", async () => {
    opened = Date.now();
    take(await post(`${PATH}/open`, {}, { timeout: OPEN_TIMEOUT }));
    polling.now();
  }));
  const signIn = el("span", { text: "Sign in to Freebuff in that window." });
  const askedText = el("p");
  const confirmButton = button("", confirm);
  const asked = el("div", { class: "callout", role: "group", "aria-label": "Services connected in Freebuff" }, askedText, confirmButton);
  const kv = el("dl", { class: "kv" });
  const live = el("div", { class: "freebuff-part" }, sentence, el("div", { class: "toolbar" }, openButton, signIn), asked, kv);

  // ---- how to use it, projects ----

  const list = el("ul", { class: "freebuff-projects" });
  const addButton = button("Add project", () => openProject(), "btn btn-small");
  const use = el("section", { class: "freebuff-part", "aria-labelledby": "freebuff-use" },
    el("h4", { id: "freebuff-use", text: "How to use it" }),
    paragraph("Programs reach it through Neura like any other model, with this model name:"),
    copyLine(MODEL, "the model name"),
    el("p", { class: "panel-sub" }, "For a project, add its name: ", el("code", { class: "mono", text: `${MODEL}@project` }),
      ". Only requests that name Freebuff go there; it is never a backup for Qwen. Neura sends one at a time, and a few more can wait."));
  const routing = el("p", { class: "panel-sub", hidden: true });
  const projects = el("section", { class: "freebuff-part", "aria-labelledby": "freebuff-projects" },
    el("div", { class: "toolbar" }, el("h4", { id: "freebuff-projects", text: "Projects" }), el("span", { class: "spacer" }), addButton),
    paragraph("Neura sends a project's instructions at the start of each new chat, because Freebuff has no field for them. Add files in Freebuff's own window."),
    routing, list);

  const parts = el("div", { class: "freebuff-parts" },
    el("div", { class: "freebuff-part" },
      el("div", { class: "route-switch" }, box, el("div", {}, el("label", { for: box.id, text: "Use Freebuff" }),
        el("p", { class: "setting-hint", id: "freebuff-hint", text: "Programs can then ask Freebuff through Neura. Neura types each request into Freebuff's own Chat page in a separate Chrome window, where you sign in yourself." }), locked)),
      about, live),
    el("div", { class: "freebuff-part" }, use, projects));
  const node = el("section", { class: "card provider-card freebuff-card", id: "provider-freebuff", "aria-labelledby": title.id, hidden: true },
    el("div", { class: "toolbar" }, title, badge, stale), says.node, parts);
  const work = runner(parts, says, title);

  // ---- drawing ----

  function draw() {
    const { on, here, state } = view;
    const [label, kind, text] = STATES[state] ?? STATES.unknown;
    const until = Number.isFinite(view.until) ? clockText(view.until * 1000) : "";
    setBadge(badge, on ? label : "Off", on ? kind : "outline");
    box.checked = on;
    box.disabled = !here || !view.can_change;
    setText(locked, !here ? "Only at the computer that Neura runs on can you switch this, open the window or confirm services."
      : view.can_change ? "" : "It cannot be changed here, because QWEN_PROXY_FREEBUFF is set outside this page.");
    if (on !== drawnOn) {
      drawnOn = on;
      about.open = !on;
      setText(aboutTitle, on ? "What to know about Freebuff" : "Before you switch it on");
    }
    live.hidden = !on;
    setText(sentence, text(until, view.message));
    openButton.disabled = !here;
    openButton.classList.toggle("btn-primary", NEEDS_WINDOW.includes(state));
    signIn.hidden = state !== "signed_out";
    drawServices();
    fill(kv, [
      ["Last model", view.model ?? none("none yet")],
      ["Waiting", view.waiting ? plural(view.waiting, "request") : none("no requests")],
      ["Connected services", view.connected?.length ? `${view.connected.join(", ")}${view.confirmed ? " (confirmed)" : ""}`
        : none(view.connected ? "none" : view.confirmed ? "cannot be read (confirmed)" : "not read")],
      view.last_error ? ["Last error", `${fmtTime(view.last_error.at)}: ${view.last_error.message}`] : null,
    ].filter(Boolean).map(([name, value]) => [el("dt", { text: name }), el("dd", {}, value)]));
    drawProjects();
  }

  function drawServices() {
    const { connected, confirmed, here, state } = view;
    asked.hidden = confirmed || (connected ? !connected.length : NO_PAGE.includes(state));
    // null is also a list that nobody has read yet: it is read after a sign-in, by Open window and before a request with tools.
    setText(askedText, connected
      ? `Connected in Freebuff: ${connected.join(", ")}. A request can make Freebuff act in them, so Neura refuses requests with tools until you confirm this list. It asks again when the list changes.`
      : "Neura does not know which services are connected in Freebuff. Open window makes it look again. A request can make Freebuff act in them, so while Neura cannot read the list, "
        + "it refuses requests with tools unless you confirm that this is all right. It asks again once it finds a connected service.");
    setText(confirmButton, connected ? "Confirm this list" : "Confirm without a list");
    confirmButton.disabled = !here;
  }

  const changeButton = (name) => [...list.querySelectorAll("button")].find((node) => node.dataset.project === name);

  /** Built anew only when something changed, so a poll does not take the focus. */
  function drawProjects() {
    const key = JSON.stringify(view.projects);
    if (key === drawnProjects) return;
    drawnProjects = key;
    const held = list.contains(document.activeElement) ? document.activeElement.dataset.project : null;
    fill(list, view.projects.length ? view.projects.map((project) => el("li", {},
      el("div", { class: "toolbar" }, el("strong", { text: project.name }),
        Number.isInteger(project.files) ? el("span", { class: "muted small", text: plural(project.files, "file") }) : null, el("span", { class: "spacer" }),
        el("button", { class: "btn btn-small", type: "button", text: "Change", "aria-label": `Change the instructions of ${project.name}`, "aria-haspopup": "dialog",
          "data-project": project.name, onclick: () => openProject(project) })),
      el("p", { class: `freebuff-instructions${project.instructions ? "" : " muted"}`, text: project.instructions || "No instructions" }),
      el("div", { class: "freebuff-id" }, el("code", { class: "mono", text: `${MODEL}@${project.name}` }), copyButton(`${MODEL}@${project.name}`, `Copy the model name of ${project.name}`))))
      : el("li", { class: "muted", text: "No projects yet. Add one to give it instructions." }));
    if (held) (changeButton(held) ?? addButton).focus({ preventScroll: true });
  }

  // ---- reading and changing ----

  function gone() {
    absent = true;
    node.hidden = true;
    polling.stop();
  }

  function take(next) {
    reads++;
    if (typeof next.on !== "boolean") return gone();
    view = { ...next, projects: next.projects ?? [] };
    setText(stale, "");
    node.hidden = false;
    draw();
  }

  async function load() {
    if (work.busy()) return;
    const own = ++reads;
    try {
      const next = await get(PATH);
      if (own !== reads) return;
      if (view && (next.on !== view.on || next.confirmed !== view.confirmed)) says.say(""); // what it said no longer holds
      take(next);
    } catch (error) {
      if (own !== reads) return;
      if (error.status === 404) gone();
      else if (view) setText(stale, `Not updated: ${error.message}`);
    }
  }

  /** Whether a model id may name a project: a setting for Qwen's projects too, with its switch on the Projects tab. */
  async function readRouting() {
    const on = await get("/projects").then((found) => found.header, () => null);
    routing.hidden = on === true;
    fill(routing, "A model name with a project ", on === false ? "is refused until you switch on" : "works only with", " “By model id” on the ",
      el("a", { class: "btn-link", href: "#projects", text: "Projects tab" }), ", which counts for Qwen too.");
  }

  const soon = () => view && (view.state === "starting" || (view.on && view.state !== "ready" && Date.now() - opened < SIGN_IN_MS));
  const polling = poller(load, () => (soon() ? SOON_MS : POLL_MS));

  function confirm() {
    return work.run("Confirming", async () => {
      try {
        take(await post(`${PATH}/confirm`, { connected: view.connected }));
        if (view.confirmed) says.say("Confirmed. Requests with tools go to Freebuff now.", "ok");
      } catch (error) {
        if (error.status !== 409) throw error;
        take(await get(PATH));
        says.say("The list has changed, so nothing was confirmed. Look at it again.", "error");
      }
    });
  }

  function openProject(project = null) {
    openDialog(project ? `Instructions of ${project.name}` : "Add a Freebuff project", (dlg) => {
      const name = el("input", { class: "input", autocomplete: "off", spellcheck: "false", value: project?.name ?? "" });
      const text = el("textarea", { class: "textarea freebuff-text", rows: "8", value: project?.instructions ?? "" });
      const fName = field("Name", name, "Exactly as the project is called in Freebuff.");
      const fText = field("Instructions", text, `Sent at the start of each new chat of this project.${project ? " Leave it empty to remove them." : ""}`);
      const cancel = button("Cancel", () => dlg.close());
      const save = button(project ? "Save" : "Add project", submit, "btn btn-primary");

      async function submit() {
        const called = project?.name ?? name.value.trim();
        const instructions = text.value.trim();
        fName.set("");
        fText.set("");
        if (!called) return fName.set("A name is needed.");
        if (!project && (called.length > 150 || BAD_NAME.test(called))) return fName.set("At most 150 characters, without = ; , @ / \\ ? # % or two dots in a row.");
        if (!project && view.projects.some((other) => other.name === called)) return fName.set("This project is in the list already. Use Change there.");
        if (!project && !instructions) return fText.set("Enter the instructions.");
        save.disabled = cancel.disabled = true;
        dlg.setBusy(true);
        try {
          const next = await put(`${PATH}/project`, { name: called, instructions });
          dlg.setBusy(false);
          dlg.close();
          take(next);
          says.say(instructions ? `Saved. New chats of ${called} start with these instructions.` : `Removed the instructions of ${called}.`, "ok");
          (changeButton(called) ?? addButton).focus({ preventScroll: true });
        } catch (error) {
          const wrong = error.fields ?? {};
          if (wrong.name && !project) fName.set(wrong.name);
          else fText.set(wrong.instructions ?? wrong.name ?? error.message);
          save.disabled = cancel.disabled = false;
          dlg.setBusy(false);
        }
      }
      return { body: [project ? null : fName.node, fText.node], actions: [cancel, save], focus: project ? text : name };
    });
  }

  return {
    node,
    show() {
      if (absent) return;
      if (polling.active) polling.now();
      else polling.start();
      readRouting();
    },
    hide: () => polling.stop(),
  };
}
