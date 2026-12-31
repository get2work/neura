// Server copies become ordinary downstream servers. They do not grant remote access.
import { ApiError, get, post } from "./api.js";
import { ask } from "./asking.js";
import { field, openDialog } from "./dialog.js";
import { badge, el, fill, poller, setText } from "./dom.js";
import { openCopyForm } from "./mcp_form.js";
import { onThisComputer } from "./offline.js";
import { peerID } from "./pairing.js";

const PATH = "/mcp-transfer";
const STALE = "This copy changed or expired. Close and review again.";
const local = () => globalThis.location && onThisComputer();
const who = (name, id) => `${name} (${peerID(id)})`;
const text = (value) => typeof value === "string" && !!value.trim();
const id = (value) => text(value) && /^[0-9a-f]{32}$/.test(value);
const strings = (list) => Array.isArray(list) && list.every((value) => typeof value === "string");
const note = (value) => el("p", { class: "panel-sub", text: value });
const button = (text, onclick, primary = false) => el("button", { class: primary ? "btn btn-primary" : "btn", type: "button", text, onclick });

function valid({ entry, stamp }) {
  return text(stamp) && /^[0-9a-f]{64}$/.test(stamp) && text(entry?.name) && /^[A-Za-z0-9_.-]{1,64}$/.test(entry.name) &&
    Object.keys(entry).length === 9 && Number.isFinite(entry.timeout) && entry.timeout > 0 &&
    strings(entry.args) && strings(entry.env_keys) && strings(entry.header_keys) &&
    (entry.transport === "stdio" ? text(entry.command) && (entry.cwd === null || text(entry.cwd)) && entry.url === null && !entry.header_keys.length
      : ["http", "sse"].includes(entry.transport) && text(entry.url) && entry.command === null && entry.cwd === null && !entry.args.length && !entry.env_keys.length);
}

function details(entry) {
  const row = (label, text) => [el("dt", { text: label }), el("dd", { class: "mono", text })];
  return el("dl", {}, row("Server", entry.name), row("Transport", entry.transport),
    entry.command && row("Command", entry.command),
    entry.command && row("Arguments", JSON.stringify(entry.args)),
    entry.cwd && row("Working folder", entry.cwd), entry.url && row("URL", entry.url),
    row("Timeout", `${entry.timeout} s`), row("Environment", entry.env_keys.join(", ") || "None"),
    row("Headers", entry.header_keys.join(", ") || "None"));
}

function failure(error, fallback) {
  if (error.code === "bad_ui_token") return "Neura restarted. Refresh the page and review again. No retry sent.";
  if (error.code === "mcp_copy_unsafe") return "Cannot copy this configuration safely. Check for secrets or unsupported options in the command, arguments, paths or URL.";
  if (error.status === 409) return STALE;
  if (error.status === 403) return "Open Neura directly on this computer to manage copies.";
  if (error.status === 404) return "Check the pairing and update Neura on both devices.";
  return fallback;
}

function openShare(server, current, initial) {
  let update;
  const modal = openDialog(`Share ${server}`, (dlg) => {
    const target = el("select", { class: "select", autocomplete: "off", onchange: preview });
    const recipient = field("Send to", target);
    const status = el("div", { role: "status", class: "inline-note" });
    const error = el("div", { role: "alert", class: "inline-error" });
    const summary = el("div");
    const cancel = button("Cancel", () => dlg.close());
    const send = button("Send copy", submit, true);
    send.disabled = true;
    const body = el("div", { class: "mcp-send" }, recipient.node, status, error, summary);
    let peers, version = 0, ready, sending = false;
    const selected = () => peers?.find((peer) => peer.id === target.value);
    const active = () => dlg.dialog.open && current();

    function reset() {
      version++;
      ready = null;
      send.disabled = true;
      fill(summary);
      setText(error, "");
      setText(status, "");
    }

    async function preview() {
      if (sending || !dlg.dialog.open) return;
      reset();
      const peer = selected();
      if (!peer) return;
      const before = version;
      const matches = () => before === version && selected()?.id === peer.id && active();
      setText(status, "Checking what will be sent…");
      try {
        const reply = await post(`${PATH}/preview`, { server, device: peer.id, confirm: true }, { retryToken: false, shouldSend: matches });
        if (before !== version || !dlg.dialog.open) return;
        if (!matches()) return setText(error, STALE);
        if (!valid(reply) || reply.entry.name !== server) throw new Error();
        fill(summary, details(reply.entry));
        ready = { matches, stamp: reply.stamp, peer };
        send.disabled = false;
      } catch (problem) {
        if (before === version) setText(error, failure(problem, "Could not preview the server. Close and check its configuration."));
      } finally {
        if (before === version) setText(status, "");
      }
    }

    async function submit() {
      if (!ready || sending || send.disabled) return;
      const { peer, stamp, matches } = ready;
      if (!matches()) {
        reset();
        return setText(error, STALE);
      }
      sending = send.disabled = cancel.disabled = target.disabled = true;
      dlg.setBusy(true);
      dlg.dialog.focus();
      setText(status, "Sending copy…");
      try {
        const result = await post(`${PATH}/send`, { server, device: peer.id, stamp, confirm: true },
          { retryToken: false, shouldSend: matches });
        if (result?.ok !== true || !id(result.id)) throw new Error();
        fill(body, el("p", { role: "status", text: `Copy sent to ${who(peer.name, peer.id)}. Open MCP there and choose Review & add within 15 minutes.` }));
      } catch (problem) {
        fill(body, el("p", { class: "inline-error", role: "alert", text: failure(problem,
          "Could not confirm delivery. Check the other device’s MCP tab and WireGuard connection. No retry sent.") }));
      } finally {
        dlg.setBusy(false);
        send.remove();
        cancel.disabled = false;
        setText(cancel, "Close");
        if (dlg.dialog.open) cancel.focus();
      }
    }

    update = (rows) => {
      const next = rows?.map(({ name, id }) => ({ name, id }));
      const first = !peers;
      if (peers && JSON.stringify(peers) === JSON.stringify(next)) return;
      const previous = selected();
      peers = next;
      const same = previous && selected()?.name === previous.name;
      if (sending) {
        if (!same) version++;
        return;
      }
      if (!same) reset();
      recipient.node.hidden = !peers?.length;
      if (!peers?.length) return setText(status, !peers ? "Checking paired devices…" :
        "No paired devices available. Check WireGuard and pair the computers in Local models → Devices.");
      fill(target, el("option", { value: "", text: "Choose a paired device" }),
        peers.map((peer) => el("option", { value: peer.id, text: who(peer.name, peer.id) })));
      target.value = same ? previous.id : first && peers.length === 1 ? peers[0].id : "";
      if (first && target.value) preview();
      else if (previous && !same) setText(error, "Recipient changed. Choose a device again.");
    };
    body.append(note("The recipient can add all tools locally. Their device runs the program or connects to the URL. They may need to install dependencies or supply keys."),
      note("Environment and header values, tool permissions and the on/off setting stay here. You cannot revoke a copy. The offer expires after 15 minutes."));
    return { body, actions: [cancel, send], focus: initial?.length ? target : cancel };
  });
  update(initial);
  return { ...modal, update };
}

export function createMcpTransfer(onSaved) {
  const error = el("div", { class: "inline-error mcp-copy-status", role: "alert" });
  const status = el("div", { class: "inline-note mcp-copy-status", role: "status", tabindex: "-1" });
  const list = el("div", { "aria-live": "polite" });
  const node = el("div", {}, error, status, list);
  const cards = new Map();
  let peers, sender, review;
  let generation = 0;
  const active = () => watch.active && !document.hidden && local();

  function remove(key) {
    cards.get(key)?.node.remove();
    cards.delete(key);
  }

  function card(key, offer) {
    const { name, device, entry, id, stamp } = offer;
    const origin = who(name, device);
    const current = () => active() && !list.hidden && cards.get(key)?.node === row;
    let busy = false;
    const add = button("Review & add", open, true);
    const dismiss = button("Dismiss", discard);
    const row = el("article", { class: "card toolbar mcp-copy", "aria-label": `Pending server ${entry.name} from ${origin}` },
      el("div", { class: "panel-title" }, el("div", { class: "toolbar" }, badge("Server copy", "accent"),
        el("strong", { class: "server-name mono", text: entry.name }), badge(entry.transport, "outline")),
      el("p", { class: "panel-sub" }, "From ", el("bdi", { text: origin }), ". Add locally with all tools. Expires 15 minutes after sending.")),
      el("div", { class: "toolbar" }, add, dismiss));

    async function decide(config, form) {
      const action = config ? "accept" : "dismiss";
      const before = generation;
      const matches = () => before === generation && current() && (!form || form.dialog.open);
      if (busy || !matches()) throw new ApiError(STALE, { status: 409 });
      busy = row.inert = true;
      let sent = false;
      try {
        const result = await post(`${PATH}/${action}`, { device, id, stamp, confirm: true, config },
          { retryToken: false, shouldSend: () => (sent = matches()) });
        if (!sent) throw new ApiError(STALE, { status: 409, code: before !== generation ? "mcp_copy_paused" : null });
        if (result.ok !== true || (config && result.name !== config.name)) throw new Error();
        if (current()) remove(key);
        return result;
      } finally {
        busy = row.inert = false;
        // A pending read started before the write must not restore the old card.
        if (sent) {
          generation++;
          watch.now();
        }
      }
    }

    function open() {
      if (busy || !current() || review?.dialog.open) return;
      setText(status, "");
      const form = openCopyForm(offer, (config) => decide(config, form), (result) => {
        if (!active()) return;
        setText(status, `Added ${result.name} to Downstream servers with all tools.`);
        status.focus();
        onSaved();
      });
      review = {
        ...form, key, device, host: location.host ?? location.hostname,
        checking(value) {
          const changed = cards.get(key)?.node !== row;
          form.setPause(value ? "Checking copy…" : changed ? "Copy changed" : "");
        },
      };
      form.dialog.addEventListener("close", () => { if (review?.dialog === form.dialog) review = null; });
    }

    async function discard() {
      if (busy || !current()) return;
      if (!await ask("Dismiss server copy?", `Discard ${entry.name} from ${origin} without adding it to this computer?`, "Dismiss")) return;
      if (busy || !current()) return;
      setText(status, "Dismissing copy…");
      try {
        await decide();
        if (!active()) return;
        setText(status, `Dismissed ${entry.name} from ${origin}.`);
        status.focus();
      } catch (problem) {
        if (active()) setText(status, failure(problem, "Could not confirm dismissal. No retry sent."));
      }
    }
    return { node: row, shape: JSON.stringify(offer) };
  }

  function render(rows) {
    const seen = new Set();
    for (const offer of rows) {
      const key = `${offer.device}:${offer.id}`;
      if (seen.has(key) || !text(offer.name) || !text(offer.device) || !/^d-[0-9a-f]{32}$/.test(offer.device) ||
          !id(offer.id) || !valid(offer)) throw new Error();
      seen.add(key);
      if (cards.get(key)?.shape === JSON.stringify(offer)) continue;
      remove(key);
      const item = card(key, offer);
      cards.set(key, item);
      list.append(item.node);
    }
    for (const key of cards.keys()) if (!seen.has(key)) remove(key);
  }

  function pauseReview() {
    // Recovery must not revive an approval still waiting for the session.
    generation++;
    list.hidden = true;
    review.checking(true);
  }

  const watch = poller(async () => {
    if (!active()) return;
    const before = generation;
    try {
      const data = await get(PATH);
      if (!active() || before !== generation) return;
      if (!Array.isArray(data.pending)) throw new Error();
      if (review?.dialog.open && Array.isArray(data.unavailable) && data.unavailable.includes(review.device)) return pauseReview();
      render(data.pending);
      if (review && !cards.has(review.key)) review.close();
      else if (list.hidden) review?.checking(false);
      list.hidden = false;
      setText(error, "");
    } catch (problem) {
      if (!active() || before !== generation) return;
      if (review?.dialog.open) pauseReview();
      else render([]);
      setText(error, failure(problem, "Could not check for server copies. Checking again shortly."));
    }
  }, 8000);

  return {
    node,
    show() {
      if (review && (!local() || review.host !== (location.host ?? location.hostname))) review.close();
      if (local()) watch.start();
    },
    hide() {
      // Visibility pauses the current section. A second hide means navigation while hidden.
      const pause = watch.active && document.hidden && local() && location.hash === "#mcp" && review?.dialog.open;
      watch.stop();
      generation++;
      sender?.close();
      peers = sender = null;
      if (pause) pauseReview();
      else {
        review?.close();
        review = null;
        render([]);
      }
      setText(error, "");
      setText(status, "");
    },
    peers(rows) {
      if (!active()) return;
      peers = rows;
      if (sender?.dialog.open) sender.update(rows);
    },
    share(server, current) {
      if (!active() || !current() || sender?.dialog.open) return;
      const modal = openShare(server, () => active() && current(), peers);
      sender = modal;
      modal.dialog.addEventListener("close", () => { if (sender === modal) sender = null; });
    },
  };
}
