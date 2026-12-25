import { test } from "node:test";
import assert from "node:assert/strict";

import { resumeIndex } from "../../static/js/player.js";

const it = (played_at = null, position = 0, played = false) => ({ played_at, position, played });

test("a list goes on where you stopped in it", () => {
  assert.equal(resumeIndex([it(), it()]), 0, "never played");
  assert.equal(resumeIndex([it(1, 0, true), it(9, 40), it()]), 1, "in the middle of one");
  assert.equal(resumeIndex([it(9, 30), it(2, 40), it()]), 0, "the last one you were in");
  assert.equal(resumeIndex([it(1, 0, true), it(2, 0, true), it()]), 2, "after the last one you finished");
  assert.equal(resumeIndex([it(1, 0, true), it(2, 0, true)]), 0, "all played: from the start");
});
