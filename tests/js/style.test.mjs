// The colours: every rule uses the named ones, and text can be read on what it
// is used on, in both themes.

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const css = readFileSync(new URL("../../static/style.css", import.meta.url), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
const block = (selector) => css.slice(css.indexOf("{", css.indexOf(`${selector} {`)) + 1, css.indexOf("\n}", css.indexOf(`${selector} {`)));
const names = (text) => Object.fromEntries([...text.matchAll(/--([\w-]+):\s*([^;]+);/g)].map((m) => [m[1], m[2]]));
const dark = names(block(":root"));
const light = { ...dark, ...names(block('[data-theme="light"]')) };

function luminance(hex) {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

const TEXT = {        // text: what it is used on
  "ink": ["bg", "tint", "tint-2", "hero"],
  "ink-2": ["bg", "tint", "tint-2", "hero"],
  "green-text": ["bg", "tint", "hero"],
  "bloom-text": ["bg", "tint", "bloom-soft"],
  "amber-text": ["bg", "amber-soft"],
  "red-text": ["bg", "tint", "red-soft"],
  "on-green": ["green", "green-2"],
  "on-dock": ["dock", "dock-2"],
  "on-dock-2": ["dock"],
  "bg": ["ink"],                 // messages
};
const SHAPES = { "edge": ["bg"], "green-edge": ["bg"], "bloom": ["dock"], "green": ["dock"], "red": ["dock"] };

for (const [theme, colours] of Object.entries({ dark, light })) {
  test(`${theme}: colours stand out from what they are on`, () => {
    for (const [pairs, least] of [[TEXT, 4.5], [SHAPES, 3]]) {
      for (const [fg, on] of Object.entries(pairs)) {
        for (const bg of on) {
          const ratio = contrast(colours[fg], colours[bg]);
          assert.ok(ratio >= least, `--${fg} on --${bg} is ${ratio.toFixed(2)}:1, needs ${least}:1`);
        }
      }
    }
  });
}

test("rules use the named colours, and only names that exist", () => {
  const rules = css.slice(css.indexOf("\n}", css.indexOf('[data-theme="light"]')));
  assert.deepEqual(rules.match(/#[0-9a-f]{3,8}\b(?=[^{]*;)|\b(?:rgb|hsl)a?\(/gi) || [], []);
  const elsewhere = [...css.matchAll(/--([\w-]+):/g)].map((m) => m[1]);
  const setByScripts = ["lean", "tall", "grown", "drift"];
  const unknown = [...css.matchAll(/var\(--([\w-]+)/g)].map((m) => m[1])
    .filter((n) => !elsewhere.includes(n) && !setByScripts.includes(n));
  assert.deepEqual(unknown, []);
});
