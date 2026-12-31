import { test } from "node:test";
import assert from "node:assert/strict";
import { Event, html } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { openCopyForm, openServerForm } = await load("mcp_form.js");
const offer = { device: `d-${"1".repeat(32)}`, name: "Studio <img>", id: "a".repeat(32), stamp: "b".repeat(64),
  entry: { name: "notes", transport: "stdio", command: "D:\\Tools Folder\\notes.exe",
    args: ["--dir", "D:\\User Files\\", ' a "quoted" <script> ', "--test"], cwd: "D:\\User Files",
    url: null, timeout: 10.5, env_keys: ["API_KEY"], header_keys: [] } };
const idle = () => new Promise((resolve) => setImmediate(resolve));
const dialog = () => document.querySelector("dialog");
const button = (name) => dialog().querySelectorAll("button").find((node) => node.textContent === name);
const enter = (node) => node.dispatchEvent(new Event("keydown", { key: "Enter", bubbles: true }));
function control(label) {
  const item = dialog().querySelectorAll("label").find((node) => node.textContent.startsWith(label));
  assert.ok(item, label);
  return document.getElementById(item.getAttribute("for"));
}
function change(label, value) {
  const node = control(label);
  node.value = value;
  node.dispatchEvent(new Event("input"));
}

function review(t, entry = {}, submit = async ({ name }) => ({ ok: true, name })) {
  const fetch = t.mock.method(globalThis, "fetch", async () => { throw new Error("Unexpected API request"); });
  const writes = [];
  const saved = [];
  const handle = openCopyForm({ ...offer, entry: { ...offer.entry, ...entry } }, (data) => {
    writes.push(data);
    return submit(data);
  }, (result) => saved.push(result));
  assert.equal(handle.dialog, dialog());
  t.after(() => {
    handle.close();
    assert.equal(fetch.mock.callCount(), 0);
  });
  return { writes, saved, handle };
}

test("review shows source and literal program, requires a local value and explicit Add server", async (t) => {
  const waiting = Promise.withResolvers();
  const { writes, saved } = review(t, { env: { API_KEY: "not copied" }, auto_approve: ["never copied"] }, () => waiting.promise);
  assert.match(dialog().textContent, /Studio <img> \(11111111\).*this computer.*arguments and paths.*all tools.*No approvals/);
  assert.match(dialog().textContent, /missing values/);
  assert.doesNotMatch(html(dialog()), /<script>|<img>|not copied|aaaaaaaa|bbbbbbbb/);
  assert.ok(dialog().querySelector("pre").textContent.includes(JSON.stringify(offer.entry.args)));
  assert.equal(control("Name").value, "notes");
  assert.equal(control("Command").value, offer.entry.command);
  assert.equal(control("Arguments").value, offer.entry.args.join("\n"));
  assert.equal(control("Working directory").value, offer.entry.cwd);
  const secret = control("Environment variable: API_KEY");
  assert.equal(secret.type, "password");
  assert.equal(secret.value, "");
  for (const invalid of ["", "***", "...", "  "]) {
    secret.value = invalid;
    button("Add server").click();
    assert.equal(document.activeElement, secret);
    assert.match(dialog().textContent, /Enter a local value/);
  }
  secret.value = "local=value";
  for (const input of dialog().querySelectorAll("input")) enter(input);
  assert.deepEqual(writes, []);
  assert.doesNotMatch(html(dialog()), /local=value/);
  const save = button("Add server");
  save.click();
  save.click();
  assert.ok(save.disabled && button("Cancel").disabled);
  assert.deepEqual(writes, [{ name: "notes", command: offer.entry.command, args: offer.entry.args, cwd: offer.entry.cwd,
    env: { API_KEY: "local=value" }, transport: "stdio", timeout: 10.5, disabled: false, headers: {}, url: null }]);
  assert.deepEqual(saved, []);
  waiting.resolve({ ok: true, name: "notes" });
  await idle();
  assert.deepEqual(saved, [{ ok: true, name: "notes" }]);
  assert.equal(dialog(), null);
});

test("conflicts allow a rename and preserve reviewed paths, arguments and switch without echoing errors", async (t) => {
  const { writes, saved } = review(t, { env_keys: [] }, async ({ name }) => {
    if (name === "notes") throw { code: "mcp_exists", status: 409, message: "sensitive", fields: { name: "sensitive" } };
    return { ok: true, name };
  });
  change("Command", "/bin/notes");
  change("Arguments", '--folder\n/opt/demo files\n"literal"\n\n last ');
  change("Working directory", "/opt/demo");
  change("Timeout", "5");
  dialog().querySelector("input[type=checkbox]").checked = true;
  button("Add server").click();
  await idle();
  assert.equal(document.activeElement, control("Name"));
  assert.match(dialog().textContent, /already exists/);
  assert.doesNotMatch(dialog().textContent, /sensitive/);
  assert.deepEqual(saved, []);
  change("Name", "notes-local");
  button("Add server").click();
  await idle();
  assert.equal(writes.length, 2);
  assert.deepEqual(writes[1], { name: "notes-local", command: "/bin/notes", cwd: "/opt/demo", timeout: 5,
    args: ["--folder", "/opt/demo files", '"literal"', "", " last "], disabled: true, transport: "stdio", url: null, env: {}, headers: {} });
  assert.deepEqual(saved, [{ ok: true, name: "notes-local" }]);
});

test("an empty argument or embedded newline survives review as a single argument", async (t) => {
  const args = ["", "one\r\ntwo", "\"three\""];
  const { writes } = review(t, { args, env_keys: [], cwd: null });
  const values = control("Arguments").value;
  assert.deepEqual(JSON.parse(values), args);
  for (const invalid of ["[", "[1]", "{}"]) {
    change("Arguments", invalid);
    button("Add server").click();
    assert.equal(writes.length, 0);
  }
  change("Arguments", values);
  button("Add server").click();
  await idle();
  assert.deepEqual(writes[0].args, args);
  assert.equal(writes[0].cwd, null);
});

for (const transport of ["http", "sse"]) test(`${transport}: review URL and supply missing headers locally`, async (t) => {
  const { writes } = review(t, { transport, command: null, args: [], cwd: null, url: "https://example.test/mcp",
    env_keys: [], header_keys: ["Authorization", "X-Account"] });
  assert.equal(control("URL").value, "https://example.test/mcp");
  assert.match(dialog().textContent, /Check the URL.*https:\/\/example.test\/mcp/);
  assert.equal(dialog().querySelector("a"), null);
  const url = "http://localhost:9999/mcp";
  change("URL", url);
  assert.ok(!html(dialog()).includes(url));
  change("Header: Authorization", "Bearer local");
  button("Add server").click();
  assert.deepEqual(writes, []);
  change("Header: X-Account", "id:here");
  assert.doesNotMatch(html(dialog()), /Bearer local|id:here/);
  button("Add server").click();
  await idle();
  assert.deepEqual(writes, [{ name: "notes", command: null, cwd: null, timeout: 10.5, args: [], disabled: false, transport,
    url, env: {}, headers: { Authorization: "Bearer local", "X-Account": "id:here" } }]);
});

test("stale offers and invalid replies do not save or retry; closing retires the Add action", async (t) => {
  const { writes, saved, handle } = review(t, { env_keys: [] }, async () => {
    if (writes.length === 1) throw { status: 409, message: "private details" };
    return { ok: false, name: "private details" };
  });
  const add = button("Add server");
  add.click();
  await idle();
  assert.match(dialog().textContent, /changed or expired/);
  assert.doesNotMatch(dialog().textContent, /private details/);
  add.click();
  await idle();
  assert.match(dialog().textContent, /Could not confirm/);
  handle.close();
  add.click();
  assert.equal(dialog(), null);
  assert.equal(writes.length, 2);
  assert.deepEqual(saved, []);
});

test("regular add still accepts Enter and edit sends only changed fields to the normal endpoints", async (t) => {
  const writes = [];
  const saved = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    if (path === "/ui/api/session") return Response.json({ token: "dashboard" });
    writes.push([path, init.method, JSON.parse(init.body)]);
    return Response.json({ name: "demo" });
  });
  t.after(() => dialog()?.close());
  openServerForm(null, (result) => saved.push(result));
  change("Name", "demo");
  change("Command", "npx");
  change("Arguments", "  -y \n\n demo");
  change("Environment", "ONE=two");
  enter(control("Command"));
  await idle();
  assert.equal(dialog(), null);
  openServerForm({ name: "demo", command: "npx", args: ["***"], env: { ONE: "***" } }, (result) => saved.push(result));
  change("Timeout", "8");
  button("Save").click();
  await idle();
  assert.deepEqual(writes, [["/ui/api/mcp", "POST", { name: "demo", command: "npx", transport: "stdio", timeout: null,
    disabled: false, args: ["-y", "demo"], env: { ONE: "two" } }], ["/ui/api/mcp/demo", "PUT", { timeout: 8 }]]);
  assert.deepEqual(saved, [{ name: "demo" }, { name: "demo" }]);
});
