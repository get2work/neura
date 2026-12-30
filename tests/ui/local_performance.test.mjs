import { test } from "node:test";
import assert from "node:assert/strict";
import { Event } from "./dom_stub.mjs";
import { load } from "./assets.mjs";

const { createLocalPerformance } = await load("local_performance.js");
const { fmtInt, fmtFull } = await load("dom.js");
const one = "local/one";
const two = "local/two";
const sample = (more) => ({ at: 1700000000, model: one, duration_ms: 2000, first_ms: 500, prompt: 8, completion: 12, ok: true, ...more });
const cells = (node) => node.querySelectorAll("tbody tr").map((row) => row.querySelectorAll("td").map((cell) => cell.textContent));

test("loading, unavailable, empty and one request are distinct; one measurement draws one dot", () => {
  const { node, update } = createLocalPerformance();
  assert.match(node.textContent, /Loading/);
  update(null);
  assert.match(node.textContent, /unavailable/);
  update([]);
  assert.match(node.textContent, /No recent local requests/);
  assert.equal(node.querySelector("select").hidden, true);
  assert.equal(node.querySelector("details").hidden, true);
  assert.equal(node.querySelector("svg"), null);
  update([], one);
  assert.equal(node.querySelector("option").textContent, `${one} (configured)`, "configured does not imply running");
  update([sample()]);
  assert.equal(node.querySelector("select").value, one);
  assert.equal(node.querySelector("details").hidden, false);
  assert.match(node.textContent, /1 request · 1 succeeded · 0 errors · Input: 8 tokens · Output: 12 tokens/);
  assert.match(node.textContent, /output tokens divided by total seconds/);
  const plots = node.querySelectorAll('svg[role="img"]');
  assert.equal(plots.length, 3);
  for (const plot of plots) {
    assert.equal(plot.namespaceURI, "http://www.w3.org/2000/svg");
    assert.ok(plot.getAttribute("aria-label").includes("Request details"));
    assert.equal(plot.querySelector("circle").getAttribute("cx"), "50%");
    assert.equal(plot.querySelector("line"), null);
  }
  const when = fmtFull(sample().at);
  assert.equal(plots[0].querySelector("title").textContent, `#1 · ${when} · Success\nOutput speed: 6 tok/s`);
  assert.deepEqual(cells(node), [[`#1 · ${when}`, "Success", "8", "12", "6 tok/s", "500 ms", `${fmtInt(2000)} ms`]]);
  assert.equal(node.querySelector("[style]"), null);
});

test("speed excludes failures, missing counts and zero duration; gaps never become zero or join the line", () => {
  const { node, update } = createLocalPerformance();
  update([sample(), sample({ ok: false, first_ms: null, prompt: null, completion: null }),
    sample({ completion: 0, first_ms: 0 }), sample({ duration_ms: 0 }), sample({ completion: null })], one);
  const [speed, first, total] = node.querySelectorAll("svg");
  assert.match(node.textContent, /5 requests · 4 succeeded · 1 error · Input: at least 32 tokens · Output: at least 24 tokens/);
  assert.deepEqual(speed.querySelectorAll("circle").map((dot) => [dot.getAttribute("cx"), dot.getAttribute("cy")]), [["10%", "0%"], ["50%", "100%"]]);
  assert.equal(speed.querySelectorAll("line").length, 0);
  assert.equal(first.querySelectorAll("line").length, 2);
  assert.equal(total.querySelectorAll("line").length, 4);
  assert.match(total.querySelectorAll("title")[1].textContent, /#2 .*Error\nTotal time: 2.00 s/);
  assert.equal(node.querySelector(".tile-value").textContent, "3 tok/s");
  const rows = cells(node);
  assert.deepEqual(rows[1].slice(1, 6), ["Error", "Unavailable", "Unavailable", "Unavailable", "Unavailable"]);
  assert.deepEqual(rows[2].slice(3, 6), ["0", "0 tok/s", "0 ms"]);
  assert.equal(rows[3][4], "Unavailable");
  assert.equal(rows[4][4], "Unavailable");
  update([sample({ prompt: null, completion: null, first_ms: null, duration_ms: 0 })], one);
  assert.match(node.textContent, /Input: not reported · Output: not reported/);
  assert.equal(node.querySelectorAll("svg").length, 1);
  assert.equal(node.querySelector("circle").getAttribute("cy"), "100%");
  assert.equal(node.querySelector(".tile-value").textContent, "0 ms");
  update([sample({ ok: false })], one);
  assert.match(node.querySelector(".tile").textContent, /Output speedNo readings/);
});

test("model choice survives new polls, configured model changes and eviction; controls keep focus", (t) => {
  const { node, update } = createLocalPerformance();
  document.body.append(node);
  t.after(() => { document.body.focus(); node.remove(); });
  const list = [sample(), sample({ model: two, completion: 70 })];
  update(list, one);
  const select = node.querySelector("select");
  assert.equal(select.value, one);
  assert.deepEqual(select.options.map((o) => o.value), [one, two]);
  assert.deepEqual(cells(node).map((row) => row[4]), ["6 tok/s"]);
  select.focus();
  select.value = two;
  select.dispatchEvent(new Event("change"));
  assert.deepEqual(cells(node).map((row) => row[4]), ["35 tok/s"]);
  const plot = node.querySelector("svg");
  const option = select.options[1];
  update([...structuredClone(list), sample()], "local/three");
  assert.equal(node.querySelector("select"), document.activeElement);
  assert.equal(select.value, two);
  assert.equal(select.options[1], option);
  assert.equal(node.querySelector("svg"), plot, "unrelated requests leave tooltips alone");
  node.querySelector("details").open = true;
  node.querySelector("summary").focus();
  update([sample()], one);
  assert.equal(select.value, two);
  assert.match(node.textContent, /No recent requests for local\/two/);
  assert.equal(node.querySelector("table"), null);
  assert.equal(node.querySelector("summary"), document.activeElement);
  update([...list, sample({ model: two })], one);
  assert.equal(node.querySelector("details").open, true);
  assert.equal(node.querySelector("summary"), document.activeElement);
  assert.deepEqual(cells(node).map((row) => row[4]), ["35 tok/s", "6 tok/s"]);
  node.querySelector(".table-wrap").focus();
  update(list, two);
  assert.equal(node.querySelector(".table-wrap"), document.activeElement);
  assert.equal(option.textContent, `${two} (configured)`);
});

test("chart window follows the model filter; totals and the table cover the entire recent history", () => {
  const { node, update } = createLocalPerformance();
  const list = Array.from({ length: 31 }, (_, i) => sample({ at: 1700000000 + i, completion: i * 2 }));
  update([...list, sample({ model: two })], one);
  assert.match(node.textContent, /31 requests · 31 succeeded · 0 errors · Input: 248 tokens · Output: 930 tokens/);
  assert.match(node.textContent, /last 30 requests, oldest first/);
  assert.equal(cells(node).length, 31);
  const points = node.querySelector("svg").querySelectorAll("title");
  assert.equal(points.length, 30);
  assert.match(points[0].textContent, /^#2 .*\nOutput speed: 1 tok\/s$/);
  assert.match(points.at(-1).textContent, /^#31 .*\nOutput speed: 30 tok\/s$/);
});
