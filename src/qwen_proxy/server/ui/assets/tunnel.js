// The running WireGuard listener is separate from the address saved for the next start.

import { el, fill, setBadge, setText } from "./dom.js";
import { copyLine } from "./setup_parts.js";

const KEY = "QWEN_PROXY_WIREGUARD";
const STATES = { __proto__: null, listening: ["On", "ok"], waiting: ["Not connected yet", "warn"], away: ["Not connected", "warn"], port: ["Port in use", "warn"] };

export function createTunnel() {
  let now; // server.wireguard of GET /status
  let row = null;

  const state = el("span", { class: "badge" });
  const says = el("span", { role: "status" });
  const line = el("p", { class: "setup-state" }, state, says);
  const link = el("div");
  const restart = el("p", { class: "inline-note", role: "status" });
  const how = el("div", { class: "setup-how" },
    el("p", {}, el("strong", { text: "On the Neura host: " }), "Enter the host’s private WireGuard IPv4 address and trusted subnet prefix (CIDR), for example ",
      el("code", { class: "mono", text: "10.77.0.5/24" }), ". Save and restart Neura."),
    el("p", {}, el("strong", { text: "On another PC, Mac or phone: " }), "Connect to the same permitted subnet. Paste the full dashboard URL into the address bar, including http://, the port and /ui. Don’t use the pairing URL. 127.0.0.1 is local only."),
    el("details", { class: "fold" }, el("summary", { text: "Can’t open the dashboard?" }),
      el("p", { text: "Check Addresses in WireGuard on the host. The prefix here must include the other device’s tunnel IP. /32 excludes all other devices." }),
      el("p", { text: "Check that the tunnel is active on both devices and the host firewall allows the dashboard’s TCP port from trusted peers only. Never open it to the public internet." })));
  const node = el("div", { class: "setup" }, el("div", { class: "setup-body" }, line, link, restart,
    el("p", { class: "callout setup-callout" }, el("strong", { text: "Every device in that network can do everything here:" }),
      " use your Qwen account, change settings, and add MCP servers, which are programs that run on this computer. Use a network whose devices are all yours."), how));

  function draw() {
    how.hidden = Boolean(row?.locked);
    restart.hidden = how.hidden || row?.pending == null || Boolean(row.overridden);
    setText(restart, restart.hidden ? "" : row.pending ? "Restart needed to apply the saved address." : "Restart needed to turn off WireGuard sharing.");

    line.hidden = now === undefined || how.hidden;
    const listening = now?.state === "listening";
    const hostOnly = listening && row?.value?.endsWith("/32");
    const url = listening && !hostOnly && !line.hidden ? now.url ?? "" : "";
    const [name, kind] = now ? STATES[now.state] ?? [now.state, "unknown"] : ["Off", "outline"];
    setBadge(state, line.hidden ? "" : name, hostOnly ? "warn" : kind);
    let message = now ? now.message : "Only this computer gets in.";
    if (hostOnly) message = "Listening, but /32 excludes all other devices.";
    else if (listening) message = url ? "Your phone, PC or Mac needs WireGuard. Try this dashboard URL:" : "Listening. No dashboard URL reported.";
    setText(says, line.hidden ? "" : message);

    link.hidden = !url;
    if (link.dataset.url === url) return; // a poll must not take the focus off Copy
    link.dataset.url = url;
    fill(link, url ? [copyLine(url, "the WireGuard dashboard URL"),
      el("p", { class: "setup-note", text: "Listening on WireGuard. Remote access was not tested." })] : null);
  }
  draw();

  return {
    node,
    load(rows) {
      row = rows.get(KEY) ?? null;
      draw();
    },
    learn(status) {
      now = status.server?.wireguard;
      draw();
    },
    hide() {},
    unsaved: () => [],
  };
}
