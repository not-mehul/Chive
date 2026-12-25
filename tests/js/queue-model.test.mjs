import { test } from "node:test";
import assert from "node:assert/strict";

import {
  applyQueueEvent, isIndeterminate, itemKey, queueStats, queueSummary, queuedKeys, retryAt,
  statusText, stepTarget,
} from "../../static/js/queue-model.js";

const item = (id, status = "pending", extra = {}) => ({ id, video_id: `v-${id}`, status, ...extra });

test("snapshot replaces the queue", () => {
  const r = applyQueueEvent([item("old")], { type: "snapshot", items: [item("a"), item("b")] });
  assert.deepEqual(r.queue.map((x) => x.id), ["a", "b"]);
  assert.equal(r.redraw, "all");
});

test("a batched queued event appends once and upserts duplicates", () => {
  const q = [item("a")];
  const r = applyQueueEvent(q, { type: "queued", items: [item("b"), item("a", "paused"), item("c")] });
  assert.deepEqual(r.queue.map((x) => x.id), ["a", "b", "c"]);
  assert.equal(r.queue[0].status, "paused");
  assert.equal(q.length, 1, "input is not mutated");
});

test("legacy single-item queued event still works", () => {
  const r = applyQueueEvent([], { type: "queued", item: item("a") });
  assert.deepEqual(r.queue.map((x) => x.id), ["a"]);
});

test("progress patches one row; status changes are flagged", () => {
  const q = [item("a", "downloading", { progress: 10 }), item("b")];
  let r = applyQueueEvent(q, { type: "progress", item: item("a", "downloading", { progress: 40 }) });
  assert.equal(r.redraw, "item");
  assert.equal(r.statusChanged, false);
  assert.equal(r.queue[0].progress, 40);
  r = applyQueueEvent(r.queue, { type: "update", item: item("a", "completed") });
  assert.equal(r.statusChanged, true);
});

test("an update for an unknown item is added", () => {
  const r = applyQueueEvent([], { type: "update", item: item("z", "downloading") });
  assert.equal(r.redraw, "all");
  assert.equal(r.queue.length, 1);
});

test("cleared drops rows without a full redraw", () => {
  const q = [item("a", "completed"), item("b"), item("c", "failed")];
  let r = applyQueueEvent(q, { type: "cleared", ids: ["a", "c"] });
  assert.equal(r.redraw, "removed");
  assert.deepEqual(r.queue.map((x) => x.id), ["b"]);
  // Older servers sent no ids: fall back to every finished item.
  r = applyQueueEvent(q, { type: "cleared" });
  assert.deepEqual(r.ids, ["a", "c"]);
});

test("non-queue events change nothing", () => {
  const q = [item("a")];
  for (const p of [{ type: "settings" }, { type: "state" }, {}, null]) {
    const r = applyQueueEvent(q, p);
    assert.equal(r.queue, q);
    assert.equal(r.redraw, null);
  }
});

test("queuedKeys counts only active items", () => {
  const items = [item("a"), item("b", "downloading"), item("c", "paused"), item("d", "completed")];
  assert.deepEqual([...queuedKeys(items)], items.slice(0, 3).map(itemKey));
});

test("an id is only the same item within its source, and a podcast's within its show", () => {
  const key = (source, collection) => itemKey({ video_id: "1", source, collection });
  assert.equal(new Set([key("youtube"), key("music"), key("web"), key("podcast", "A"), key("podcast", "B")]).size, 5);
  assert.equal(key("music", "Album"), key("music", null));      // only podcasts are told apart by collection
  assert.equal(key("podcast", null), key("podcast", "Podcasts"));   // the server's name for a missing show
});

test("queueStats", () => {
  const s = queueStats([
    item("a", "downloading", { speed_bps: 100, downloaded_bytes: 300, total_bytes: 1300 }),
    item("b", "downloading", { speed_bps: 100, downloaded_bytes: 50, total_bytes: null }),
    item("c", "pending"), item("d", "paused"),
    item("e", "completed", { total_bytes: 1000 }),
    item("f", "failed"),
  ]);
  assert.equal(s.remaining, 4);
  assert.equal(s.done, 1);
  assert.equal(s.failed, 1);
  assert.equal(s.speed, 200);
  assert.equal(s.archived, 1350);
  assert.equal(s.eta, 5);               // 1000 bytes left at 200 B/s
  assert.equal(queueStats([]).eta, null);
});

test("statusText", () => {
  assert.equal(statusText(item("a")), "Queued");
  assert.equal(statusText(item("a", "downloading", { message: "Merging streams" })), "Merging streams");
  assert.equal(statusText(item("a", "completed", { message: "Saved" })), "Completed");
  assert.equal(statusText(item("a", "completed", { message: "Skipped — already in archive" })),
    "Completed · Skipped — already in archive");
  assert.equal(statusText(item("a", "failed", { message: "boom" })), "Failed · boom");
  assert.equal(statusText(item("a", "failed")), "Failed ·");
});

test("isIndeterminate", () => {
  const phases = new Set(["Merging streams"]);
  assert.equal(isIndeterminate(item("a", "downloading", { message: "Merging streams" }), phases), true);
  assert.equal(isIndeterminate(item("a", "downloading", { message: "Downloading video" }), phases), false);
  assert.equal(isIndeterminate(item("a", "completed", { message: "Merging streams" }), phases), false);
});

test("a bulk update changes the items it names, in place", () => {
  const q = [item("a", "failed"), item("b"), item("c", "failed")];
  const r = applyQueueEvent(q, { type: "updated", items: [item("c"), item("a")] });
  assert.deepEqual(r.queue.map((x) => [x.id, x.status]), [["a", "pending"], ["b", "pending"], ["c", "pending"]]);
  assert.equal(r.redraw, "all");
});

test("restored items return to their places", () => {
  const r = applyQueueEvent([item("b"), item("d")],
    { type: "restored", items: [item("a"), item("c")], order: ["a", "b", "c", "d"] });
  assert.deepEqual(r.queue.map((x) => x.id), ["a", "b", "c", "d"]);
});

test("the queue bar says what is going on and offers the one thing to do", () => {
  const say = (running, ...statuses) => {
    const { head, detail, action } = queueSummary(queueStats(statuses.map((s, ix) => item(String(ix), s))), running);
    return [head, detail, action];
  };
  assert.deepEqual(say(false), ["Nothing queued", "", null]);
  assert.deepEqual(say(false, "pending", "pending", "paused"), ["Queue stopped", "2 waiting · 1 paused", "start"]);
  assert.deepEqual(say(true, "downloading", "pending"), ["Downloading 1", "1 waiting", "hold"]);
  assert.deepEqual(say(false, "downloading", "pending"), ["Stopping after this download", "1 waiting", "start"]);
  // Start would do nothing for these: they have to be resumed.
  assert.deepEqual(say(true, "paused", "completed"), ["Paused", "1 paused", "resume"]);
  assert.deepEqual(say(true, "completed", "failed"), ["Finished with problems", "1 downloaded · 1 failed", "retry"]);
  assert.deepEqual(say(true, "completed", "cancelled"), ["All done", "1 downloaded · 1 cancelled", null]);
});

test("queue progress counts finished items and parts of the others", () => {
  assert.equal(queueStats([]).percent, 0);
  assert.equal(queueStats([item("a", "completed"), item("b", "downloading", { progress: 50 }), item("c"),
    item("d", "failed")]).percent, 63);
});

test("an order event moves the rows, and unknown ones go last", () => {
  const r = applyQueueEvent([item("a"), item("b"), item("new"), item("c")], { type: "order", order: ["c", "a", "b"] });
  assert.deepEqual(r.queue.map((x) => x.id), ["c", "a", "b", "new"]);
  assert.equal(r.redraw, "all");
});

test("moving one place skips what isn't waiting", () => {
  const q = [item("a"), item("done", "completed"), item("b", "paused"), item("c"), item("busy", "downloading")];
  assert.equal(stepTarget(q, "b", -1), "a");
  assert.equal(stepTarget(q, "a", 1), "c");
  assert.equal(stepTarget(q, "b", 1), "busy");
  assert.equal(stepTarget(q.slice(0, 4), "b", 1), null, "to the end");
  assert.equal(stepTarget(q, "a", -1), undefined);
  assert.equal(stepTarget(q, "c", 1), undefined);
});

test("waiting for the hours, or for another try, is said with the time", () => {
  const soon = Date.now() / 1000 + 600;
  const late = item("a", "pending", { message: "No connection", extra: { retry: { count: 1, at: soon } } });
  assert.match(statusText(late), /^Trying again at .+ · No connection$/);
  assert.equal(statusText({ ...late, extra: { retry: { at: 5 } } }), "Queued");
  assert.equal(retryAt({ ...late, status: "paused" }), 0);

  const one = queueSummary(queueStats([late]), true);
  assert.match(one.head, /^Trying again at/);
  assert.equal(queueSummary(queueStats([late, item("b")]), true).head, "Starting…");
  const night = queueSummary(queueStats([item("b")]), true, soon);
  assert.match(night.head, /^Waiting until/);
  assert.equal(night.action, "now");
  assert.equal(queueSummary(queueStats([item("b")]), false, soon).head, "Queue stopped");
  assert.match(queueSummary(queueStats([item("a", "downloading"), item("b")]), true, soon).detail, /^1 waiting until/);
});
