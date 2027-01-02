// Copying (dom.js) where the browser has no navigator.clipboard: a page opened over plain HTTP from another device. The fake DOM has no
// selection of its own; what a real browser puts on the clipboard was looked at with _scratch/spares/piece3/copy.mjs.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import "./dom_stub.mjs";
import { ASSETS, load } from "./assets.mjs";

const { copyButton, copyText, el } = await load("dom.js");
const { copyLine } = await load("setup_parts.js");

const idle = () => new Promise((resolve) => setImmediate(resolve));
/** The older way: what it copied, and where its field was. */
function older(t, works = true) {
  const copies = [];
  document.execCommand = (what) => {
    const field = document.querySelectorAll("textarea").find((node) => node.getAttribute("aria-hidden") === "true");
    copies.push([what, field?.value, field?.parentNode]);
    return works;
  };
  t.after(() => {
    delete document.execCommand;
    delete document.selected;
    document.body.replaceChildren();
  });
  return copies;
}

test("the copy buttons work without the clipboard of a secure page, and leave the focus and the page as they were", async (t) => {
  const copies = older(t);
  const button = copyButton("one\ntwo", "Copy the code");
  const note = el("span");
  const text = el("code", { text: "neura update" });
  document.body.append(button, note, text);
  button.focus();
  button.click();
  await idle();
  assert.ok(button.isConnected && button.classList.contains("is-done"));
  assert.match(button.textContent, /Copied/);
  assert.equal(document.activeElement, button);
  await copyText("neura update", note, text);
  assert.equal(note.textContent, "Copied.");
  assert.deepEqual(copies.map(([what, value]) => [what, value]), [["copy", "one\ntwo"], ["copy", "neura update"]]);
  assert.equal(document.querySelector("textarea"), null);
});

test("in an open dialog the text is taken from inside it: nothing behind it can be selected", async (t) => {
  const copies = older(t);
  const dialog = el("dialog");
  const button = copyButton("N1-secret");
  dialog.append(button);
  document.body.append(dialog);
  dialog.showModal();
  button.click();
  await idle();
  assert.equal(copies[0][2], dialog);
});

test("where nothing can be copied the text is selected, whole, and it is said", async (t) => {
  older(t, false);
  for (const [value, tag] of [["qwen4-max", "input"], ["line one\nline two", "textarea"]]) {
    const row = el("div", {}, copyButton(value, "Copy it"));
    document.body.append(row);
    row.querySelector("button").click();
    await idle();
    const field = row.querySelector(".copy-fallback");
    assert.deepEqual([field.localName, field.value], [tag, value]);
    assert.equal(document.activeElement, field);
    assert.match(field.getAttribute("aria-label"), /^Copy it: could not copy, it is selected$/);
    assert.match(row.textContent, /Could not copy\. It is selected: copy it by hand\./);
  }
  const line = copyLine("http://10.77.0.5:8090/v1", "the address");
  document.body.append(line);
  line.querySelector("button").click();
  await idle();
  assert.equal(document.selected.textContent, "http://10.77.0.5:8090/v1");
  assert.match(line.textContent, /Could not copy\. It is selected: copy it by hand\.$/);
});

test("no other module writes to the clipboard by itself", async () => {
  const found = [];
  for (const name of (await readdir(ASSETS)).filter((name) => name.endsWith(".js"))) {
    if (/clipboard\.write|execCommand/.test(await readFile(path.join(ASSETS, name), "utf8"))) found.push(name);
  }
  assert.deepEqual(found, ["dom.js"]);
});
