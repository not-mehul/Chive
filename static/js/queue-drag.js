// Reordering the queue by its rows' handles: drag one, or press the arrow keys.

const EDGE = 90;            // this close to the top or bottom, the page scrolls along

/** `move(id, before)` puts a row before another (null: at the end), and
 *  `step(id, by)` one place up (-1) or down (1). */
export function initQueueDrag(list, { move, step }) {
  let drag = null;          // { id, y, before, scroll }
  const rows = () => Array.from(list.querySelectorAll(".qitem"));

  function mark() {
    const all = rows();
    const target = all.find((r) => { const b = r.getBoundingClientRect(); return drag.y < b.top + b.height / 2; });
    drag.before = target ? target.dataset.id : null;
    for (const r of all) {
      r.classList.toggle("dragging", r.dataset.id === drag.id);
      r.classList.toggle("drop-before", r === target);
      r.classList.toggle("drop-after", !target && r === all[all.length - 1]);
    }
  }
  function follow() {
    const by = drag.y < EDGE ? -10 : drag.y > window.innerHeight - EDGE ? 10 : 0;
    if (by) { window.scrollBy(0, by); mark(); }
    drag.scroll = requestAnimationFrame(follow);
  }
  function stop(drop) {
    if (!drag) return;
    const { id, before, moved } = drag;
    cancelAnimationFrame(drag.scroll);
    drag = null;
    for (const r of rows()) r.classList.remove("dragging", "drop-before", "drop-after");
    if (drop && moved && before !== id) move(id, before);
  }

  list.addEventListener("pointerdown", (e) => {
    const handle = e.target.closest('[data-action="move"]');
    if (!handle || e.button !== 0) return;
    handle.setPointerCapture(e.pointerId);
    drag = { id: handle.closest(".qitem").dataset.id, y: e.clientY, before: null, moved: false };
    drag.scroll = requestAnimationFrame(follow);
  });
  list.addEventListener("pointermove", (e) => {
    if (!drag) return;
    drag.y = e.clientY;
    drag.moved = true;
    mark();
  });
  list.addEventListener("pointerup", () => stop(true));
  list.addEventListener("pointercancel", () => stop(false));
  list.addEventListener("lostpointercapture", () => stop(false));
  list.addEventListener("keydown", (e) => {
    if (e.key === "Escape") stop(false);
    const by = { ArrowUp: -1, ArrowDown: 1 }[e.key];
    const handle = by && e.target.closest('[data-action="move"]');
    if (!handle) return;
    e.preventDefault();
    step(handle.closest(".qitem").dataset.id, by);
  });
}
