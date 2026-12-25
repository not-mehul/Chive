// The queue as data: applying server events and deriving stats. Pure — no
// DOM — so the event logic is unit-tested under Node.

import { fmtTime } from "./format.js";

const ACTIVE = new Set(["pending", "downloading", "paused"]);
const FINISHED = new Set(["completed", "failed", "cancelled"]);

/**
 * Apply one SSE payload to `queue` (an array of items). Returns the new queue
 * and what the UI must redraw:
 *   "all"      — rebuild the queue list (and grid)
 *   "item"     — patch one row (`item`); `statusChanged` if its status moved
 *   "removed"  — drop rows (`ids`)
 *   null       — nothing queue-related changed
 */
export function applyQueueEvent(queue, payload) {
  switch (payload && payload.type) {
    case "snapshot":
      return { queue: payload.items || [], redraw: "all" };
    case "queued": {
      const items = payload.items || (payload.item ? [payload.item] : []);
      if (!items.length) return { queue, redraw: null };
      const next = queue.slice();
      const index = new Map(next.map((x, ix) => [x.id, ix]));
      for (const it of items) {
        const ix = index.get(it.id);
        if (ix != null) next[ix] = it;
        else { index.set(it.id, next.length); next.push(it); }
      }
      return { queue: next, redraw: "all" };
    }
    case "update":
    case "progress": {
      const it = payload.item;
      if (!it) return { queue, redraw: null };
      const ix = queue.findIndex((x) => x.id === it.id);
      if (ix < 0) return { queue: queue.concat([it]), redraw: "all" };
      const next = queue.slice();
      const statusChanged = next[ix].status !== it.status;
      next[ix] = it;
      return { queue: next, redraw: "item", item: it, statusChanged };
    }
    case "updated": {
      const changed = new Map((payload.items || []).map((it) => [it.id, it]));
      return { queue: queue.map((x) => changed.get(x.id) || x), redraw: "all" };
    }
    case "restored": {      // an undo: back where they were
      const items = new Map([...queue, ...(payload.items || [])].map((it) => [it.id, it]));
      return { queue: inOrder(Array.from(items.values()), payload.order), redraw: "all" };
    }
    case "order":           // moved
      return { queue: inOrder(queue, payload.order), redraw: "all" };
    case "cleared": {
      const ids = payload.ids || queue.filter((x) => FINISHED.has(x.status)).map((x) => x.id);
      const gone = new Set(ids);
      return { queue: queue.filter((x) => !gone.has(x.id)), redraw: "removed", ids };
    }
    default:
      return { queue, redraw: null };
  }
}

/** `items` as `order` (their ids) has them; any it doesn't know go last. */
function inOrder(items, order) {
  const place = new Map((order || []).map((id, ix) => [id, ix]));
  const at = (it) => (place.has(it.id) ? place.get(it.id) : Infinity);
  return items.slice().sort((a, b) => (at(a) === at(b) ? 0 : at(a) - at(b)));
}

export const isWaiting = (it) => it.status === "pending" || it.status === "paused";

/** Where an item goes when it moves one place `by` -1 or 1 among those that
 *  wait: the id to put it before, null for the end, undefined if it can't. */
export function stepTarget(queue, id, by) {
  const waiting = queue.filter(isWaiting);
  const next = waiting[waiting.findIndex((it) => it.id === id) + by];
  if (!next || next.id === id) return undefined;
  if (by < 0) return next.id;
  const after = queue[queue.indexOf(next) + 1];
  return after ? after.id : null;
}

/** When an item is tried again after a network error; 0 if it isn't. */
export function retryAt(it, now = Date.now() / 1000) {
  const at = it.status === "pending" && it.extra && it.extra.retry && it.extra.retry.at;
  return at > now ? at : 0;
}

/** Keys of the items currently in the queue (pending, downloading or paused). */
export function queuedKeys(queue) {
  return new Set(queue.filter((i) => ACTIVE.has(i.status)).map(itemKey));
}

/** Items that finished between two versions of the queue. */
export function newlyCompleted(before, after) {
  const was = new Map(before.map((i) => [i.id, i.status]));
  return after.filter((i) => i.status === "completed" && ACTIVE.has(was.get(i.id)));
}

/** What makes a card or queue item the same as another (the server's rule):
 *  ids are only unique within a source, and a podcast's within its show. */
export function itemKey(v) {
  const show = v.source === "podcast" ? v.collection || "Podcasts" : "";
  return JSON.stringify([v.source, show, v.video_id]);
}

/** Headline numbers for the stats bar. */
export function queueStats(queue) {
  let speed = 0, archived = 0, remainingBytes = 0, measurable = false;
  let active = 0, waiting = 0, paused = 0, done = 0, failed = 0, cancelled = 0, partial = 0, delayed = 0, nextTry = 0;
  for (const it of queue) {
    if (it.status === "downloading") {
      active++;
      if (it.speed_bps) speed += it.speed_bps;
      if (it.downloaded_bytes) archived += it.downloaded_bytes;
      if (it.total_bytes && it.downloaded_bytes != null) {
        remainingBytes += Math.max(0, it.total_bytes - it.downloaded_bytes);
        measurable = true;
      }
      partial += (it.progress || 0) / 100;
    } else if (it.status === "pending" || it.status === "paused") {
      if (it.status === "paused") paused++;
      else waiting++;
      const at = retryAt(it);
      if (at) { delayed++; nextTry = nextTry ? Math.min(nextTry, at) : at; }
      partial += (it.progress || 0) / 100;
    } else if (it.status === "completed") {
      done++;
      if (it.total_bytes) archived += it.total_bytes;
    } else if (it.status === "cancelled") {
      cancelled++;
    } else {
      failed++;
    }
  }
  const over = done + failed + cancelled;
  return {
    remaining: active + waiting + paused, active, waiting, paused, done, failed, cancelled, speed, archived,
    delayed, nextTry,
    percent: queue.length ? Math.round((100 * (over + partial)) / queue.length) : 0,
    eta: measurable && speed > 0 ? remainingBytes / speed : null,
  };
}

/** What the queue bar says about `queueStats`, and the one thing its button
 *  does: "start", "now", "hold", "resume", "retry" or null. `opensAt` is when
 *  the hours for downloading begin, if they haven't. */
export function queueSummary(s, running, opensAt = null) {
  const list = (...parts) => parts.filter(([n]) => n).map(([n, what]) => `${n} ${what}`).join(" · ");
  const rest = [[s.paused, "paused"], [s.failed, "failed"]];
  if (s.active) {
    return { head: running ? `Downloading ${s.active}` : `Stopping after ${s.active === 1 ? "this download" : `these ${s.active}`}`,
      detail: list([s.waiting, running && opensAt ? `waiting until ${fmtTime(opensAt)}` : "waiting"], ...rest),
      action: running ? "hold" : "start" };
  }
  if (s.waiting && running && opensAt) {
    return { head: `Waiting until ${fmtTime(opensAt)}`, detail: list([s.waiting, "waiting"], ...rest), action: "now" };
  }
  if (s.waiting && running && s.delayed === s.waiting) {
    return { head: `Trying again at ${fmtTime(s.nextTry)}`, detail: list([s.waiting, "waiting"], ...rest), action: "hold" };
  }
  if (s.waiting) {
    return { head: running ? "Starting…" : "Queue stopped", detail: list([s.waiting, "waiting"], ...rest),
      action: running ? "hold" : "start" };
  }
  if (s.paused) return { head: "Paused", detail: list(...rest), action: "resume" };
  if (s.done || s.failed || s.cancelled) {
    return { head: s.failed ? "Finished with problems" : "All done",
      detail: list([s.done, "downloaded"], [s.failed, "failed"], [s.cancelled, "cancelled"]), action: s.failed ? "retry" : null };
  }
  return { head: "Nothing queued", detail: "", action: null };
}

/** The status wording on a queue row. */
export function statusText(it) {
  switch (it.status) {
    case "pending": return retryAt(it) ? `Trying again at ${fmtTime(retryAt(it))} · ${it.message || ""}` : "Queued";
    case "downloading": return it.message || "Downloading";
    case "paused": return "Paused";
    case "completed": return it.message && it.message !== "Saved" ? `Completed · ${it.message}` : "Completed";
    case "failed": return `Failed · ${it.message || ""}`.trim();
    case "cancelled": return "Cancelled";
    default: return it.status;
  }
}

/** True when a downloading item is in a phase with no meaningful percent. */
export function isIndeterminate(it, phases) {
  return it.status === "downloading" && phases.has(it.message || "");
}
