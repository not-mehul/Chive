// The page's state under awkward timing: late answers, failures, items that
// change while you look at them. The real page in a real browser, with the
// server's answers and events played by the test.
//
//   npm run test:e2e

import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import assert from "node:assert/strict";
import { chromium } from "playwright";

const ROOT = process.env.CHIVE_ROOT || new URL("../../", import.meta.url).pathname;
const PYTHON = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");
const PORT = 8900 + Math.floor(Math.random() * 80);
const BASE = `http://127.0.0.1:${PORT}`;
const sandbox = mkdtempSync(join(tmpdir(), "chive-ui-"));
const server = spawn(PYTHON, ["server.py"], { cwd: ROOT, stdio: "ignore", env: { ...process.env,
  CHIVE_PORT: String(PORT), CHIVE_STATE_DIR: join(sandbox, "state"), CHIVE_DOWNLOAD_DIR: join(sandbox, "dl") } });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
/** Wait until `check` holds: for things that happen outside the page. */
async function until(check, what) {
  for (let i = 0; i < 100; i++) { if (await check()) return; await sleep(50); }
  throw new Error(`gave up waiting for ${what}`);
}
/** A promise the test opens by hand, to hold an answer back. */
function gate() {
  let open;
  const opened = new Promise((r) => { open = r; });
  return { opened, open };
}
const video = (id, extra = {}) => ({ video_id: id, url: `https://site/${id}`, title: `Video ${id}`, duration: 60, ...extra });
const queued = (id, status, extra = {}) => ({ id: `q-${id}`, video_id: id, source: "youtube", title: `Video ${id}`,
  status, quality: "1080p", progress: 0, extra: {}, ...extra });
const listing = (videos, extra = {}) => ({ videos, page: 1, count: videos.length, page_entries: 50, page_size: 50,
  filtered: false, resolved_url: "https://site/chan", ...extra });

/** A page whose events come from `emit`, and whose API answers from `on`. */
async function open(browser) {
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 } });
  page.setDefaultTimeout(4000);
  await page.addInitScript(() => {
    window.EventSource = class {
      static OPEN = 1;
      constructor() { this.readyState = 1; window.emit = (p) => this.onmessage({ data: JSON.stringify(p) }); }
    };
  });
  page.on("dialog", (d) => d.accept());
  const requests = [];
  /** Answer `path` with what `reply(body, url)` returns; `status` other than 200 makes it an error. */
  const on = (path, reply) => page.route((url) => url.pathname === path, async (route) => {
    const body = route.request().postDataJSON();
    requests.push({ path, ...body });
    const { status = 200, ...json } = await reply(body, new URL(route.request().url()));
    await route.fulfill({ status, json }).catch(() => {});      // the page may have given up on it
  });
  const emit = (payload) => page.evaluate((p) => window.emit(p), payload);
  await on("/api/queue/add", (b) => ({ count: b.videos.length }));
  await on("/api/queue/remove", ({ ids, id }) => ({ ok: true, removed: ids ? ids.length : 1, undo: "token" }));
  await page.goto(BASE);
  await page.waitForFunction(() => window.emit);
  const fetchSource = async (text) => { await page.fill("#channel-url", text); await page.press("#channel-url", "Enter"); };
  const focused = () => page.evaluate(() => {
    const e = document.activeElement;
    const at = e.closest("[data-id], [data-path]");
    return `${at ? at.dataset.path || at.dataset.id.replace(/.*"(\w+)"\]$/, "$1") : e.id}:${e.dataset.action || e.title || e.getAttribute("role") || ""}`;
  });
  return { page, on, emit, requests, fetchSource, focused, text: (sel) => page.locator(sel).first().innerText() };
}

const tests = {
  async "an answer that arrives after switching mode is ignored"({ page, on, fetchSource, requests }) {
    const answer = gate();
    await on("/api/scrape", async () => { await answer.opened; return listing([video("a")]); });
    await fetchSource("@chan");
    await until(() => requests.length, "the lookup");
    await page.click('#mode-seg button[data-mode="podcast"]');
    answer.open();
    await sleep(500);
    assert.equal(await page.locator(".video-card").count(), 0);
    assert.ok(await page.locator("#grid-section").isHidden());
    assert.equal(await page.locator("#scrape-btn").getAttribute("aria-busy"), "false");
  },

  async "Enter on another channel replaces a lookup that is still running"({ page, on, fetchSource, requests }) {
    const slow = gate();
    await on("/api/scrape", async ({ url }) => { if (url === "@slow") await slow.opened; return listing([video(url.slice(1))]); });
    await fetchSource("@slow");
    await until(() => requests.length, "the first lookup");
    await fetchSource("@other");
    await page.waitForSelector('.video-card:has-text("Video other")');
    slow.open();
    await sleep(300);
    assert.match(await page.locator(".video-card").innerText(), /Video other/);
  },

  async "the title filter shows the results for what was typed last"({ page, on, fetchSource, requests }) {
    const slow = gate();
    await on("/api/scrape", async ({ query }) => {
      if (query === "slow") await slow.opened;
      return listing([video(query || "all")], { filtered: !!query, total: 1, total_pages: 1 });
    });
    await fetchSource("@chan");
    await page.waitForSelector(".video-card");
    await page.fill("#grid-filter", "slow");
    await until(() => requests.some((q) => q.query === "slow"), "the first lookup");
    await page.fill("#grid-filter", "fast");
    await page.waitForSelector('.video-card:has-text("Video fast")');
    slow.open();
    await sleep(500);
    assert.match(await page.locator(".video-card").innerText(), /Video fast/);
  },

  async "a finished video becomes In library, and is free again once deleted"({ page, on, emit, fetchSource }) {
    await on("/api/scrape", () => listing([video("a"), video("b")]));
    await fetchSource("@chan");
    await page.click(".video-card");
    await emit({ type: "queued", items: [queued("a", "pending")] });
    await emit({ type: "update", item: queued("a", "downloading") });
    await emit({ type: "update", item: queued("a", "completed") });
    const card = page.locator(".video-card").first();
    assert.match(await card.innerText(), /in library/i);
    assert.doesNotMatch(await card.innerText(), /queued/);
    await card.locator(".card-title").click();
    await emit({ type: "library", gone: { source: "youtube", collection: null, video_id: "a" } });
    assert.equal(await card.getAttribute("role"), "button");
    assert.doesNotMatch(await card.innerText(), /in library/i);
  },

  async "a card's text and label follow the queue"({ page, on, emit, fetchSource }) {
    await on("/api/scrape", () => listing([video("a")]));
    await fetchSource("@chan");
    const card = page.locator(".video-card");
    await card.click();
    await emit({ type: "queued", items: [queued("a", "pending")] });
    assert.match(await card.getAttribute("aria-label"), /^Queued: /);
    assert.match(await card.innerText(), /queued/);
    await card.click();
    await emit({ type: "cleared", ids: ["q-a"] });
    assert.match(await card.getAttribute("aria-label"), /^Queue /);
    assert.doesNotMatch(await card.innerText(), /queued/);
  },

  async "a card doesn't stay queued when the server refuses"({ page, on, fetchSource }) {
    await on("/api/scrape", () => listing([video("a")]));
    await on("/api/queue/add", () => ({ status: 500, error: "no" }));
    await fetchSource("@chan");
    await page.click(".video-card");
    await page.waitForSelector(".toast.error");
    assert.equal(await page.locator(".video-card.selected").count(), 0);
  },

  async "the keyboard focus survives queueing, pausing, removing and starting"({ page, on, emit, fetchSource, focused }) {
    await on("/api/scrape", () => listing([video("a"), video("b"), video("c")]));
    await fetchSource("@chan");
    await page.waitForSelector(".video-card");
    await page.locator(".video-card").nth(1).focus();
    await page.keyboard.press("Enter");
    await emit({ type: "queued", items: ["a", "b", "c"].map((id) => queued(id, "pending")) });
    assert.equal(await focused(), "b:button");
    await page.locator('.qitem[data-id="q-b"] button[data-action="pause"]').focus();
    await emit({ type: "update", item: queued("b", "paused") });
    assert.equal(await focused(), "q-b:resume");
    await emit({ type: "queued", items: [queued("d", "pending")] });
    assert.equal(await focused(), "q-b:resume");
    await page.locator('.qitem[data-id="q-b"] button[data-action="remove"]').focus();
    await emit({ type: "cleared", ids: ["q-b"] });
    assert.equal(await focused(), "q-c:remove");
    await page.locator("#q-start").focus();
    await emit({ type: "state", running: true });
    assert.match(await focused(), /^q-pause:/);
  },

  async "filters in use are shown, removable, and don't follow you to the next channel"({ page, on, fetchSource, requests }) {
    await on("/api/scrape", () => listing([video("a")]));
    await fetchSource("@one");
    await page.waitForSelector(".video-card");
    await page.selectOption("#sort-select", "oldest");
    await page.click("#toggle-filters");
    await page.fill("#f-dur-min", "10");                    // minutes
    await page.fill("#f-views-min", "1000");
    await page.click("#apply-filters");
    await page.click("#toggle-filters");
    assert.equal(await page.locator("#active-filters button").count(), 2);
    await page.click('#active-filters button:has-text("views")');
    await page.waitForFunction(() => document.querySelectorAll("#active-filters button").length === 1);
    const lookups = () => requests.filter((q) => q.path === "/api/scrape");
    await until(() => lookups().length === 4, "the filtered lookup");
    const last = lookups().at(-1);
    assert.deepEqual([last.sort, last.duration_min, last.views_min], ["oldest", "600", undefined]);
    await fetchSource("@two");
    await until(() => lookups().length === 5, "the next channel's lookup");
    const next = lookups().at(-1);
    assert.deepEqual([next.url, next.sort, next.duration_min], ["@two", "newest", undefined]);
    assert.equal(await page.locator("#sort-select").inputValue(), "newest");
    assert.ok(await page.locator("#active-filters").isHidden());
  },

  async "a quick second change keeps the first one"({ page, on, fetchSource, requests }) {
    const sorted = gate();
    await on("/api/scrape", async ({ sort }) => { if (sort !== "newest") await sorted.opened; return listing([video("a")]); });
    await fetchSource("@chan");
    await page.waitForSelector(".video-card");
    await page.selectOption("#sort-select", "longest");
    await page.click('label[for="ignore-shorts"]');
    await until(() => requests.length === 3, "both changes to be asked for");
    sorted.open();
    const last = requests.at(-1);
    assert.deepEqual([last.sort, last.ignore_shorts], ["longest", false]);
  },

  async "the page number only moves when the next page loads"({ page, on, fetchSource, requests }) {
    let fail = true;
    await on("/api/scrape", ({ page: n }) => (n > 1 && fail ? { status: 502, error: "no" } : listing([video(`p${n}`)], { page: n })));
    await fetchSource("@chan");
    await page.waitForSelector(".video-card");
    await page.click("#next-page");
    await page.waitForSelector(".toast.error");
    assert.equal(await page.locator("#meta-page").innerText(), "1");
    fail = false;
    await page.click("#next-page");
    await page.waitForFunction(() => document.querySelector("#meta-page").textContent === "2");
    assert.equal(requests.filter((r) => r.path === "/api/scrape").at(-1).page, 2);
  },

  async "a list that was cut short says so and offers the rest"({ page, on, fetchSource }) {
    await on("/api/web/resolve", ({ more }) => ({ kind: "playlist", title: "Mix", capped: !more, can_list_more: !more,
      videos: Array.from({ length: more ? 120 : 60 }, (_, i) => video(`w${i}`)) }));
    await page.click('#mode-seg button[data-mode="web"]');
    await fetchSource("https://site/list");
    await page.waitForSelector(".video-card");
    assert.match(await page.locator("#filter-count").innerText(), /First 60/);
    await page.click("#next-page");
    await page.click("#list-more");
    await page.waitForFunction(() => document.querySelector("#meta-page").textContent === "2 / 3");
    assert.ok(await page.locator("#list-more").isHidden());
  },

  async "an ffmpeg that doesn't start is reported as such, not as missing"({ page, on }) {
    await on("/api/health", () => ({ yt_dlp: true, yt_dlp_source: "module", ffmpeg: false, ffprobe: false,
      ffmpeg_problem: "/x/ffmpeg doesn't start: no libavutil" }));
    await page.reload();
    await page.waitForSelector("#tools-banner:not([hidden])");
    const said = await page.locator("#tools-banner").innerText();
    assert.match(said, /x\/ffmpeg doesn't start: no libavutil/);
    assert.doesNotMatch(said, /Missing/);
  },

  async "deleting in the Library keeps your place, focus and the count"({ page, on, focused }) {
    let files = Array.from({ length: 150 }, (_, i) => ({ path: `f${i}`, title: `File ${i}`, size: 1, kind: "audio", source: "other" }));
    await on("/api/library", (_, url) => {
      const [offset, limit] = ["offset", "limit"].map((k) => Number(url.searchParams.get(k) || 0));
      return { items: files.slice(offset, offset + limit), total: files.length, counts: { other: files.length }, total_size: 1 };
    });
    await on("/api/library/delete", ({ path }) => { files = files.filter((f) => f.path !== path); return { removed: [path] }; });
    await page.click("#tab-library");
    await page.waitForSelector(".lib-card");
    await page.click("#lib-more");
    await page.waitForFunction(() => document.querySelectorAll(".lib-card").length === 120);
    await page.click('.lib-card[data-path="f100"] .lib-action.danger');
    await page.waitForSelector('.lib-card[data-path="f100"]', { state: "detached" });
    await page.waitForFunction(() => document.activeElement.closest(".lib-card"));
    assert.equal(await page.locator(".lib-card").count(), 120);
    assert.equal(await page.locator("#library-count").innerText(), "149");
    assert.equal(await focused(), "f101:Delete from disk");
  },

  async "the queue bar is in view everywhere, and says and does what the queue needs"({ page, on, emit, requests, text }) {
    for (const path of ["start", "pause", "resume-all", "retry-failed"]) await on(`/api/queue/${path}`, () => ({ changed: 1 }));
    const inView = () => page.evaluate(() => {
      const r = document.querySelector(".queue-bar-in").getBoundingClientRect();
      return r.top >= 0 && r.bottom <= innerHeight + 1 && document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2).closest("#queue-bar") !== null;
    });
    assert.match(await text("#qb-status"), /Nothing queued/);
    assert.ok(await page.locator("#qb-go").isHidden());
    await emit({ type: "queued", items: Array.from({ length: 30 }, (_, i) => queued(`n${i}`, "pending")) });
    assert.ok(await inView(), "in view with a long page");
    assert.match(await text("#qb-status"), /Queue stopped\s+30 waiting/);
    assert.match(await text("#q-note"), /press Start/);
    await page.click("#tab-library");
    assert.ok(await inView(), "in view in the library");
    const press = async (label, path) => {
      assert.equal((await text("#qb-go")).toLowerCase(), label);
      await page.click("#qb-go");
      await until(() => requests.at(-1).path === path, path);
    };
    await press("start", "/api/queue/start");
    await emit({ type: "state", running: true });
    assert.ok(await page.locator("#q-note").isHidden());
    await emit({ type: "update", item: queued("n0", "downloading", { progress: 50 }) });
    assert.match(await text("#qb-status"), /Downloading 1\s+29 waiting/);
    await press("hold", "/api/queue/pause");
    await emit({ type: "snapshot", running: true, items: [queued("a", "paused"), queued("b", "completed")] });
    assert.equal(await page.locator("#qb-progress").getAttribute("aria-valuenow"), "50");
    await press("resume all", "/api/queue/resume-all");
    await emit({ type: "snapshot", running: true, items: [queued("a", "failed")] });
    await press("retry failed", "/api/queue/retry-failed");
    await page.click("#qb-show");
    assert.ok(await page.locator("#view-archive").isVisible());
    assert.equal(await page.evaluate(() => document.activeElement.id), "q-title");
  },

  async "retrying while the queue is stopped says so and offers Start"({ page, on, emit, requests }) {
    await on("/api/queue/retry", () => ({ ok: true }));
    await on("/api/queue/start", () => ({ running: true }));
    await emit({ type: "queued", items: [queued("a", "failed")] });
    await page.click('.qitem button[data-action="retry"]');
    await page.waitForSelector('.toast:has-text("The queue is stopped")');
    await page.click(".toast-action");
    await until(() => requests.at(-1).path === "/api/queue/start", "Start");
    await emit({ type: "state", running: true });
    assert.equal(await page.locator(".toast").count(), 0);
    await page.click('.qitem button[data-action="retry"]');
    await until(() => requests.filter((r) => r.path === "/api/queue/retry").length === 2, "the second retry");
    await sleep(300);
    assert.equal(await page.locator(".toast").count(), 0, "nothing to explain while it runs");
  },

  async "Unqueue all is one request, and can be undone"({ page, on, emit, fetchSource, requests, text }) {
    await on("/api/scrape", () => listing([video("a"), video("b"), video("c")]));
    await on("/api/queue/undo", () => ({ restored: 3 }));
    await fetchSource("@chan");
    await page.waitForSelector(".video-card");
    await emit({ type: "queued", items: ["a", "b", "c"].map((id) => queued(id, "pending")) });
    assert.equal(await text("#meta-queued"), "3");
    await page.click("#clear-selection");
    await page.waitForSelector(".toast-action");
    assert.deepEqual(requests.filter((r) => r.path === "/api/queue/remove").map((r) => r.ids), [["q-a", "q-b", "q-c"]]);
    await emit({ type: "cleared", ids: ["q-a", "q-b", "q-c"] });
    assert.equal(await text("#meta-queued"), "0");
    await page.click(".toast-action");
    await until(() => requests.at(-1).path === "/api/queue/undo", "the undo");
    assert.equal(requests.at(-1).undo, "token");
    await emit({ type: "restored", items: ["a", "b", "c"].map((id) => queued(id, "pending")), order: ["q-a", "q-b", "q-c"] });
    assert.equal(await text("#meta-queued"), "3");
  },

  async "ticked rows are removed together, and stay ticked while the queue moves"({ page, emit, requests, focused, text }) {
    await emit({ type: "queued", items: ["a", "b", "c"].map((id) => queued(id, "pending")) });
    assert.ok(await page.locator("#q-remove-picked").isHidden());
    await page.locator('.qitem[data-id="q-a"] input').focus();
    await page.keyboard.press("Space");
    await page.click('.qitem[data-id="q-c"] .qpick');
    assert.equal(await text("#q-picked"), "2 selected");
    await page.locator('.qitem[data-id="q-a"] input').focus();
    await emit({ type: "update", item: queued("a", "downloading") });
    assert.equal(await focused(), "q-a:pick");
    assert.ok(await page.locator('.qitem[data-id="q-a"] input').isChecked());
    await page.locator("#q-remove-picked").focus();
    await page.keyboard.press("Enter");
    await until(() => requests.some((r) => r.path === "/api/queue/remove"), "the removal");
    assert.deepEqual(requests.at(-1).ids, ["q-a", "q-c"]);
    await emit({ type: "cleared", ids: ["q-a", "q-c"] });
    assert.ok(await page.locator("#q-remove-picked").isHidden());
    assert.equal(await page.evaluate(() => document.activeElement.id), "q-all", "focus stays with the queue's actions");
    await page.click('label[for="q-all"]');
    assert.ok(await page.locator('.qitem[data-id="q-b"] input').isChecked());
  },

  async "a download is a stem on the queue bar, which flowers when it is saved"({ page, emit }) {
    const stems = () => page.locator("#patch .stem").evaluateAll((all) => all.map((n) => n.className.replace("stem ", "")));
    const height = (n) => page.locator("#patch .stem").nth(n).evaluate((e) => Number(e.style.getPropertyValue("--grown")));
    assert.ok(await page.locator("#patch").isHidden());
    await emit({ type: "queued", items: [queued("a", "downloading"), queued("b", "pending")] });
    assert.deepEqual(await stems(), ["growing", "sprout"]);
    const before = await height(0);
    await emit({ type: "progress", item: { ...queued("a", "downloading"), progress: 80 } });
    assert.ok(await height(0) > before);
    await emit({ type: "update", item: queued("a", "completed") });
    assert.deepEqual(await stems(), ["bloom", "sprout"]);
    assert.equal(await page.locator(".blossom-layer").count(), 0);      // not before the last one
    await emit({ type: "update", item: queued("b", "completed") });
    assert.equal(await page.locator(".blossom-layer").count(), 1);
    await emit({ type: "cleared", ids: ["q-a", "q-b"] });
    assert.ok(await page.locator("#patch").isHidden());
  },

  async "a log that can't be fetched says what to check, and appears once it can"({ page, on, emit, text }) {
    let reachable = false;
    await page.route((url) => url.pathname === "/api/queue/output", (route) => (reachable
      ? route.fulfill({ json: { lines: ["hello"], available: true, status: "completed" } }) : route.abort()));
    await emit({ type: "queued", items: [queued("a", "failed")] });
    await page.click('.qitem [data-action="log"]');
    await until(async () => /Chive didn't answer/.test(await text("#log-modal-body")), "the explanation");
    assert.match(await text("#log-modal-body"), /still running.*ad blocker/s);
    reachable = true;
    await until(async () => await text("#log-modal-body") === "hello", "the log");
  },

  async "messages stack, and the same one isn't shown twice"({ page, emit }) {
    for (const message of ["one", "two", "two", "three"]) await emit({ type: "notice", message });
    assert.deepEqual(await page.locator(".toast").allInnerTexts(), ["one", "two", "three"]);
    for (const message of ["four", "five"]) await emit({ type: "notice", message });
    assert.deepEqual(await page.locator(".toast").allInnerTexts(), ["two", "three", "four", "five"]);
  },

  async "the quality beside Fetch is the one used, and matches Settings"({ page, on, fetchSource, requests, text }) {
    await on("/api/settings", () => ({}));
    await on("/api/scrape", () => listing([video("a")]));
    await page.selectOption("#quick-quality", "720p");
    await fetchSource("@chan");
    await page.click(".video-card");
    await until(() => requests.some((r) => r.path === "/api/queue/add"), "the video to be queued");
    assert.equal(requests.find((r) => r.path === "/api/queue/add").quality, "720p");
    await page.click("#settings-btn");
    assert.match(await text("#quality-seg button.active"), /720/);
    await page.locator("#quality-seg button").first().click();
    await page.keyboard.press("Escape");
    assert.notEqual(await page.locator("#quick-quality").inputValue(), "720p");
    await page.click('#mode-seg button[data-mode="music"]');
    await page.selectOption("#quick-quality", "m4a");
    await until(() => requests.some((r) => r.music_format === "m4a"), "the music format to be saved");
    await page.click('#mode-seg button[data-mode="podcast"]');
    assert.ok(await page.locator("#quick-quality").isHidden(), "podcasts keep their own format");
  },

  async "Settings shows one section at a time and opens at the one you need"({ page, on, text }) {
    await on("/api/settings", () => ({}));
    const shown = () => page.locator(".settings-group:visible").evaluateAll((all) => all.map((n) => n.id));
    await page.click("#quick-sb");
    assert.deepEqual(await shown(), ["set-sponsorblock"]);
    assert.equal(await page.evaluate(() => document.activeElement.id), "set-tab-sponsorblock");
    await page.click('#sb-mode-seg button[data-mode="mark"]');
    await page.locator("#set-tab-sponsorblock").focus();
    await page.keyboard.press("ArrowUp");
    assert.deepEqual(await shown(), ["set-downloads"]);
    for (let i = 0; i < 30; i++) {
      await page.keyboard.press("Tab");
      assert.ok(await page.evaluate(() => document.querySelector("#settings-modal").contains(document.activeElement)));
    }
    await page.keyboard.press("Escape");
    assert.match(await text("#quick-sb"), /marks 2 kinds/);
    await page.click("#settings-btn");
    assert.deepEqual(await shown(), ["set-downloads"], "opens where it was left");
  },

  async "the page controls below the grid work and go up to the new page"({ page, on, fetchSource }) {
    await on("/api/scrape", ({ page: n }) => listing(Array.from({ length: 50 }, (_, i) => video(`p${n}-${i}`)),
      { page: n, page_entries: n > 1 ? 10 : 50 }));
    await fetchSource("@chan");
    await page.waitForSelector(".video-card");
    await page.click('#grid-section [data-page="next"]');
    await page.waitForFunction(() => document.querySelector("#meta-page").textContent === "2");
    assert.equal(await page.locator('#grid-section [data-page="number"]').innerText(), "2");
    await page.waitForFunction(() => {
      const top = document.querySelector("#channel-meta").getBoundingClientRect().top;
      return top >= 0 && top < innerHeight / 2;
    });
    assert.equal(await page.evaluate(() => document.activeElement.id), "prev-page", "Next is off on the last page");
  },

  async "a length preset filters at once, and again to clear it"({ page, on, fetchSource, requests }) {
    await on("/api/scrape", () => listing([video("a")]));
    await fetchSource("@chan");
    await page.waitForSelector(".video-card");
    await page.click("#toggle-filters");
    await page.click('#length-presets button:has-text("10–30 min")');
    await until(() => requests.length === 2, "the filtered lookup");
    assert.deepEqual([requests[1].duration_min, requests[1].duration_max], ["600", "1800"]);
    assert.deepEqual([await page.locator("#f-dur-min").inputValue(), await page.locator("#f-dur-max").inputValue()], ["10", "30"]);
    await page.click('#length-presets button[aria-pressed="true"]');
    await until(() => requests.length === 3, "the lookup without it");
    assert.equal(requests[2].duration_min, undefined);
  },

  async "a channel can be followed with the choices beside it, and checked"({ page, on, fetchSource, requests, text }) {
    const url = "https://site/chan";
    let follows = [];
    await on("/api/scrape", () => listing([video("a")], { resolved_url: url }));
    await on("/api/youtube/follow", (b) => { follows = [{ url: b.url, name: "The Channel", quality: b.quality, shorts: b.shorts }]; return { follows }; });
    await on("/api/youtube/unfollow", () => ({ follows: [] }));
    await on("/api/youtube/sync", () => ({ added: 2, errors: { "Other": "gone" } }));
    assert.ok(await page.locator("#sync-all").isHidden(), "nothing to check yet");
    await fetchSource("@chan");
    await page.selectOption("#quick-quality", "720p");
    await page.click('#follow-btn:has-text("Follow")');
    await page.waitForSelector('.follow-chip:has-text("The Channel")');
    assert.deepEqual(requests.at(-1), { path: "/api/youtube/follow", url, shorts: false, quality: "720p" });
    assert.equal((await text("#follow-btn")).toLowerCase(), "following ✓");
    await page.click("#sync-all");
    await page.waitForSelector('.toast:has-text("Queued 2 new videos")');
    await page.waitForSelector('.toast.error:has-text("Other")');
    await page.click('#mode-seg button[data-mode="music"]');
    assert.ok(await page.locator("#follow-strip").isHidden());
    await page.click('#mode-seg button[data-mode="youtube"]');
    await page.click(".follow-open");
    await page.waitForSelector(".video-card");
    await page.click("#follow-btn");
    await page.waitForSelector(".follow-chip", { state: "detached" });
  },

  async "queue rows can be dragged, moved with the keyboard, and put next"({ page, on, emit, requests, focused, text }) {
    let order = ["q-a", "q-b", "q-c", "q-d"];
    await on("/api/queue/move", ({ ids, before, next }) => {
      const rest = order.filter((i) => !ids.includes(i));
      const at = next ? 0 : before === null ? rest.length : rest.indexOf(before);
      order = [...rest.slice(0, at), ...order.filter((i) => ids.includes(i)), ...rest.slice(at)];
      return { moved: ids.length, order };
    });
    await emit({ type: "snapshot", running: false, items: ["a", "b", "c", "d"].map((i) => queued(i, "pending")) });
    const shown = () => page.locator("#queue-list .qitem").evaluateAll((rows) => rows.map((r) => r.dataset.id.slice(2)).join(""));
    const grip = (id) => page.locator(`.qitem[data-id="q-${id}"] [data-action="move"]`);
    await grip("a").scrollIntoViewIfNeeded();
    const from = await grip("a").boundingBox();
    const to = await page.locator('.qitem[data-id="q-c"]').boundingBox();
    await page.mouse.move(from.x + 5, from.y + 5);
    await page.mouse.down();
    await page.mouse.move(from.x + 5, to.y + to.height - 8, { steps: 6 });
    assert.equal(await page.locator(".drop-before").getAttribute("data-id"), "q-d");
    await page.mouse.up();
    await until(async () => (await shown()) === "bcad", "the dragged row to land");
    assert.equal(await page.locator(".dragging, .drop-before, .drop-after").count(), 0);
    assert.deepEqual(requests.at(-1), { path: "/api/queue/move", ids: ["q-a"], before: "q-d" });

    await grip("d").focus();
    await page.keyboard.press("ArrowUp");       // twice, faster than the answers
    await page.keyboard.press("ArrowUp");
    await until(async () => (await shown()) === "bdca", "the row to go up two places");
    assert.equal(await focused(), "q-d:move");
    assert.equal(await text("#q-said"), "Now 2 of 4 waiting.");
    await page.click('.qitem[data-id="q-a"] [data-action="next"]');
    await until(async () => (await shown()) === "abdc", "the row to go first");
    // A click on the handle is not a move, and Escape gives up a drag.
    const before = requests.length;
    await grip("b").click();
    await page.mouse.down();
    await page.mouse.move(from.x + 5, 100, { steps: 3 });
    await page.keyboard.press("Escape");
    await page.mouse.up();
    assert.equal(requests.length, before);
  },

  async "one item, or several, can be given their own options"({ page, on, emit, requests, focused }) {
    await on("/api/queue/options", ({ ids }) => ({ changed: ids.length }));
    const a = queued("a", "pending", { sponsorblock: ["sponsor"], sponsorblock_mode: "remove" });
    const b = queued("b", "failed", { quality: "4k", sponsorblock: [] });
    await emit({ type: "snapshot", running: false, items: [a, b, queued("c", "completed"), queued("p", "pending", { source: "podcast" })] });
    assert.equal(await page.locator('[data-action="options"]').count(), 2, "not when done, nor for podcasts");
    await page.click('.qitem[data-id="q-a"] [data-action="options"]');
    assert.equal(await page.inputValue("#opt-quality"), "1080p");
    assert.ok(await page.locator("#opt-sb-sponsor").isChecked());
    await page.selectOption("#opt-quality", "720p");
    await page.selectOption("#opt-subs", "on");
    await page.selectOption("#opt-sb", "off");
    assert.ok(await page.locator("#opt-sb-list").isHidden());
    await page.click('#options-form [type="submit"]');
    await page.waitForSelector("#options-modal", { state: "hidden" });
    assert.deepEqual(requests.at(-1), { path: "/api/queue/options", ids: ["q-a"], quality: "720p", subtitles: true, sponsorblock: [] });
    await emit({ type: "update", item: { ...a, quality: "720p", sponsorblock: [], extra: { subtitles: true } } });
    assert.match(await page.locator('.qitem[data-id="q-a"]').innerText(), /720p[\s\S]*Subtitles/i);
    assert.equal(await focused(), "q-a:options", "back where you were, though the row was rebuilt");

    // Several that differ: what you don't touch stays as it is.
    await page.click('label[for="q-all"]');
    await page.click("#q-options-picked");
    assert.equal(await page.inputValue("#opt-quality"), "");
    await page.selectOption("#opt-subs", "off");
    await page.click('#options-form [type="submit"]');
    await page.waitForSelector("#options-modal", { state: "hidden" });
    assert.deepEqual(requests.at(-1), { path: "/api/queue/options", ids: ["q-a", "q-b"], subtitles: false, sponsorblock: [] });
  },

  async "waiting for the download hours is said, and can be skipped"({ page, on, emit, requests, text }) {
    await on("/api/queue/start", () => ({ running: true }));
    await on("/api/settings", () => ({}));
    const opens = Date.now() / 1000 + 3600;
    await emit({ type: "snapshot", running: true, opens_at: opens, items: [queued("a", "pending")] });
    assert.match(await text("#qb-head"), /^Waiting until/);
    assert.match(await text("#q-note"), /^Downloads start at/);
    await page.click('#qb-go:has-text("Download now")');
    assert.deepEqual(requests.at(-1), { path: "/api/queue/start", now: true });
    await emit({ type: "state", running: true, opens_at: null });
    assert.equal(await text("#qb-head"), "Starting…");
    assert.ok(await page.locator("#q-note").isHidden());
    // Tried again later: said on the row, with a way to do it now.
    await emit({ type: "update", item: queued("a", "pending", { message: "No connection", extra: { retry: { count: 1, at: opens } } }) });
    assert.match(await text('.qitem[data-id="q-a"] .status-verb'), /^Trying again at .* No connection/);
    await page.locator('.qitem[data-id="q-a"] [data-action="retry"][title="Try now"]').waitFor();

    await page.click("#settings-btn");
    await page.fill("#hours-from", "22:30");
    await page.click('label[for="hours-limited"]');
    await until(() => requests.some((r) => r.hours_limited), "the hours to be saved");
    assert.deepEqual(requests.at(-1), { path: "/api/settings", hours_limited: true, hours_from: "22:30", hours_to: "07:00" });
  },

  async "an album is played through, going on where you stopped"({ page, on, requests, focused, text }) {
    // Half a second of silence, long enough to play and to end.
    const wav = Buffer.alloc(44 + 4000);
    wav.write("RIFF", 0); wav.writeUInt32LE(4036, 4); wav.write("WAVEfmt ", 8);
    for (const [at, n] of [[16, 16], [24, 8000], [28, 8000], [40, 4000]]) wav.writeUInt32LE(n, at);
    for (const [at, n] of [[20, 1], [22, 1], [32, 1], [34, 8]]) wav.writeUInt16LE(n, at);
    wav.write("data", 36); wav.fill(128, 44);
    await page.route((u) => u.pathname === "/api/library/file", (r) => {
      const from = Number((/bytes=(\d+)/.exec(r.request().headers().range) || [0, 0])[1]);      // needed to seek
      return r.fulfill({ status: 206, contentType: "audio/wav", body: wav.subarray(from),
        headers: { "Accept-Ranges": "bytes", "Content-Range": `bytes ${from}-${wav.length - 1}/${wav.length}` } });
    });
    const track = (n, x = {}) => ({ path: `Music/B/A/${n}.mp3`, title: `Track ${n}`, track: n, size: 1, duration: 100, kind: "audio",
      source: "music", collection: "A", artist: "B", position: 0, played: false, played_at: null, ...x });
    const tracks = [track(1, { played: true, played_at: 5 }), track(2), track(3, { position: 0.3 })];
    const counts = { music: 3 };
    await on("/api/library", (_, u) => (u.searchParams.has("folder") ? { items: tracks, total: 3, counts, total_size: 3 }
      : { items: [], total: 0, counts, total_size: 3 }));
    await on("/api/library/groups", () => ({ groups: [{ folder: "Music/B/A", name: "The A", artist: "B", source: "music", kind: "audio",
      count: 3, size: 3 }], total: 1, counts, total_size: 3 }));
    await on("/api/library/position", ({ path }) => ({ position: path.endsWith("3.mp3") ? 40 : 0, played: !path.endsWith("3.mp3"), played_at: 9 }));
    await page.click("#tab-library");
    await page.click('#lib-views [data-view="groups"]');
    await page.click('.lib-group-card:has-text("3 tracks") .lib-art');
    await page.waitForSelector(".lib-card:not(.lib-group-card)");
    assert.equal(await text("#lib-group-meta"), "B · 3 files · 5:00");
    assert.ok(await page.locator("#lib-toolbar").isHidden());
    await page.click('#lib-group-play:has-text("Continue")');
    // Track 1 was played before: this starts at 2, then goes on to 3 by itself.
    await page.waitForFunction(() => document.querySelector("#player-title").textContent === "Track 3");
    const told = requests.filter((r) => r.path.includes("/2.mp3") || r.path === "/api/library/position");
    assert.ok(told.length, "the end of track 2 was reported");
    assert.equal(await text("#player-place"), "3 of 3");
    await page.waitForSelector('#player-body .link-btn:has-text("Start over")');
    assert.ok(await page.evaluate(() => document.querySelector("#player-body audio").currentTime) >= 0.29, "it went on at 0.3 s");
    assert.ok(await page.locator("#player-next").isDisabled());
    await page.click("#player-prev");
    assert.equal(await text("#player-title"), "Track 2");
    await page.locator('label[for="player-on"]').click();
    await page.waitForFunction(() => document.querySelector("#player-body audio").ended);
    await sleep(100);
    assert.equal(await text("#player-title"), "Track 2", "it stays when told not to play on");
    await page.click("#player-next");
    await page.waitForFunction(() => document.querySelector("#player-body audio").currentTime > 0);
    await page.keyboard.press("Escape");
    await page.waitForSelector('.lib-card[data-path="Music/B/A/3.mp3"]:has-text("1:00 left")');
    assert.equal(await page.locator("#player-body audio").count(), 0);
    await page.click("#lib-back");
    await page.waitForSelector(".lib-group-card");
    await until(async () => (await focused()).startsWith("group:Music/B/A"), "the focus to return to the album");
    await page.reload();
    await page.click("#tab-library");
    await page.waitForSelector(".lib-group-card");          // the view is remembered
  },
};

let failures = 0;
let browser;
try {
  for (let i = 0; i < 100; i++) {
    try { if ((await fetch(`${BASE}/api/health`)).ok) break; } catch { /* not up yet */ }
    await sleep(150);
  }
  browser = await chromium.launch();
  const waiting = Object.entries(tests);
  const next = async () => {                  // six pages at a time: all at once starves the server
    if (!waiting.length) return;
    const [name, run] = waiting.shift();
    const context = await browser.newContext();
    try {
      const t = await open(context);
      const errors = [];
      t.page.on("pageerror", (e) => errors.push(e.message));
      await run(t);
      assert.deepEqual(errors, [], "no uncaught page errors");
      console.log(`  ✓ ${name}`);
    } catch (err) {
      failures++;
      console.error(`  ✗ ${name}\n      ${String(err.message || err).split("\n").slice(0, 6).join("\n      ")}`);
    } finally { await context.close(); }
    await next();
  };
  await Promise.all(Array.from({ length: 6 }, next));
} catch (err) {
  failures++;
  console.error(err);
} finally {
  if (browser) await browser.close();
  server.kill("SIGTERM");
  await Promise.race([new Promise((r) => { server.once("exit", r); }), sleep(8000)]);
  rmSync(sandbox, { recursive: true, force: true });
}

if (failures) { console.error(`\n${failures} UI state test(s) failed`); process.exit(1); }
console.log("\nUI state tests passed");
