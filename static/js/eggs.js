// Easter eggs 🌱 — a console hello, the Konami code, and a blooming wordmark.

import { $, toast } from "./dom.js";
import { blossomBurst } from "./garden.js";

const KONAMI = ["ArrowUp", "ArrowUp", "ArrowDown", "ArrowDown", "ArrowLeft", "ArrowRight",
  "ArrowLeft", "ArrowRight", "b", "a"];

export function initEasterEggs() {
  try {
    console.log("%c🌱 Chive %c— ar·chive everything, snip the fluff.",
      "font-weight:bold;color:#4a9c2b", "color:#75897a");
    console.log("%cpsst — try the Konami code: ↑ ↑ ↓ ↓ ← → ← → b a", "color:#b57fec;font-style:italic");
  } catch (e) { /* no console */ }

  let progress = 0;
  window.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;   // never hijack typing
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    progress = key === KONAMI[progress] ? progress + 1 : (key === KONAMI[0] ? 1 : 0);
    if (progress === KONAMI.length) {
      progress = 0;
      blossomBurst(60);
      toast("🌿 Secret garden unlocked — go on, archive something lovely.");
    }
  });

  const brand = $("#brand");
  if (!brand) return;
  let taps = 0, tapTimer = null;
  brand.addEventListener("click", () => {
    brand.classList.remove("bloom");
    void brand.offsetWidth;            // restart the animation
    brand.classList.add("bloom");
    taps++;
    clearTimeout(tapTimer);
    tapTimer = setTimeout(() => { taps = 0; }, 1200);
    if (taps >= 5) {
      taps = 0;
      blossomBurst(40);
      toast("🌱 you grew a whole chive. impressive.");
    }
  });
}
