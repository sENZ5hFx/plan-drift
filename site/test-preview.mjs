import assert from "node:assert/strict";
import {createHash, webcrypto} from "node:crypto";
import {readFileSync} from "node:fs";
import vm from "node:vm";

const html = readFileSync(new URL("./plan-drift-preview.html", import.meta.url), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)?.[1];
assert.ok(script);
assert.doesNotMatch(script, /\b(fetch|XMLHttpRequest|WebSocket|sendBeacon)\b/);
assert.doesNotMatch(html, /<form\b[^>]*\baction\s*=/i);
assert.match(html, /connect-src 'none'; form-action 'none'/);
assert.match(html, /type="submit" disabled>Check patch hash/);
const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(hit => hit[1]);
assert.equal(ids.length, new Set(ids).size, "IDs are unique");
for (const hit of html.matchAll(/href="#([^"]+)"/g)) assert.ok(ids.includes(hit[1]), "link target: " + hit[1]);
assert.deepEqual([...html.matchAll(/href="(https:\/\/buy\.stripe\.com\/[^"]+)"/g)].map(hit => hit[1]).sort(), [
  "https://buy.stripe.com/9B66oH2OOazdf0HcmM8N200",
  "https://buy.stripe.com/fZu4gz2OOazd4m3biI8N201",
].sort());
assert.doesNotMatch(html.match(/<article class="card price-card proposed">[\s\S]*?<\/article>/)?.[0] || "", /<a\b|<button\b/);
for (const price of ["$0", "$49", "$490/year", "$79", "$790/year"]) assert.ok(html.includes(price), price);

class Element {
  constructor(textContent = "") {this.textContent = textContent; this.children = []; this.dataset = {}; this.handlers = {};}
  replaceChildren(...children) {this.children = children;}
  append(...children) {this.children.push(...children);}
  addEventListener(event, cb) {this.handlers[event] = cb;}
}
const payload = Buffer.from("diff --git a/file.txt b/file.txt\n");
const digest = createHash("sha256").update(payload).digest("hex");
const fromBytes = raw => {
  const bytes = Uint8Array.from(raw);
  return {size: bytes.length, text: async () => Buffer.from(bytes).toString(), arrayBuffer: async () => bytes.buffer};
};
const receipt = fromBytes(Buffer.from(JSON.stringify({schema_version: 1, patch_sha256:digest})));
const stale = fromBytes(Buffer.from("changed"));
const files = {receipt: new Element(), patch: new Element()};
files.receipt.files = [receipt];
files.patch.files = [fromBytes(payload)];
const picks = ["patch","npm","followup","idea","merge"].map(job => ({dataset:{job}, checked:true, defaultChecked:true}));
const nodes = Object.fromEntries(["#scope-stop","#batch-results","#batch-summary","#run-batch","#reset-batch","#receipt-check","#receipt-result"]
  .map(id => [id, new Element()]));
Object.assign(nodes["#scope-stop"], {checked:true, defaultChecked:true});
const submit = {disabled:false};
Object.assign(nodes["#receipt-check"], {querySelector: () => submit, elements:{namedItem:name => files[name]}});
const context = vm.createContext({
  document:{querySelector: id => nodes[id], querySelectorAll: () => picks, createElement: () => new Element()},
  crypto:webcrypto,
});
vm.runInContext(script, context, {filename:"plan-drift-preview.html"});
const list = nodes["#batch-results"], summary = nodes["#batch-summary"], output = nodes["#receipt-result"];
const click = id => nodes[id].handlers.click();
const statuses = () => list.children.map(row => row.children[1].textContent);
click("#run-batch");
assert.deepEqual(statuses(), ["In scope","Blocked","Skipped","Drafted","Needs approval"]);
assert.match(summary.textContent, /5 jobs.*1 blocked.*1 skipped/);
assert.match(list.children[3].children[2].textContent, /Test whether/);
nodes["#scope-stop"].checked = false;
click("#run-batch");
assert.deepEqual(statuses(), ["In scope","In scope","In scope","Drafted","Needs approval"]);
picks[1].checked = false;
click("#run-batch");
assert.deepEqual(statuses(), ["In scope","Skipped","Drafted","Needs approval"]);
for (const pick of picks) pick.checked = false;
click("#run-batch");
assert.match(summary.textContent, /at least one/);
click("#reset-batch");
assert.deepEqual(list.children, []);
assert.ok(picks.every(pick => pick.checked) && nodes["#scope-stop"].checked);

let submits = 0;
const verify = () => nodes["#receipt-check"].handlers.submit({preventDefault: () => submits++});
await verify();
assert.match(output.textContent, /^Match\./);
files.patch.files[0] = stale;
await verify();
assert.match(output.textContent, /^Mismatch\./);
files.receipt.files[0] = fromBytes(Buffer.from("not valid JSON"));
await verify();
assert.match(output.textContent, /not valid JSON/);
files.patch.files[0] = {size: 17000000};
await verify();
assert.match(output.textContent, /16 MiB/);
assert.equal(submits, 4);
assert.equal(submit.disabled, false);

const select = (name, file) => {
  files[name].files = [file];
  files[name].handlers.change?.();
};
select("receipt", receipt);
assert.equal(output.textContent, "", "changing the receipt clears the previous result");
select("patch", fromBytes(payload));
await verify();
assert.match(output.textContent, /^Match\./);
select("patch", stale);
assert.equal(output.textContent, "", "changing the patch clears the previous result");

let finish;
const pendingText = new Promise(resolve => { finish = resolve; });
select("patch", fromBytes(payload));
select("receipt", {...receipt, text: () => pendingText});
const pending = verify();
assert.match(output.textContent, /Checking/);
select("receipt", receipt);
select("patch", stale);
assert.equal(output.textContent, "");
assert.equal(submit.disabled, false);
await verify();
assert.match(output.textContent, /^Mismatch\./);
finish(await receipt.text());
await pending;
assert.match(output.textContent, /^Mismatch\./, "a late result cannot replace the current one");
console.log("Pass: focusable native controls, valid anchors, unchanged founding checkout, isolated proposed pricing, batch states/reset, and private receipt match/mismatch/errors, and reset plus stale async results.");
