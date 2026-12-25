import assert from "node:assert/strict";
import test from "node:test";

import { plants } from "../../static/js/garden.js";

const item = (id, status, progress = 0) => ({ id, status, progress });

test("a download grows, then flowers", () => {
  const [a, b, c, d] = plants([item("a", "completed"), item("b", "downloading", 50), item("c", "pending"),
    item("x", "cancelled"), item("d", "failed", 80)], 10);
  assert.deepEqual([a.state, b.state, c.state, d.state], ["bloom", "growing", "sprout", "wilted"]);
  assert.ok(a.height > b.height && b.height > c.height && c.height > 0);
  assert.equal(plants([item("b", "downloading", 250)], 1)[0].height, 1);
});

test("a long queue shows the part around what is downloading", () => {
  const queue = Array.from({ length: 50 }, (_, i) => item(String(i), i < 20 ? "completed" : "pending"));
  const ids = (q, max) => plants(q, max).map((p) => Number(p.id));
  assert.deepEqual(ids(queue, 6), [17, 18, 19, 20, 21, 22]);
  assert.deepEqual(ids(queue.slice(0, 20), 4), [16, 17, 18, 19]);
  assert.deepEqual(ids(queue.slice(20), 3), [20, 21, 22]);
  assert.deepEqual(ids(queue.slice(0, 2), 8), [0, 1]);
});
