import { test } from "node:test";
import assert from "node:assert/strict";
import { activeFilters } from "../../static/js/format.js";
import { newlyCompleted } from "../../static/js/queue-model.js";

test("newlyCompleted finds items that finished between two queues", () => {
  const before = [{ id: "1", status: "downloading" }, { id: "2", status: "completed" }, { id: "3", status: "pending" }];
  const after = [{ id: "1", status: "completed" }, { id: "2", status: "completed" }, { id: "3", status: "failed" },
    { id: "4", status: "completed" }];
  assert.deepEqual(newlyCompleted(before, after).map((i) => i.id), ["1"]);
  assert.deepEqual(newlyCompleted(before, []), []);
});

test("activeFilters names only the filters in use", () => {
  const none = { durationMin: "", durationMax: "", viewsMin: "", viewsMax: "", dateFrom: "", dateTo: "" };
  assert.deepEqual(activeFilters(none), []);
  assert.deepEqual(activeFilters({ ...none, durationMin: "600", viewsMax: "1500", dateFrom: "2024-01-02" }), [
    { key: "durationMin", label: "At least 10:00 long" },
    { key: "viewsMax", label: "At most 1.5K views" },
    { key: "dateFrom", label: "Uploaded since 2024-01-02" },
  ]);
});
