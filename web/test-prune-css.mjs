import assert from "node:assert/strict";
import { pruneCss } from "./prune-css.mjs";

const css = `@layer reset, base;
@layer base {
  @property --x-gap { syntax: "*"; inherits: false; }
  :root, .theme { --token: 1px; }
  .used, .unused { color: red; }
  .unused:hover { color: blue; }
  .used:not(#\\#):not(.unused):hover { animation: spin 1s; }
  .used .unused { color: green; }
  :where(.unused) p { margin: 0; }
  @media (min-width: 1px) { @supports (display: grid) { .unused { color: red; } } }
  @media (min-width: 2px) { .used { color: black; } }
  @keyframes spin { from { opacity: 0; } to { opacity: 1; } }
  @keyframes idle { from { opacity: 0; } }
}`;
const out = pruneCss(css, new Set(["used"]));
const has = (text) => assert.ok(out.includes(text), text);
const lacks = (text) => assert.ok(!out.includes(text), text);
has("@layer reset, base;");
has("@property --x-gap");
has(":root");
has("--token: 1px");
lacks(".theme");
has(".used:not(#\\#):not(.unused):hover");
has(":where(.unused) p");
lacks(".unused:hover");
lacks(".used .unused");
lacks("min-width: 1px");
lacks("@supports");
has("min-width: 2px");
has("@keyframes spin");
has("from { opacity: 0; }");
lacks("@keyframes idle");
assert.equal(pruneCss(out, new Set(["used"])), out);
console.log("PASS: selectors, tokens, layers, wrappers and keyframes");
