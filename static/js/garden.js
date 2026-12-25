// The chive patch on the queue bar: a stem for every download. It grows as the
// download does and flowers once the file is saved. Decoration only — the text
// beside it says the same in words.

/** The part of the queue to show, as [{ id, state, height }] with height 0–1:
 *  `max` items around the first one that isn't finished. */
export function plants(queue, max) {
  const all = queue.filter((it) => it.status !== "cancelled");
  const next = all.findIndex((it) => it.status !== "completed" && it.status !== "failed");
  const from = Math.max(0, Math.min((next < 0 ? all.length : next) - Math.floor(max / 2), all.length - max));
  return all.slice(from, from + max).map((it) => {
    const grown = Math.max(0, Math.min(100, it.progress || 0)) / 100;
    switch (it.status) {
      case "completed": return { id: it.id, state: "bloom", height: 1 };
      case "failed": return { id: it.id, state: "wilted", height: 0.5 };
      case "downloading": return { id: it.id, state: "growing", height: 0.25 + 0.75 * grown };
      default: return { id: it.id, state: "sprout", height: 0.2 + 0.8 * grown };
    }
  });
}

const SPACE = 13;               // px from one stem to the next

export function pom(cls = "pom") {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", cls);
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", "#pom");
  svg.append(use);
  return svg;
}

/** No two alike, but each always the same. */
function variety(id) {
  let n = 0;
  for (const c of String(id)) n = (n * 31 + c.charCodeAt(0)) % 997;
  return n;
}

/** Bring the patch up to date. Stems are kept, so that CSS can grow them. */
export function drawPatch(box, queue) {
  box.hidden = !queue.length;
  if (box.hidden) { box.replaceChildren(); return; }
  const width = parseFloat(getComputedStyle(box).maxWidth) || 200;
  const old = new Map(Array.from(box.children, (n) => [n.dataset.id, n]));
  const stems = plants(queue, Math.floor(width / SPACE)).map((p) => {
    let stem = old.get(p.id);
    if (!stem) {
      stem = document.createElement("i");
      stem.dataset.id = p.id;
      const v = variety(p.id);
      stem.style.setProperty("--lean", `${(v % 13) - 6}deg`);
      stem.style.setProperty("--tall", String(0.72 + (v % 5) * 0.07));
      stem.append(pom());
    }
    if (stem.className !== `stem ${p.state}`) stem.className = `stem ${p.state}`;
    stem.style.setProperty("--grown", p.height.toFixed(3));
    return stem;
  });
  // Only touch what changed: moving a node restarts its animation.
  const keep = new Set(stems);
  for (const n of Array.from(box.children)) if (!keep.has(n)) n.remove();
  stems.forEach((n, ix) => { if (box.children[ix] !== n) box.insertBefore(n, box.children[ix] || null); });
}

/** Flowers in the air, for a finished queue and other happy moments. */
export function blossomBurst(n = 28) {
  if (window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const layer = document.createElement("div");
  layer.className = "blossom-layer";
  layer.setAttribute("aria-hidden", "true");
  for (let i = 0; i < n; i++) {
    const p = pom(`blossom${i % 4 ? "" : " leaf"}`);
    const size = 12 + Math.random() * 22;
    p.style.cssText = `left:${Math.random() * 100}vw;width:${size}px;height:${size}px;`
      + `animation-delay:${Math.random() * 0.5}s;animation-duration:${2.2 + Math.random() * 1.6}s`;
    p.style.setProperty("--drift", `${(Math.random() * 2 - 1) * 140}px`);
    layer.append(p);
  }
  document.body.append(layer);
  setTimeout(() => layer.remove(), 4800);
}
