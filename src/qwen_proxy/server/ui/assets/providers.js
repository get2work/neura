// Providers tab: cached Qwen status, the extra limit on simultaneous requests, and the Freebuff card.
import { get, post } from "./api.js";
import { el, fill, setText, setBadge, stateBox, fmtDuration, fmtTime, fmtInt } from "./dom.js";
import { field } from "./dialog.js";
import { createFreebuff } from "./freebuff.js";
import { throughput, usageKind } from "./provider_data.js";

const AUTH = { __proto__: null, ready: "Signed in", signed_out: "Signed out" };
const link = (tab, text) => el("a", { class: "btn-link", href: `#${tab}`, text });

function facts(list, entries) {
  fill(list, entries.map(([label, value]) => [el("dt", { text: label }), el("dd", {}, value || "Unavailable")]));
}

export function createProviders(panel, { usage, showModels }) {
  let saved = null;
  let busy = false;
  let writing = false;
  let unconfirmed = false;
  const state = stateBox();
  const updated = el("span", { class: "muted small" });
  const refresh = el("button", { id: "providers-refresh", type: "button", class: "btn", text: "Refresh status", onclick: show });
  const auth = el("span");
  const message = el("p", { class: "panel-sub" });
  const status = el("dl", { class: "kv" });
  const errors = el("ul", { class: "dialog-list small" });
  const performance = el("dl", { class: "kv" });
  const input = el("input", { class: "input num", id: "qwen-concurrency", type: "number", step: "1", min: 0, max: 64, oninput: sync });
  const limit = field("Qwen concurrency", input, "Maximum simultaneous requests, from 0 to 64. Set 0 for no extra cap.");
  const save = el("button", { type: "button", class: "btn btn-primary", id: "providers-save", text: "Save changes", onclick: () => load(true) });
  const undo = el("button", { type: "button", class: "btn", text: "Discard changes", onclick() {
    input.value = String(saved);
    sync();
  } });
  const changes = el("span", { class: "inline-note", role: "status" });
  const content = el("div", { class: "provider-cards", hidden: true },
    el("section", { class: "card provider-card", id: "provider-qwen", "aria-label": "Qwen" },
      el("div", { class: "toolbar" }, el("h3", { text: "Qwen" }), auth),
      message, status,
      el("div", { class: "toolbar" }, link("accounts", "Qwen accounts"),
        el("button", { type: "button", class: "btn-link", text: "Usage and limits", onclick: () => usage.open() })),
      limit.node, el("div", { class: "toolbar" }, save, undo, changes)),
    el("section", { class: "card provider-card" },
      el("h3", { text: "Recent Qwen requests" }), performance,
      el("p", { class: "panel-sub", text: "Times include failures. Speed is output tokens divided by total time on the last successful chat in Requests." }),
      errors, el("div", { class: "toolbar" }, link("requests", "Requests"), link("logs", "Logs"))));
  const freebuff = createFreebuff();
  panel.append(el("div", { class: "panel-head" }, el("h2", { text: "Providers" }), link("local", "Local models"), el("span", { class: "spacer" }), updated, refresh), state.node, content, freebuff.node);

  function update(row, requests) {
    const { usage, concurrency, capabilities, timing } = row;
    const kind = usageKind(usage);
    const badge = AUTH[row.auth] ?? "Login unknown";
    setBadge(auth, badge, row.auth === "ready" ? "ok" : "warn");
    setText(message, row.message || "");
    message.hidden = !row.message || row.message === `${badge}.`;
    facts(status, [
      ["Plan", row.plan],
      ["Last usage", kind !== "unavailable" && Number.isFinite(usage.tokens) ? `${fmtInt(usage.tokens)} tokens (${kind})` : null],
      ["In progress", concurrency ? `${fmtInt(concurrency.active)} / ${concurrency.limit === 0 ? "no extra cap" : fmtInt(concurrency.limit)}` : null],
      ["Capabilities", capabilities?.map((item) => item.replaceAll("_", " ")).join(", ")],
      ["Models", row.models?.length ? el("button", { class: "btn-link", type: "button", text: "View Qwen models", onclick: showModels }) : "None reported"],
    ]);
    const last = requests?.find((req) => (req.provider === "qwen" || req.backend === "web" || req.backend === "code")
      && req.endpoint === "/v1/chat/completions" && req.status >= 200 && req.status < 300 && !req.error && !req.error_status);
    facts(performance, [
      ["Requests", fmtInt(timing?.requests)], ["Failed", fmtInt(timing?.failed)],
      ["Average", fmtDuration(timing?.avg_ms)], ["Last", fmtDuration(timing?.last_ms)],
      ["Output speed", last && throughput(last)],
    ]);
    fill(errors, (row.errors ?? []).slice(0, 3).map((error) => el("li", { class: "inline-error", text: `Recent error at ${fmtTime(error.at)} · ${error.status} ${error.code}` })));
    errors.hidden = !errors.childElementCount;
  }

  const changed = () => saved !== null && input.value !== String(saved);
  function sync() {
    const dirty = changed();
    const valid = /^\d+$/.test(input.value) && +input.value <= 64;
    refresh.disabled = input.disabled = busy;
    undo.disabled = busy || !dirty;
    limit.set(dirty && !valid ? "Enter a whole number from 0 to 64." : "");
    save.disabled = busy || unconfirmed || !dirty || !valid;
    changes.className = "inline-note";
    setText(changes, dirty ? "Unsaved changes" : "");
  }

  async function load(saving = false) {
    if (busy || (saving && save.disabled)) return;
    const focus = document.activeElement;
    busy = true;
    writing = saving;
    sync();
    if (saved === null) state.loading("Reading Qwen status");
    else state.hide();
    if (saving) setText(changes, "Saving…");
    let failure = null;
    try {
      const [data, recent] = await Promise.all([
        saving ? post("/providers", { qwen_concurrency: Number(input.value) }).catch((error) => {
          // Confirm the actual limit without replaying a write that may have succeeded.
          failure = error.message;
          return get("/providers");
        }) : get("/providers"),
        get("/requests?limit=200").catch(() => null),
      ]);
      const row = data?.providers?.find((item) => item.id === "qwen");
      const value = data?.settings?.qwen_concurrency;
      if (!row || !Number.isInteger(value)) throw new Error("Qwen status is unavailable on this server.");
      update(row, recent?.requests);
      if (!changed() || (saving && !failure)) input.value = String(value);
      saved = value;
      unconfirmed = false;
      state.hide();
      content.hidden = false;
      setText(updated, `Updated ${fmtTime(new Date())}`);
    } catch (error) {
      failure ??= error.status === 404 ? "Update the proxy for provider controls." : error.message;
      if (saving) unconfirmed = true;
      state.error(unconfirmed ? "Could not confirm the Qwen limit. Refresh status before saving again." : failure, () => load());
    } finally {
      busy = writing = false;
      sync();
      if (saving) {
        changes.className = failure ? "inline-error" : "inline-note";
        setText(changes, failure || "Saved.");
      }
      if (!panel.hidden && panel.contains(focus) && document.activeElement === document.body) focus.focus();
    }
  }

  function show() {
    load();
    freebuff.show();
  }

  return { show, hide: freebuff.hide, unsaved: () => (writing || changed()) && "changes in Providers" };
}
