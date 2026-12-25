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
  await on("/api/queue/remove", () => ({ ok: true }));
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
    await emit({ type: "removed", id: "q-a" });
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
    await page.locator('.qitem[data-id="q-b"] button').first().focus();      // Pause
    await emit({ type: "update", item: queued("b", "paused") });
    assert.equal(await focused(), "q-b:resume");
    await emit({ type: "queued", items: [queued("d", "pending")] });
    assert.equal(await focused(), "q-b:resume");
    await page.locator('.qitem[data-id="q-b"] button[data-action="remove"]').focus();
    await emit({ type: "removed", id: "q-b" });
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
    await page.fill("#f-dur-min", "600");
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
};

let failures = 0;
let browser;
try {
  for (let i = 0; i < 100; i++) {
    try { if ((await fetch(`${BASE}/api/settings`)).ok) break; } catch { /* not up yet */ }
    await sleep(150);
  }
  browser = await chromium.launch();
  await Promise.all(Object.entries(tests).map(async ([name, run]) => {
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
  }));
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
