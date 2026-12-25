// Chive frontend — talks to the local bridge (server.py) over JSON + SSE.
//
// Module map: format.js (pure formatting) · queue-model.js (pure queue/event
// logic) · queue-drag.js · queue-options.js · dom.js · api.js · modal.js · settings-nav.js · log-viewer.js ·
// library.js · notifications.js · eggs.js. This file owns the Archive view's state,
// rendering and bindings, and the view switching.

import { api, post } from "./api.js";
import { $, ICONS, byDataId, el, svgEl, syncChildren, toast } from "./dom.js";
import { initEasterEggs } from "./eggs.js";
import { blossomBurst, drawPatch } from "./garden.js";
import { activeFilters, fmtBytes, fmtClock, fmtDate, fmtDuration, fmtTime, fmtViews, minutesToSeconds, plural,
  secondsToMinutes } from "./format.js";
import { focusLibrarySearch, initLibrary, onLibraryChanged, showLibrary } from "./library.js";
import { initLogViewer, openLog, showStaticLog } from "./log-viewer.js";
import { closeModal, initModals, openModal } from "./modal.js";
import { initNotifications, notify, updateTitle } from "./notifications.js";
import { initQueueDrag } from "./queue-drag.js";
import { applyQueueEvent, isIndeterminate, isWaiting, itemKey, newlyCompleted, queueStats, queueSummary, queuedKeys,
  retryAt, statusText, stepTarget } from "./queue-model.js";
import { hasOptions, initQueueOptions, openOptions } from "./queue-options.js";
import { initSettingsNav, showSettingsSection } from "./settings-nav.js";

const EMPTY_FILTERS = { durationMin: "", durationMax: "", viewsMin: "", viewsMax: "", dateFrom: "", dateTo: "" };

// What the grid shows: the source (`url`, or `podcast` once a show is picked
// as { name, feed_url, artwork }) and which part of it.
const EMPTY_VIEW = { url: "", podcast: null, page: 1, filter: "", sort: "newest", filters: EMPTY_FILTERS };

const MODES = {
  youtube: { title: "Save a channel or playlist", placeholder: "URL, @handle, or a channel name to search…",
    filter: "Search titles across the whole channel…", queueAll: "Queue every video on this page",
    hint: "Paste a channel/playlist URL or an @handle, or type a name to search. Click a thumbnail to queue it." },
  podcast: { title: "Save a podcast", placeholder: "Search podcasts by name…",
    filter: "Search episode titles…", queueAll: "Queue every episode of this podcast",
    hint: "Search a podcast, pick a show, then click episodes to queue them — or queue the whole feed." },
  music: { title: "Save an album or track", placeholder: "Album/playlist URL, or an album to search…",
    filter: "Filter these results…", queueAll: "Queue everything listed",
    hint: "Paste a YouTube Music, Bandcamp or SoundCloud album/playlist, or a full-album video — "
      + "or search. Full albums are split into tagged tracks by chapter." },
  web: { title: "Save from any site", placeholder: "Link to a video or playlist on any site yt-dlp supports…",
    filter: "Filter these results…", queueAll: "Queue everything listed",
    hint: "Vimeo, Twitch VODs, SoundCloud, news sites and more — anything yt-dlp supports. "
      + "Saved under Web/<site>/." },
};

const state = {
  mode: "youtube",    // youtube | podcast | music | web
  view: EMPTY_VIEW,   // what is on screen
  wanted: EMPTY_VIEW, // what was last asked for: further changes build on it
  hint: MODES.youtube.hint,
  allVideos: [],      // music/web: the whole resolved list, paged client-side
  capped: false,      // music/web: the list was cut short…
  listMore: null,     // …and this fetches more of it
  follows: [],            // podcasts
  channelFollows: [],
  musicFormats: [],
  musicFormat: "mp3",
  musicKeepFull: false,
  syncHours: 0,
  syncChoices: [0],
  remainingBefore: 0, // for the "queue finished" notification
  filtered: false,
  ignoreShorts: true,
  videos: [],
  // Clicking a card queues or unqueues it directly.
  queuedKeys: new Set(),
  clicks: new Map(),       // itemKey → queued?, for clicks the queue doesn't reflect yet
  videoByKey: new Map(),   // itemKey → card payload, for unqueue/bulk lookups
  // Catalogues from the server (GET /api/settings) — never duplicated here.
  qualities: [],
  sbOptions: [],
  phases: new Set(),      // phases with no meaningful percent
  quality: "1080p",
  sponsorblock: new Set(["sponsor", "selfpromo"]),
  sbMode: "remove",
  queue: [],
  picked: new Set(),      // ids of the queue rows that are ticked
  running: false,
  opensAt: null,          // when the hours for downloading begin, if they haven't
  history: [],
  concurrency: 1,
  maxConcurrency: 4,
  embedMetadata: true,
  embedThumbnail: true,
  embedChapters: true,
  useArchive: false,
  subtitles: false,
  subtitleLangs: "en",
  subtitleAuto: false,
  subtitleEmbed: true,
  cookiesBrowser: "",
  cookiesFile: "",
  cookieBrowsers: [],
  autoRetry: true,
  speedLimit: 0,
  hoursLimited: false,
  hoursFrom: "23:00",
  hoursTo: "07:00",
  diskHardMin: 500 * 1024 * 1024,
};

const FETCH_LABEL = () => [svgEl(ICONS.search), "Fetch"];

// ---------- settings: quality & SponsorBlock ----------

function renderSponsorBlock() {
  const grid = $("#sb-grid");
  grid.innerHTML = "";
  for (const { id: catId, label } of state.sbOptions) {
    const id = `sb-${catId}`;
    const input = el("input", { type: "checkbox", id });
    input.checked = state.sponsorblock.has(catId);
    input.addEventListener("change", () => {
      if (input.checked) state.sponsorblock.add(catId);
      else state.sponsorblock.delete(catId);
      renderSbSummary();
      persistChoices();
    });
    const box = el("span", { class: "box" }, [svgEl(ICONS.check, 12)]);
    grid.appendChild(el("label", { class: "check", for: id }, [input, box, label]));
  }
  renderSbSummary();
}

/** Next to Fetch: what SponsorBlock will do to the next thing you queue. */
function renderSbSummary() {
  const n = state.sponsorblock.size;
  $("#quick-sb").textContent = `SponsorBlock: ${n
    ? `${state.sbMode === "mark" ? "marks" : "cuts"} ${plural(n, "kind")} of segment` : "off"}`;
}

function renderSbMode() {
  $("#sb-mode-seg").querySelectorAll("button").forEach((b) => {
    const on = b.dataset.mode === state.sbMode;
    b.classList.toggle("active", on);
    b.setAttribute("aria-checked", on ? "true" : "false");
  });
  renderSbSummary();
}

/** The choice beside Fetch: a video quality, or the format for music. */
function renderQuickQuality() {
  const music = state.mode === "music";
  const choices = music ? state.musicFormats : state.qualities;
  const sel = $("#quick-quality");
  sel.replaceChildren(...choices.map((q) => el("option", { value: q.id }, q.label)));
  sel.value = music ? state.musicFormat : state.quality;
}

function pickQuick(id) {
  if (state.mode === "music") setMusicFormat(id);
  else setQuality(id);
}

function setMusicFormat(id) {
  state.musicFormat = id;
  renderMusicFormat();
  saveSettings({ music_format: id });
}

function setQuality(id) {
  state.quality = id;
  renderQuality();
  persistChoices();
}

function selectQuality(id) {
  setQuality(id);
  const active = $("#quality-seg button.active");
  if (active) active.focus();
}

function renderQuality() {
  const seg = $("#quality-seg");
  seg.innerHTML = "";
  const qs = state.qualities;
  qs.forEach((q, ix) => {
    const isActive = q.id === state.quality;
    const btn = el("button", {
      type: "button", role: "radio", class: isActive ? "active" : "",
      "aria-checked": isActive ? "true" : "false",
      tabindex: isActive ? "0" : "-1",     // roving tabindex
    }, q.label);
    btn.addEventListener("click", () => selectQuality(q.id));
    btn.addEventListener("keydown", (e) => {
      const delta = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
      if (!delta) return;
      e.preventDefault();
      selectQuality(qs[(ix + delta + qs.length) % qs.length].id);
    });
    seg.appendChild(btn);
  });
  const current = qs.find((q) => q.id === state.quality);
  $("#quality-hint").textContent = current ? current.hint : "";
  renderQuickQuality();
}

function renderMusicFormat() {
  const seg = $("#music-format-seg");
  seg.replaceChildren(...state.musicFormats.map((f) => {
    const on = f.id === state.musicFormat;
    return el("button", { type: "button", role: "radio", class: on ? "active" : "",
      "aria-checked": on ? "true" : "false",
      onclick: () => setMusicFormat(f.id) },
    f.label);
  }));
  const cur = state.musicFormats.find((f) => f.id === state.musicFormat);
  $("#music-format-hint").textContent = cur ? cur.hint : "";
  $("#music-keep-full").checked = state.musicKeepFull;
  renderQuickQuality();
  const sel = $("#sync-hours");
  if (sel.options.length !== state.syncChoices.length) {
    sel.replaceChildren(...state.syncChoices.map((h) =>
      el("option", { value: String(h) }, h === 0 ? "Off — only when I ask" : `Every ${plural(h, "hour")}`)));
  }
  sel.value = String(state.syncHours);
}

function qualityLabel(id) {
  const q = state.qualities.find((x) => x.id === id);
  return q ? q.label : id;
}

let persistTimer = null;
function persistChoices() {
  clearTimeout(persistTimer);
  persistTimer = setTimeout(() => {
    post("/api/settings", {
      last_quality: state.quality,
      last_sponsorblock: Array.from(state.sponsorblock),
      last_sb_mode: state.sbMode,
    }).catch(() => {});
  }, 300);
}

async function saveSettings(changes, okMessage) {
  try {
    await post("/api/settings", changes);
    if (okMessage) toast(okMessage);
  } catch (err) {
    toast(err.message, "error");
  }
}

// ---------- settings: other panels ----------

function renderHistory() {
  const dl = $("#channel-history");
  dl.innerHTML = "";
  for (const url of state.history) dl.appendChild(el("option", { value: url }));
}

function renderAdvancedPanel() {
  $("#embed-metadata").checked = state.embedMetadata;
  $("#embed-thumbnail").checked = state.embedThumbnail;
  $("#embed-chapters").checked = state.embedChapters;
  $("#use-archive").checked = state.useArchive;
  const n = $("#concurrency-input");
  n.max = String(state.maxConcurrency);
  n.value = String(state.concurrency);
  const sel = $("#cookies-browser");
  const existing = new Set(Array.from(sel.options).map((o) => o.value));
  for (const b of state.cookieBrowsers) {
    if (!existing.has(b)) sel.appendChild(el("option", { value: b }, b.charAt(0).toUpperCase() + b.slice(1)));
  }
  sel.value = state.cookiesBrowser || "";
  const file = $("#cookies-file");
  if (document.activeElement !== file) file.value = state.cookiesFile || "";
}

function renderSubtitlesPanel() {
  $("#subs-enabled").checked = state.subtitles;
  const langs = $("#subs-langs");
  if (document.activeElement !== langs) langs.value = state.subtitleLangs || "en";
  $("#subs-auto").checked = state.subtitleAuto;
  $("#subs-embed").checked = state.subtitleEmbed;
}

function renderSchedulePanel() {
  $("#auto-retry").checked = state.autoRetry;
  $("#hours-limited").checked = state.hoursLimited;
  for (const [id, value] of [["#hours-from", state.hoursFrom], ["#hours-to", state.hoursTo], ["#speed-limit", state.speedLimit || ""]]) {
    if (document.activeElement !== $(id)) $(id).value = value;
  }
}

function setDestination(dir) {
  $("#dest-path").textContent = dir;
  const input = $("#dest-input");
  if (document.activeElement !== input) input.value = dir;
}

// Server settings fields → state keys (shared by the initial load and the
// live "settings" events, so another tab's changes land the same way).
const SETTING_KEYS = {
  concurrency: "concurrency", embed_metadata: "embedMetadata", embed_thumbnail: "embedThumbnail",
  embed_chapters: "embedChapters", use_archive: "useArchive", subtitles: "subtitles",
  subtitle_langs: "subtitleLangs", subtitle_auto: "subtitleAuto", subtitle_embed: "subtitleEmbed",
  cookies_browser: "cookiesBrowser", cookies_file: "cookiesFile", history: "history",
  music_format: "musicFormat", music_keep_full: "musicKeepFull", podcast_sync_hours: "syncHours",
  podcast_follows: "follows", channel_follows: "channelFollows", auto_retry: "autoRetry", speed_limit: "speedLimit",
  hours_limited: "hoursLimited", hours_from: "hoursFrom", hours_to: "hoursTo",
};

function applySettingFields(s) {
  for (const [field, key] of Object.entries(SETTING_KEYS)) {
    if (field in s && s[field] != null) state[key] = s[field];
  }
  if (s.download_dir) setDestination(s.download_dir);
  if ("history" in s) renderHistory();
  renderAdvancedPanel();
  renderSubtitlesPanel();
  renderSchedulePanel();
  renderMusicFormat();
  if ("podcast_follows" in s || "channel_follows" in s) renderFollows();
}

function applySettings(s) {
  if (Array.isArray(s.qualities)) state.qualities = s.qualities;
  if (Array.isArray(s.sponsorblock)) state.sbOptions = s.sponsorblock;
  if (Array.isArray(s.indeterminate_phases)) state.phases = new Set(s.indeterminate_phases);
  if (typeof s.max_concurrency === "number") state.maxConcurrency = s.max_concurrency;
  if (Array.isArray(s.cookie_browsers)) state.cookieBrowsers = s.cookie_browsers;
  if (Array.isArray(s.music_formats)) state.musicFormats = s.music_formats;
  if (Array.isArray(s.podcast_sync_choices)) state.syncChoices = s.podcast_sync_choices;
  if (typeof s.last_quality === "string") state.quality = s.last_quality;
  if (Array.isArray(s.last_sponsorblock)) state.sponsorblock = new Set(s.last_sponsorblock);
  if (typeof s.last_sb_mode === "string") state.sbMode = s.last_sb_mode;
  applySettingFields(s);
  renderSponsorBlock();
  renderSbMode();
  renderQuality();
  renderQueue();          // phases/labels may have changed the rows
}

// ---------- health: engine & disk ----------

async function checkHealth() {
  let h;
  try { h = await api("/api/health"); } catch (err) { return; }
  const warn = [];
  if (!h.yt_dlp) warn.push("yt-dlp");
  const broken = !h.ffmpeg && /doesn't start/.test(h.ffmpeg_problem || "");
  if (!h.ffmpeg && !broken) warn.push("ffmpeg");
  // Only the standalone yt-dlp needs it; otherwise Chive manages with ffmpeg.
  if (!h.ffprobe && h.yt_dlp_source === "binary") warn.push("ffprobe (part of ffmpeg)");
  const hint = $("#env-hint");
  const problems = [];
  if (warn.length) problems.push(`Missing: ${warn.join(" · ")}. Downloads can fail until it's installed. If you just installed it, restart Chive.`);
  if (broken) problems.push(`Downloads can fail: ${h.ffmpeg_problem}`);
  hint.textContent = problems.join(" ") || "yt-dlp and ffmpeg detected.";
  const tools = $("#tools-banner");       // role=alert: only touch it when it changes
  if (tools.textContent !== hint.textContent) tools.textContent = hint.textContent;
  tools.hidden = !problems.length;
  hint.classList.toggle("is-error", problems.length > 0);
  if (h.version) $("#app-version").textContent = "v" + h.version;
  if (h.disk_hard_min) state.diskHardMin = h.disk_hard_min;
  $("#ytdlp-ver").textContent = h.yt_dlp
    ? `${h.yt_dlp_version || "ok"}${h.yt_dlp_source === "binary" ? " · binary" : ""}` : "missing";
  $("#ffmpeg-ver").textContent = h.ffmpeg ? (h.ffmpeg_version || "ok") : (broken ? "doesn't start" : "missing");
  $("#update-ytdlp").disabled = !h.yt_dlp;
  $("#js-ver").textContent = h.js_runtime || "missing";
  const notes = [];
  if (h.youtube_problem) {
    notes.push(`${h.youtube_problem} ${h.yt_dlp_source === "module"
      ? "Press Update yt-dlp to install what's missing; if this stays, install Deno from deno.com."
      : "Install Deno from deno.com, and update yt-dlp."}`);
  }
  if (h.yt_dlp_source === "binary") {
    notes.push("Using the standalone yt-dlp binary — progress can stall on Windows. Run "
      + "`pip install -r requirements.txt` in the server's Python so Chive can drive yt-dlp directly for live progress.");
  }
  const note = $("#ytdlp-note");
  note.hidden = !notes.length;
  note.textContent = notes.join(" ");
  const read = $("#disk-readout");
  read.textContent = h.disk_free != null
    ? `${fmtBytes(h.disk_free)} free${h.disk_total ? " / " + fmtBytes(h.disk_total) : ""}` : "";
  read.classList.toggle("low", !!h.disk_low);
  showStateWarning(h.state_warning);
  const banner = $("#disk-banner");
  banner.hidden = !(h.disk_low && h.disk_free != null);
  if (!banner.hidden) {
    banner.textContent = `Low disk space — only ${fmtBytes(h.disk_free)} free at the destination. `
      + `The queue goes on hold below ${fmtBytes(state.diskHardMin)}.`;
  }
}

/** The server had to replace a damaged state file: say so until dismissed. */
function showStateWarning(message) {
  const seen = (() => { try { return sessionStorage.getItem("chive-state-warning"); } catch { return null; } })();
  $("#state-banner").hidden = !message || seen === message;
  $("#state-banner-text").textContent = message || "";
}

function dismissStateWarning() {
  try { sessionStorage.setItem("chive-state-warning", $("#state-banner-text").textContent); } catch { /* private mode */ }
  $("#state-banner").hidden = true;
}

async function updateYtdlp() {
  const btn = $("#update-ytdlp");
  if (btn.disabled) return;
  btn.disabled = true;
  const prev = btn.textContent;
  btn.textContent = "Updating…";
  try {
    const r = await post("/api/tools/update-ytdlp");
    toast(r.ok ? `yt-dlp: ${r.version || "updated"}` : (r.hint || "yt-dlp update reported an issue — see log."),
      r.ok ? "" : "notice");
    if (r.output) showStaticLog("yt-dlp update", (r.hint ? r.hint + "\n\n" : "") + r.output);
    checkHealth();
  } catch (err) {
    toast(err.message || "Update failed.", "error");
  } finally {
    btn.disabled = false;
    btn.textContent = prev;
  }
}

// ---------- source: YouTube ⇄ podcast mode ----------

function setMode(mode) {
  stopLookup();
  state.mode = MODES[mode] ? mode : "youtube";
  state.view = state.wanted = EMPTY_VIEW;
  state.videos = [];
  state.allVideos = [];
  state.capped = false;
  state.listMore = null;
  const m = MODES[state.mode];
  document.documentElement.dataset.mode = state.mode;
  $("#mode-seg").querySelectorAll("button").forEach((b) => {
    const on = b.dataset.mode === state.mode;
    b.classList.toggle("active", on);
    b.setAttribute("aria-checked", on ? "true" : "false");
  });
  const input = $("#channel-url");
  input.value = "";
  input.placeholder = m.placeholder;
  const gf = $("#grid-filter");
  gf.value = "";
  gf.placeholder = m.filter;
  for (const b of paged("all")) b.title = m.queueAll;
  renderQuickQuality();
  $("#src-title").textContent = m.title;
  renderFollows();
  setHint(m.hint);
  hideResults();
  $("#channel-meta").hidden = true;
  $("#grid-section").hidden = true;
}

const submitSource = () => ({ podcast: podcastSearch, music: resolveMusic, web: resolveWeb }[state.mode] || scrape)();

// ---------- lookups ----------
//
// One lookup runs at a time. Starting another, or switching mode, aborts it, so
// a late answer can't replace a newer one or land in the wrong mode.

let lookup = new AbortController();
let filterTimer = null;

function stopLookup() {
  lookup.abort();
  clearTimeout(filterTimer);
  setBusy(false);
}

async function runLookup(label, work, loadingHint) {
  stopLookup();
  lookup = new AbortController();
  const { signal } = lookup;
  setBusy(true, label);
  if (loadingHint) $("#scrape-hint").textContent = loadingHint;
  try {
    await work(signal);
  } catch (err) {
    if (signal.aborted) return;
    revertWanted();
    toast(err.message || String(err), "error");
  } finally {
    if (!signal.aborted) {
      setBusy(false);
      setHint(state.hint);
    }
  }
}

/** Show another part of the current source, e.g. load({ sort: "oldest" }).
 *  Goes to page 1 unless a page is given. */
function load(changes = {}) {
  const filter = $("#grid-filter").value;
  const page = filter === state.wanted.filter && changes.page ? changes.page : 1;
  state.wanted = { ...state.wanted, ...changes, filter, page };
  return ({ podcast: loadEpisodes, music: pageResolved, web: pageResolved }[state.mode] || loadPage)();
}

/** Open a channel, playlist or podcast, without the last one's filters. */
function openSource(source) {
  hideResults();
  $("#grid-filter").value = "";
  state.wanted = { ...EMPTY_VIEW, ...source };
  return load();
}

/** The lookup brought nothing new: the controls go back to what is shown. */
function revertWanted() {
  state.wanted = state.view;
  $("#grid-filter").value = state.view.filter;
  renderFilters();
}

function setHint(text) {
  state.hint = text;
  $("#scrape-hint").textContent = text;
}

function hideResults() {
  const box = $("#channel-results");
  box.hidden = true;
  box.innerHTML = "";
}

function resultsNote(text) {
  const box = $("#channel-results");
  box.hidden = false;
  box.innerHTML = "";
  box.appendChild(el("p", { class: "muted channel-results-note" }, text));
  return box;
}

function setBusy(busy, label = "Fetching…") {
  const btn = $("#scrape-btn");
  // Not `disabled`: Enter would then do nothing until a slow lookup is over,
  // while asking for something else should replace it.
  btn.setAttribute("aria-busy", String(busy));
  btn.replaceChildren(...(busy ? [label] : FETCH_LABEL()));
}

// ---------- YouTube ----------

function filterPayload({ filter, sort, filters: f }) {
  return {
    query: filter.trim() || undefined, sort,
    duration_min: f.durationMin || undefined, duration_max: f.durationMax || undefined,
    views_min: f.viewsMin || undefined, views_max: f.viewsMax || undefined,
    date_from: f.dateFrom || undefined, date_to: f.dateTo || undefined,
  };
}

const FILTER_INPUTS = { durationMin: "#f-dur-min", durationMax: "#f-dur-max", viewsMin: "#f-views-min",
  viewsMax: "#f-views-max", dateFrom: "#f-date-from", dateTo: "#f-date-to" };

const LENGTHS = new Set(["durationMin", "durationMax"]);

/** What the filter fields say, applied yet or not. */
function typedFilters() {
  return Object.fromEntries(Object.entries(FILTER_INPUTS).map(([key, sel]) => {
    const v = $(sel).value.trim();
    return [key, LENGTHS.has(key) ? minutesToSeconds(v) : v];
  }));
}

const LENGTH_PRESETS = [["Under 10 min", "", "600"], ["10–30 min", "600", "1800"],
  ["30–60 min", "1800", "3600"], ["Over 1 hour", "3600", ""]];

function renderLengthPresets() {
  const { durationMin, durationMax } = state.wanted.filters;
  const box = $("#length-presets");
  if (!box.children.length) {
    box.append(...LENGTH_PRESETS.map(([label, min, max]) => el("button", { type: "button", class: "chip",
      onclick: (e) => load({ filters: { ...typedFilters(),
        ...(e.currentTarget.getAttribute("aria-pressed") === "true"
          ? { durationMin: "", durationMax: "" } : { durationMin: min, durationMax: max }) } }) }, label)));
  }
  LENGTH_PRESETS.forEach(([, min, max], ix) =>
    box.children[ix].setAttribute("aria-pressed", String(durationMin === min && durationMax === max)));
}

/** The sort menu, the filter fields and the tags of the filters in use. */
let filtersInFields = EMPTY_FILTERS;
function renderFilters() {
  const { sort, filters } = state.wanted;
  $("#sort-select").value = sort;
  if (filters !== filtersInFields) {        // else leave edits that aren't applied yet
    for (const [key, sel] of Object.entries(FILTER_INPUTS)) {
      $(sel).value = LENGTHS.has(key) ? secondsToMinutes(filters[key]) : filters[key];
    }
    filtersInFields = filters;
  }
  renderLengthPresets();
  const active = activeFilters(filters);
  $("#filters-n").textContent = active.length ? ` · ${active.length}` : "";
  const box = $("#active-filters");
  box.hidden = !active.length;
  box.replaceChildren(...active.map(({ key, label }) => el("button", {
    type: "button", class: "chip", title: "Remove this filter", "aria-label": `Remove filter: ${label}`,
    onclick: () => {
      load({ filters: { ...state.wanted.filters, [key]: "" } });
      (box.querySelector("button") || $("#toggle-filters")).focus();
    },
  }, [label, svgEl(ICONS.close, 10)])));
}

async function scrape() {
  const raw = $("#channel-url").value.trim();
  if (!raw) { toast("Enter a channel URL, @handle, or a name to search.", "notice"); return; }
  await openSource({ url: raw });
}

async function loadPage() {
  const want = state.wanted;
  renderFilters();
  const wholeChannel = want.page > 1 || want.filter.trim() || want.sort !== "newest" || activeFilters(want.filters).length;
  await runLookup("Fetching…", async (signal) => {
    const data = await post("/api/scrape", {
      url: want.url, page: want.page, ignore_shorts: state.ignoreShorts, ...filterPayload(want),
    }, { signal });
    if (data.needs_search) {
      revertWanted();
      await showChannelSearch(data.query, signal);
      return;
    }
    showVideos(data, { ...want, url: data.resolved_url || want.url }, !!data.filtered);
    const note = $("#shorts-skip-note");
    note.textContent = state.ignoreShorts && data.skipped_shorts > 0
      ? `· ${plural(data.skipped_shorts, "short")} hidden ${data.filtered ? "in this channel" : "on this page"}`
      : "";
  }, wholeChannel ? "Scanning the channel… filtering the whole channel can take a moment." : null);
}

async function showChannelSearch(query, signal) {
  const box = resultsNote(`Searching channels for “${query}”…`);
  try {
    const { channels = [] } = await post("/api/search", { query }, { signal });
    if (!channels.length) {
      resultsNote("No channels found. Try a more specific name or paste the channel URL.");
      return;
    }
    resultsNote("Pick a channel:");
    for (const c of channels) {
      box.appendChild(el("button", {
        type: "button", class: "channel-result",
        onclick: () => {
          $("#channel-url").value = c.url;
          openSource({ url: c.url });
        },
      }, [el("span", { class: "channel-result-name" }, c.name),
        el("span", { class: "channel-result-url mono" }, c.url)]));
    }
  } catch (err) {
    if (!signal.aborted) resultsNote(err.message || "Search failed.");
  }
}

// ---------- podcasts ----------

async function podcastSearch() {
  const q = $("#channel-url").value.trim();
  if (!q) { toast("Type a podcast name to search.", "notice"); return; }
  state.view = state.wanted = EMPTY_VIEW;
  $("#grid-section").hidden = true;
  $("#channel-meta").hidden = true;
  setHint(MODES.podcast.hint);
  const box = resultsNote(`Searching podcasts for “${q}”…`);
  await runLookup("Searching…", async (signal) => {
    let shows;
    try {
      ({ shows = [] } = await post("/api/podcast/search", { query: q }, { signal }));
    } catch (err) {
      if (!signal.aborted) resultsNote(err.message || "Search failed.");
      return;
    }
    if (!shows.length) { resultsNote("No podcasts found. Try a different name."); return; }
    resultsNote("Pick a podcast:");
    for (const s of shows) {
      const art = s.artwork
        ? el("img", { class: "pod-art", src: s.artwork, alt: "", loading: "lazy" })
        : el("span", { class: "pod-art pod-art-blank" });
      box.appendChild(el("button", {
        type: "button", class: "channel-result podcast-result", onclick: () => openPodcast(s),
      }, [art, el("span", { class: "pod-meta" }, [
        el("span", { class: "channel-result-name" }, s.name),
        el("span", { class: "channel-result-url" },
          [s.author, s.episode_count ? `· ${plural(s.episode_count, "episode")}` : ""].filter(Boolean).join(" ")),
      ])]));
    }
  });
}

// ---------- follows: podcasts and channels ----------

/** What following means here: podcasts, or YouTube channels and playlists. */
const FOLLOWING = {
  podcast: { list: () => state.follows, id: "feed_url", api: "/api/podcast", shown: () => state.view.podcast,
    open: (f) => openPodcast(f), save: (f) => ({ feed_url: f.feed_url, name: f.name, artwork: f.artwork }),
    keep: (all) => { state.follows = all; }, noun: "episode",
    empty: "Follow a show to keep it archived — new episodes are queued when Chive checks for them." },
  youtube: { list: () => state.channelFollows, id: "url", api: "/api/youtube",
    shown: () => (state.view.url ? { url: state.view.url } : null),
    open: (f) => { $("#channel-url").value = f.url; openSource({ url: f.url }); },
    save: (f) => ({ url: f.url, shorts: !state.ignoreShorts, quality: state.quality }),
    keep: (all) => { state.channelFollows = all; }, noun: "video",
    empty: "Fetch a channel or playlist, then Follow it: videos added from then on are queued when Chive checks." },
};
const following = () => FOLLOWING[state.mode];

function renderFollows() {
  const kind = following();
  $("#follow-strip").hidden = !kind;
  $("#follow-btn").hidden = !kind;
  if (!kind) return;
  const list = $("#follow-list");
  const all = kind.list();
  $("#follow-strip").classList.toggle("is-empty", !all.length);
  $("#sync-all").hidden = !all.length;
  if (!all.length) list.replaceChildren(el("p", { class: "muted follow-empty" }, kind.empty));
  else {
    list.replaceChildren(...all.map((f) => el("span", { class: "follow-chip" }, [
      el("button", { type: "button", class: "follow-open", onclick: () => kind.open(f),
        title: `Open ${f.name}${f.quality ? ` · new videos in ${qualityLabel(f.quality)}${f.shorts ? ", Shorts too" : ""}` : ""}` }, [
        f.artwork ? el("img", { src: f.artwork, alt: "", loading: "lazy" }) : null, f.name]),
      el("button", { type: "button", class: "follow-x", title: `Unfollow ${f.name}`, "aria-label": `Unfollow ${f.name}`,
        onclick: () => setFollow(f, false) }, svgEl(ICONS.close, 11)),
    ])));
  }
  const btn = $("#follow-btn");
  const show = kind.shown();
  const on = !!show && all.some((f) => f[kind.id] === show[kind.id]);
  btn.textContent = on ? "Following ✓" : "Follow";
  btn.setAttribute("aria-pressed", on ? "true" : "false");
  btn.classList.toggle("active", on);
}

async function setFollow(show, on) {
  const kind = following();
  const btn = $("#follow-btn");
  btn.setAttribute("aria-busy", "true");      // looking a channel up can take a moment
  try {
    const r = await post(`${kind.api}/${on ? "follow" : "unfollow"}`, kind.save(show));
    kind.keep(r.follows);
    renderFollows();
    const name = show.name || (r.follows.find((f) => f[kind.id] === show[kind.id]) || {}).name || "this channel";
    toast(on ? `Following ${name}. New ${kind.noun}s will be queued when Chive checks${state.syncHours ? ""
      : " — set how often in Settings, or press Check for new"}.` : `Unfollowed ${name}.`);
  } catch (err) { toast(err.message, "error"); }
  finally { btn.removeAttribute("aria-busy"); }
}

async function checkForNew() {
  const kind = following();
  const btn = $("#sync-all");
  if (btn.getAttribute("aria-busy") === "true") return;
  btn.setAttribute("aria-busy", "true");
  btn.textContent = "Checking…";
  try {
    const r = await post(`${kind.api}/sync`, {});
    const errors = Object.keys(r.errors || {});
    toast(r.added ? `Queued ${plural(r.added, `new ${kind.noun}`)}.` : `No new ${kind.noun}s.`, r.added ? "" : "notice");
    if (errors.length) toast(`Couldn't check: ${errors.join(", ")}`, "error");
  } catch (err) { toast(err.message, "error"); }
  finally {
    btn.setAttribute("aria-busy", "false");
    btn.textContent = "Check for new";
  }
}

async function importOpml(file) {
  try {
    const r = await post("/api/podcast/opml", { opml: await file.text() });
    state.follows = r.follows;
    renderFollows();
    toast(`Imported — now following ${plural(r.added, "new show")}.`);
  } catch (err) { toast(err.message, "error"); }
}

function openPodcast(show) {
  return openSource({ podcast: { name: show.name, feed_url: show.feed_url, artwork: show.artwork } });
}

async function loadEpisodes() {
  const want = state.wanted;
  const show = want.podcast;
  if (!show) return;
  await runLookup("Loading…", async (signal) => {
    const data = await post("/api/podcast/episodes", {
      feed_url: show.feed_url, page: want.page, query: want.filter.trim() || undefined,
    }, { signal });
    showVideos(data, { ...want, podcast: { ...show, artwork: show.artwork || data.artwork } }, true);
    $("#shorts-skip-note").textContent = "";
    state.hint = `Browsing “${show.name}” — click an episode to queue it, or use Queue all.`;
  }, `Loading “${show.name}”…`);
}

async function queueWholePodcast() {
  const show = state.view.podcast;
  if (!show) return;
  try {
    const data = await post("/api/podcast/episodes", { feed_url: show.feed_url, page: 1, page_size: 5000 });
    const eps = (data.videos || []).map((v) => ({ ...v, source: "podcast" }))
      .filter((v) => !v.downloaded && !state.queuedKeys.has(itemKey(v)));
    if (!eps.length) { toast("Every episode is already downloaded or queued.", "notice"); return; }
    await queueVideos(eps, "episode");
  } catch (err) { toast(err.message, "error"); }
}

// ---------- music & any-site (resolved lists, paged locally) ----------

async function resolveList(endpoint, body, label) {
  hideResults();
  await runLookup(label, async (signal) => {
    const data = await post(endpoint, body, { signal });
    if (!body.more) {                    // else the same list, longer: stay where we are
      state.wanted = EMPTY_VIEW;
      $("#grid-filter").value = "";
    }
    state.allVideos = (data.videos || []).map((v) => ({ ...v, source: state.mode }));
    state.listMore = data.can_list_more ? () => resolveList(endpoint, { ...body, more: true }, "Listing…") : null;
    state.capped = !!data.capped;
    pageResolved();
    state.hint = data.kind === "playlist" && (data.album || data.title)
      ? `${data.album || data.title}${data.artist ? " — " + data.artist : ""} · `
        + `${data.capped ? "first " : ""}${plural(state.allVideos.length, "item")}. Click to queue, or Queue all.`
      : MODES[state.mode].hint;
  });
}

function resolveMusic() {
  const input = $("#channel-url").value.trim();
  if (!input) { toast("Paste an album URL, or type an album to search.", "notice"); return; }
  return resolveList("/api/music/resolve", { input }, input.includes("://") ? "Looking up…" : "Searching…");
}

function resolveWeb() {
  const url = $("#channel-url").value.trim();
  if (!url) { toast("Paste a link to a video or playlist.", "notice"); return; }
  return resolveList("/api/web/resolve", { url }, "Looking up…");
}

function pageResolved() {
  const want = state.wanted;
  const q = want.filter.trim().toLowerCase();
  const matches = q ? state.allVideos.filter((v) =>
    `${v.title} ${v.artist || ""} ${v.album || ""} ${v.channel || ""}`.toLowerCase().includes(q)) : state.allVideos;
  const totalPages = Math.max(1, Math.ceil(matches.length / 50));
  const page = Math.min(Math.max(1, want.page), totalPages);
  const videos = matches.slice((page - 1) * 50, page * 50);
  showVideos({ videos, page, total_pages: totalPages, count: videos.length, total: matches.length,
    filtered: !!q }, want, true);
  $("#shorts-skip-note").textContent = "";
}

// ---------- the grid ----------

/** Put a lookup's result on screen. `view` is what was asked for. */
function showVideos(data, view, filtered) {
  state.view = { ...view, page: typeof data.page === "number" ? data.page : view.page };   // the server may clamp it
  state.wanted = state.view;
  state.videos = data.videos || [];
  for (const v of state.videos) {
    v.source = state.mode;
    state.videoByKey.set(itemKey(v), v);
  }
  state.filtered = filtered;
  renderFilters();
  renderFollows();
  renderMeta(data);
  renderGrid();
  $("#channel-meta").hidden = false;
  $("#grid-section").hidden = false;
}

/** The page controls named `part`: there is a set above the grid and one below. */
const paged = (part) => document.querySelectorAll(`.pager [data-page="${part}"]`);

function showOnPagers(part, text) {
  for (const n of paged(part)) n.textContent = text;
}

/** Turn the page. From below the grid, go up to where the new page starts. */
async function turnPage(by, button) {
  const shown = state.view;
  const below = button.closest("#grid-section");
  await load({ page: Math.max(1, state.wanted.page + by) });
  if (state.view === shown) return;
  if (below) $("#channel-meta").scrollIntoView({ block: "start" });
  if (!below && !button.disabled) return;
  const [same, other] = by > 0 ? ["#next-page", "#prev-page"] : ["#prev-page", "#next-page"];
  $($(same).disabled ? other : same).focus({ preventScroll: true });
}

function renderMeta(data) {
  showOnPagers("number", data.total_pages ? `${data.page} / ${data.total_pages}` : String(data.page));
  showOnPagers("count", String(data.count || 0));
  updateQueuedCount();
  let last;
  if (state.filtered) {
    last = state.view.page >= (data.total_pages || 1);
  } else {
    // Page off the raw window, not the post-Shorts count: a page of hidden
    // Shorts still has more pages behind it.
    const windowSize = data.page_entries != null ? data.page_entries : (data.count || 0);
    last = windowSize < (data.page_size || 50);
  }
  for (const b of paged("prev")) b.disabled = state.view.page <= 1;
  for (const b of paged("next")) b.disabled = last;
  $("#grid-section .pager").hidden = !state.videos.length;
  const count = $("#filter-count");
  if (state.mode === "podcast" && data.total != null) count.textContent = plural(data.total, "episode");
  else if (data.filtered) {
    count.textContent = plural(data.total, "match", "matches") + (data.capped ? " (first 2000)" : "");
  } else count.textContent = state.capped ? `First ${state.allVideos.length} listed` : "";
  $("#list-more").hidden = !state.listMore;
}

function renderGrid() {
  const grid = $("#video-grid");
  grid.innerHTML = "";
  const empty = $("#grid-empty");
  if (!state.videos.length) {
    empty.hidden = false;
    empty.querySelector("p").textContent = state.mode === "podcast" ? "No episodes match."
      : (state.view.filter.trim() || state.filtered ? "No matches in this channel." : "No videos on this page.");
    return;
  }
  empty.hidden = true;
  for (const v of state.videos) grid.appendChild(renderCard(v));
  updateQueuedCount();
}

function renderCard(v) {
  const key = itemKey(v);
  const title = v.title || v.video_id;
  const card = el("article", { "data-id": key }, [
    el("div", { class: "thumb-wrap" }, [
      v.thumbnail ? el("img", { src: v.thumbnail, alt: "", loading: "lazy" }) : null,
      v.duration ? el("span", { class: "thumb-badge" }, fmtDuration(v.duration)) : null,
      el("span", { class: "thumb-mark" }, [svgEl(ICONS.check), svgEl(ICONS.plus)]),
      el("span", { class: "dl-badge" }, [svgEl(ICONS.check, 12), "In library"]),
    ]),
    el("div", { class: "card-body" }, [
      el("h3", { class: "card-title" }, v.title), el("div", { class: "card-meta" }),
      el("button", {
        type: "button", class: "card-again", "aria-label": `Download again: ${title}`,
        title: "Fetch a fresh copy, replacing the file if it is still there",
        onclick: (e) => { e.stopPropagation(); downloadAgain(v); },
      }, "Download again"),
    ]),
  ]);
  const activate = () => { if (card.dataset.status !== "downloaded") toggleCard(key); };
  card.addEventListener("click", activate);
  card.addEventListener("keydown", (e) => {
    if (e.target !== card || (e.key !== "Enter" && e.key !== " ")) return;
    e.preventDefault();
    activate();
  });
  paintCard(card, v);
  return card;
}

/** Everything about a card that depends on whether it's queued or downloaded.
 *  Changes the card in place, so it keeps its image and keyboard focus. */
function paintCard(card, v) {
  const status = state.queuedKeys.has(itemKey(v)) ? "queued" : (v.downloaded ? "downloaded" : "new");
  if (card.dataset.status === status) return;
  const hadFocus = card.contains(document.activeElement);
  const queued = status === "queued";
  const locked = status === "downloaded";      // on disk: a click does nothing
  card.dataset.status = status;
  card.className = `video-card${queued ? " selected" : ""}${locked ? " downloaded" : ""}`;
  card.setAttribute("aria-label",
    `${{ queued: "Queued: ", downloaded: "Already downloaded: ", new: "Queue " }[status]}${v.title || v.video_id}`);
  const button = locked ? {} : { role: "button", tabindex: "0", "aria-pressed": String(queued) };
  for (const name of ["role", "tabindex", "aria-pressed"]) {
    if (name in button) card.setAttribute(name, button[name]);
    else card.removeAttribute(name);
  }
  card.querySelector(".dl-badge").hidden = !locked;
  const again = card.querySelector(".card-again");
  again.hidden = !locked;
  const extra = { queued: "queued", downloaded: "downloaded",
    new: v.view_count ? `${fmtViews(v.view_count)} views` : "" }[status];
  card.querySelector(".card-meta").textContent = [cardDetail(v), extra].filter(Boolean).join(" · ");
  if (hadFocus) (locked ? again : card).focus({ preventScroll: true });
}

function cardDetail(v) {
  if (v.source === "music") {
    const what = v.music_mode === "track"
      ? (v.track ? `Track ${v.track}` : "Track")
      : (v.chapters ? `Album · ${plural(v.chapters, "track")}` : "Album");
    return [what, v.artist].filter(Boolean).join(" · ");
  }
  if (v.source === "web" && v.site) return [v.site, v.channel].filter(Boolean).join(" · ");
  return v.upload_date ? (v.date_approx ? "≈ " : "") + fmtDate(v.upload_date) : "";
}

/** Work out which cards are queued: the queue itself, plus clicks it doesn't
 *  reflect yet. Then bring the cards on screen up to date. */
function syncCards() {
  const keys = queuedKeys(state.queue);
  for (const [key, on] of state.clicks) {
    if (keys.has(key) === on) state.clicks.delete(key);
    else if (on) keys.add(key);
    else keys.delete(key);
  }
  state.queuedKeys = keys;
  const cards = $("#video-grid").children;
  state.videos.forEach((v, ix) => { if (cards[ix]) paintCard(cards[ix], v); });
  updateQueuedCount();
}

/** Show cards as queued (or not) while `request` asks the server for it. */
async function expectQueued(keys, on, request) {
  for (const key of keys) state.clicks.set(key, on);
  syncCards();
  const settle = () => {
    for (const key of keys) if (state.clicks.get(key) === on) state.clicks.delete(key);
    syncCards();
  };
  try {
    const result = await request();
    setTimeout(settle, 1000);       // the queue's own event is about to arrive, if it hasn't
    return result;
  } catch (err) {
    settle();
    throw err;
  }
}

function updateQueuedCount() {
  showOnPagers("queued", String(state.videos.filter((v) => state.queuedKeys.has(itemKey(v))).length));
}

const EXTRA_FIELDS = {
  podcast: ["collection", "author", "artwork", "upload_date"],
  music: ["artist", "album", "album_artist", "year", "track", "track_total", "music_mode"],
};

function videoPayload(v) {
  const p = { video_id: v.video_id, url: v.url, title: v.title, thumbnail: v.thumbnail, duration: v.duration };
  for (const k of EXTRA_FIELDS[v.source] || []) if (v[k] != null) p[k] = v[k];
  return p;
}

/** Queue videos (all from one source) with the current choices. */
async function queueVideos(videos, noun = "item", { force = false } = {}) {
  const r = await expectQueued(videos.map(itemKey), true, () => post("/api/queue/add", {
    videos: videos.map((v) => (force ? { ...videoPayload(v), force } : videoPayload(v))),
    source: videos[0].source, quality: state.quality,
    sponsorblock: Array.from(state.sponsorblock), sponsorblock_mode: state.sbMode,
  }));
  if (videos.length > 1) toast(`Queued ${plural(r.count || 0, noun)}.`);
  else if (!r.count) toast("Not queued — it's already in the queue, or has no link Chive can download.", "notice");
  return r;
}

/** Queue something Chive already has (or once had) as a fresh download. */
async function downloadAgain(v) {
  try { await queueVideos([v], "item", { force: true }); } catch (err) { toast(err.message, "error"); }
}

// Clicking a card queues it; clicking a queued (still waiting) card removes it.
async function toggleCard(key) {
  const v = state.videoByKey.get(key);
  if (!v) return;
  try {
    if (!state.queuedKeys.has(key)) { await queueVideos([v]); return; }
    const qi = state.queue.find((q) => itemKey(q) === key && isWaiting(q));
    if (!qi) { toast("Already downloading or finished — can't unqueue.", "notice"); return; }
    await expectQueued([key], false, () => post("/api/queue/remove", { id: qi.id }));
  } catch (err) { toast(err.message, "error"); }
}


async function selectPage() {
  if (state.mode === "podcast") return queueWholePodcast();
  // Music/any-site lists are fully known: queue all of them, not just this page.
  const pool = state.mode === "music" || state.mode === "web" ? state.allVideos : state.videos;
  const toAdd = pool.filter((v) => !state.queuedKeys.has(itemKey(v)) && !v.downloaded);
  if (!toAdd.length) { toast("Nothing new to queue on this page.", "notice"); return; }
  try { await queueVideos(toAdd); } catch (err) { toast(err.message, "error"); }
}

async function clearPageSelection() {
  const onPage = new Set(state.videos.map(itemKey));
  const removable = state.queue.filter((q) => isWaiting(q) && onPage.has(itemKey(q)));
  if (!removable.length) { toast("Nothing queued on this page to remove.", "notice"); return; }
  try {
    await expectQueued(removable.map(itemKey), false, () => removeFromQueue(removable.map((q) => q.id)));
  } catch (err) { toast(err.message, "error"); }
}

// ---------- the queue ----------

const EMPTY_LINES = [
  "Nothing queued yet. Click a thumbnail above to plant one.",
  "An empty plot. Click a thumbnail above to start archiving.",
  "Quiet in here. Pick a video above and it lands in the queue.",
  "Nothing growing yet — click a thumbnail to queue it.",
];

function freshEmptyLine() {
  $("#queue-empty-line").textContent = EMPTY_LINES[(Math.random() * EMPTY_LINES.length) | 0];
}

function renderQueueHeader() {
  $("#q-count").textContent = String(state.queue.length);
  $("#q-meta").textContent = state.queue.length === 1 ? "item" : "items";
  renderQueueStats();
  const empty = $("#queue-empty");
  if (!state.queue.length && empty.hidden) freshEmptyLine();
  empty.hidden = state.queue.length > 0;
  renderQueueTools();
}

/** Hide or show buttons; the keyboard focus moves on if its button goes. */
function showOnly(shown) {
  const focus = document.activeElement;
  for (const [sel, on] of shown) $(sel).hidden = !on;
  if (!focus || !focus.hidden) return;
  const near = focus.closest(".queue-bar, .queue-tools");
  const next = near && Array.from(near.querySelectorAll("button, input")).find((b) => b.offsetParent !== null);
  (next || $("#q-title")).focus({ preventScroll: true });
}

/** The actions on many items at once: only those with something to act on. */
function renderQueueTools() {
  const ids = new Set(state.queue.map((i) => i.id));
  for (const id of state.picked) if (!ids.has(id)) state.picked.delete(id);
  const s = queueStats(state.queue);
  const n = state.picked.size;
  $("#queue-tools").hidden = !state.queue.length;
  const all = $("#q-all");
  all.checked = n > 0 && n === state.queue.length;
  all.indeterminate = n > 0 && !all.checked;
  $("#q-picked").textContent = n ? `${n} selected` : "Select all";
  $("#q-retry-failed").textContent = `Retry ${s.failed} failed`;
  const picked = pickedItems();
  showOnly([["#q-remove-picked", n], ["#q-next-picked", picked.some(isWaiting)], ["#q-options-picked", picked.some(hasOptions)], ["#q-retry-failed", s.failed], ["#q-pause-all", s.active + s.waiting],
    ["#q-resume-all", s.paused], ["#q-clear", s.done + s.failed + s.cancelled]]);
}

const pickedItems = () => state.queue.filter((i) => state.picked.has(i.id));

/** The bar at the bottom of the window, and the note on a stopped queue. */
let barAction = null;
const BAR_BUTTONS = { start: "Start", now: "Download now", hold: "Hold", resume: "Resume all", retry: "Retry failed" };
function renderQueueBar(s = queueStats(state.queue)) {
  const { head, detail, action } = queueSummary(s, state.running, state.opensAt);
  const say = (sel, text) => { if ($(sel).textContent !== text) $(sel).textContent = text; };   // it is read aloud
  say("#qb-head", head);
  say("#qb-detail", detail);
  $("#qb-rate").textContent = s.active && s.speed > 0
    ? `${fmtBytes(s.speed)}/s${s.eta != null ? ` · ${fmtClock(s.eta)} left` : ""}` : "";
  const bar = $("#qb-progress");
  bar.setAttribute("aria-valuenow", String(s.percent));
  bar.firstElementChild.style.width = `${s.percent}%`;
  drawPatch($("#patch"), state.queue);
  barAction = action;
  say("#qb-go", BAR_BUTTONS[action] || "");
  $("#qb-go").classList.toggle("btn-primary", action !== "hold");
  $("#qb-go").classList.toggle("btn-ghost", action === "hold");
  showOnly([["#qb-go", action]]);
  $("#q-note").hidden = !s.waiting || (state.running && !state.opensAt);
  say("#q-note", state.running && state.opensAt
    ? `Downloads start at ${fmtTime(state.opensAt)}, as set under Settings → Downloads.`
    : "The queue is stopped. Nothing here downloads until you press Start.");
}

function renderQueue() {
  const list = $("#queue-list");
  keepRowFocus(() => {
    const rows = new Map(Array.from(list.querySelectorAll(".qitem"), (n) => [n.dataset.id, n]));
    syncChildren(list, [$("#queue-empty"), ...state.queue.map((it) => {
      const row = rows.get(it.id);
      return row ? updateRow(row, it) : renderQItem(it);
    })]);
  });
  renderQueueHeader();
}

/** Run `change` on the queue's rows without losing the keyboard focus: a row's
 *  controls are rebuilt when its status changes, and rows come and go. */
function keepRowFocus(change) {
  const button = document.activeElement && document.activeElement.closest("#queue-list .qitem :is(button, input)");
  if (!button) { change(); return; }
  const rows = () => Array.from(document.querySelectorAll("#queue-list .qitem"));
  const row = button.closest(".qitem");
  const ix = rows().indexOf(row);
  change();
  if (document.activeElement === button) return;
  const left = rows();
  const target = byDataId(".qitem", row.dataset.id) || left[Math.min(ix, left.length - 1)];
  const next = target && (target.querySelector(`[data-action="${button.dataset.action}"]:not(:disabled)`)
    || target.querySelector(".qactions button:not(:disabled)"));
  (next || $(".queue-controls button:not([hidden])")).focus({ preventScroll: true });
}

function renderQueueStats() {
  const s = queueStats(state.queue);
  renderQueueBar(s);
  const bar = $("#queue-stats");
  bar.hidden = !state.queue.length;
  if (bar.hidden) return;
  $("#stat-remaining").textContent = String(s.remaining);
  $("#stat-done").textContent = String(s.done);
  $("#stat-speed").textContent = s.speed > 0 ? `${fmtBytes(s.speed)}/s` : "—";
  $("#stat-size").textContent = fmtBytes(s.archived);
  $("#stat-eta").textContent = s.eta != null ? fmtClock(s.eta) : "—";
}

function sourceChip(it) {
  if (it.source === "podcast") return el("span", { class: "qchip qchip-pod" }, "Podcast");
  if (it.source === "music") {
    const mode = it.extra && it.extra.music_mode === "track" ? "Track" : "Album";
    return el("span", { class: "qchip qchip-music" }, `${mode} · ${(it.quality || "").toUpperCase()}`);
  }
  if (it.source === "web") return el("span", { class: "qchip qchip-web" }, `Web · ${qualityLabel(it.quality)}`);
  return el("span", { class: "qchip" }, qualityLabel(it.quality));
}

const STATUS_ICONS = {
  downloading: ICONS.download, completed: ICONS.check, failed: ICONS.alert, cancelled: ICONS.close,
};

function actionButton(action, title, icon, onclick, extra = {}) {
  return el("button", { type: "button", "data-action": action, title, "aria-label": title, onclick, ...extra }, svgEl(icon));
}

/** What a row's chips and buttons depend on: when this changes, it is rebuilt. */
const rowKey = (it) => JSON.stringify([it.status, it.quality, it.sponsorblock, (it.extra || {}).subtitles, retryAt(it)]);

function renderQItem(it) {
  const node = el("div", { class: `qitem ${it.status}`, "data-id": it.id, "data-status": it.status,
    "data-key": rowKey(it) });
  const pick = el("input", { type: "checkbox", "data-action": "pick", "aria-label": `Select ${it.title || it.video_id}` });
  pick.checked = state.picked.has(it.id);
  pick.addEventListener("change", () => {
    if (pick.checked) state.picked.add(it.id);
    else state.picked.delete(it.id);
    renderQueueTools();
  });
  const name = it.title || it.video_id;
  node.appendChild(el("div", { class: "qlead" }, [
    el("label", { class: "check qpick" }, [pick, el("span", { class: "box" }, [svgEl(ICONS.check, 12)])]),
    isWaiting(it) ? el("button", { type: "button", class: "qgrip", "data-action": "move", title: "Drag to reorder, or press the up and down arrow keys",
      "aria-label": `Reorder ${name}: up and down arrow keys` }, svgEl(ICONS.grip, 16)) : null,
  ]));
  node.appendChild(el("div", { class: "qthumb" },
    it.thumbnail ? el("img", { src: it.thumbnail, alt: "", loading: "lazy" }) : null));

  const meta = el("div", { class: "qmeta" }, [
    el("span", { class: `qstatus ${it.status}` }, [
      svgEl(STATUS_ICONS[it.status] || ICONS.clock, 12),
      el("em", { class: "status-verb" }, statusText(it)),
    ]),
    sourceChip(it),
  ]);
  if (it.source !== "podcast" && it.status === "pending" && it.sponsorblock && it.sponsorblock.length) {
    meta.appendChild(el("span", { class: "qchip", title: it.sponsorblock.join(", ") },
      `SponsorBlock · ${plural(it.sponsorblock.length, "category", "categories")}`));
  }
  const subtitles = (it.extra || {}).subtitles;
  if (subtitles != null && it.status !== "completed") {
    meta.appendChild(el("span", { class: "qchip" }, subtitles ? "Subtitles" : "No subtitles"));
  }
  if (it.status === "downloading") {
    meta.appendChild(el("span", { class: "qchip mono qchip-speed", hidden: !it.speed }, it.speed || ""));
    meta.appendChild(el("span", { class: "qchip mono qchip-eta", hidden: !it.eta }, it.eta ? `eta ${it.eta}` : ""));
    meta.appendChild(el("span", { class: "qchip mono qchip-pct" }, `${(it.progress || 0).toFixed(1)}%`));
  }
  if (it.status === "paused" && (it.progress || 0) > 0) {
    meta.appendChild(el("span", { class: "qchip mono" }, `${it.progress.toFixed(1)}% kept`));
  }
  const bar = el("div", { class: "qprogress" }, el("div", { class: "bar" }));
  node.appendChild(el("div", { class: "qbody" }, [el("h3", { class: "qtitle" }, it.title || it.video_id), meta, bar]));
  setBar(bar, it);

  const title = it.title || it.video_id;
  const actions = el("div", { class: "qactions" });
  const add = (cond, ...args) => { if (cond) actions.appendChild(actionButton(...args)); };
  add(it.status === "downloading" || it.status === "pending", "pause", "Pause", ICONS.pause, () => itemAction("pause-item", it.id));
  add(it.status === "paused", "resume", "Resume", ICONS.play, () => itemAction("resume-item", it.id));
  add(it.status === "downloading", "cancel", "Cancel download", ICONS.stop, () => itemAction("cancel", it.id), { class: "danger" });
  add(isWaiting(it), "next", "Download next", ICONS.next, () => moveUpNext([it.id]));
  add(hasOptions(it), "options", "Options", ICONS.sliders, () => showOptions([it]));
  add(retryAt(it), "retry", "Try now", ICONS.retry, () => itemAction("retry", it.id));
  add(it.status === "failed" || it.status === "cancelled", "retry", "Retry", ICONS.retry, () => itemAction("retry", it.id));
  add(it.status === "completed", "reveal", "Reveal in folder", ICONS.folder, () => itemAction("reveal", it.id));
  add(it.status !== "pending", "log", "View log", ICONS.log, () => openLog(it.id, title));
  add(true, "remove", "Remove", ICONS.close, () => tryTo(() => removeFromQueue([it.id])), { disabled: it.status === "downloading" });
  node.appendChild(actions);
  return node;
}

function setBar(bar, it) {
  const indeterminate = isIndeterminate(it, state.phases);
  bar.classList.toggle("indeterminate", indeterminate);
  bar.firstChild.style.width = indeterminate ? "100%" : `${Math.max(0, Math.min(100, it.progress || 0))}%`;
}

function patchQItem(it) {
  const node = byDataId(".qitem", it.id);
  if (!node) { renderQueue(); return; }
  keepRowFocus(() => updateRow(node, it));
}

/** Update a row in place (the hot path for progress), or rebuild it when its
 *  chips and buttons change. Returns the row to use. */
function updateRow(node, it) {
  if (node.dataset.key !== rowKey(it)) {
    const fresh = renderQItem(it);
    node.replaceWith(fresh);
    return fresh;
  }
  setBar(node.querySelector(".qprogress"), it);
  node.querySelector(".status-verb").textContent = statusText(it);
  const speed = node.querySelector(".qchip-speed");
  const eta = node.querySelector(".qchip-eta");
  const pct = node.querySelector(".qchip-pct");
  if (speed) { speed.textContent = it.speed || ""; speed.hidden = !it.speed; }
  if (eta) { eta.textContent = it.eta ? `eta ${it.eta}` : ""; eta.hidden = !it.eta; }
  if (pct) pct.textContent = `${(it.progress || 0).toFixed(1)}%`;
  return node;
}

async function tryTo(work) {
  try { return await work(); } catch (err) { toast(err.message, "error"); return null; }
}

async function itemAction(action, id) {
  const r = await tryTo(() => post(`/api/queue/${action}`, { id }));
  if (r && r.ok && (action === "retry" || action === "resume-item")) sayIfStopped(1);
}

/** Retry and Resume only put items back in line. */
function sayIfStopped(n) {
  if (n && !state.running) {
    toast(`Back in line. The queue is stopped, so ${n === 1 ? "it waits" : "they wait"} until you start it.`, "notice",
      { action: { label: "Start", run: startQueue } });
  }
}

/** Ask for a move and show it at once. One after the other, so that holding an
 *  arrow key down counts from where the row is by then. */
let moves = Promise.resolve();
function moveInQueue(ids, where) {
  moves = moves.then(() => tryTo(async () => {
    const to = where();
    if (!to) return;
    const { moved, order } = await post("/api/queue/move", { ids, ...to });
    if (!moved) return;
    state.queue = applyQueueEvent(state.queue, { type: "order", order }).queue;
    renderQueue();
    const waiting = state.queue.filter(isWaiting);
    $("#q-said").textContent = `Now ${waiting.findIndex((i) => ids.includes(i.id)) + 1} of ${waiting.length} waiting.`;
  }));
  return moves;
}
const moveUpNext = (ids) => moveInQueue(ids, () => ({ next: true }));
const stepInQueue = (id, by) => moveInQueue([id], () => {
  const before = stepTarget(state.queue, id, by);
  return before === undefined ? null : { before };
});
/** Dragging a ticked row brings the other ticked ones along. */
const dropInQueue = (id, before) => moveInQueue(state.picked.has(id) ? Array.from(state.picked) : [id], () => ({ before }));

const showOptions = (items) => openOptions(items, state);

const startQueue = () => tryTo(() => post("/api/queue/start"));
const downloadNow = () => tryTo(() => post("/api/queue/start", { now: true }));
const holdQueue = () => tryTo(() => post("/api/queue/pause"));

async function putBackAll(which) {
  const r = await tryTo(() => post(`/api/queue/${which}`));
  if (r) sayIfStopped(r.changed);
}
const retryFailed = () => putBackAll("retry-failed");
const resumeAll = () => putBackAll("resume-all");
const pauseAll = () => tryTo(() => post("/api/queue/pause-all"));

function offerUndo(message, undo) {
  toast(message, "", undo ? { action: { label: "Undo", run: () => tryTo(() => post("/api/queue/undo", { undo })) } } : {});
}

/** Throws if the server can't be asked. */
async function removeFromQueue(ids) {
  const { removed, undo } = await post("/api/queue/remove", { ids });
  if (removed) offerUndo(`Removed ${plural(removed, "item")} from the queue.`, undo);
  const left = ids.length - removed;
  if (left) toast(`${plural(left, "item is", "items are")} still downloading. Cancel first, then remove.`, "notice");
}

async function clearFinished() {
  const r = await tryTo(() => post("/api/queue/clear"));
  if (r && r.removed) offerUndo(`Cleared ${plural(r.removed, "finished item")}. The files stay.`, r.undo);
}

/** Go to the queue itself, from wherever you are. */
function showQueue() {
  setView("archive");
  $("#q-title").scrollIntoView({ block: "start" });
  $("#q-title").focus({ preventScroll: true });
}

function setRunning(running, opensAt = null) {
  const start = $("#q-start");
  const hold = $("#q-pause");
  const hadFocus = [start, hold].includes(document.activeElement);
  state.running = running;
  state.opensAt = opensAt;
  start.hidden = running;
  hold.hidden = !running;
  if (hadFocus) (running ? hold : start).focus({ preventScroll: true });
  renderQueueBar();
}

// ---------- live events (SSE) ----------

function setConn(name) {
  const pill = $("#conn-pill");
  pill.dataset.state = name;
  pill.querySelector(".conn-label").textContent =
    name === "live" ? "live" : name === "reconnecting" ? "reconnecting…" : "connecting…";
}

function connectEvents() {
  setConn("connecting");
  const src = new EventSource("/api/events");
  src.onopen = () => setConn("live");
  src.onmessage = (ev) => {
    let payload;
    try { payload = JSON.parse(ev.data); } catch { return; }
    setConn("live");
    handleEvent(payload);
  };
  // EventSource reconnects by itself; show the gap meanwhile.
  src.onerror = () => { if (src.readyState !== EventSource.OPEN) setConn("reconnecting"); };
}

function announce(it) {
  const title = it.title || it.video_id;
  if (it.status === "completed") notify("Downloaded", title, it.id);
  else if (it.status === "failed") notify("Download failed", `${title} — ${it.message || "see its log"}`, it.id);
  const { remaining } = queueStats(state.queue);
  if (state.remainingBefore > 0 && remaining === 0) {
    const { done, failed } = queueStats(state.queue);
    if (done && !failed) blossomBurst(24);
    notify("Queue finished", `${plural(done, "download")} complete${failed ? `, ${failed} failed` : ""}.`, "queue");
  }
}

/** Remember on the cards that these items are now (or no longer) on disk. */
function setDownloaded(items, on) {
  if (!items.length) return;
  const keys = new Set(items.map(itemKey));
  for (const v of [...state.videos, ...state.allVideos]) if (keys.has(itemKey(v))) v.downloaded = on;
}

function handleEvent(payload) {
  state.remainingBefore = queueStats(state.queue).remaining;
  const r = applyQueueEvent(state.queue, payload);
  setDownloaded(newlyCompleted(state.queue, r.queue), true);
  state.queue = r.queue;
  updateTitle(state.queue);
  if (r.redraw === "item") {
    patchQItem(r.item);
    renderQueueStats();
    if (r.statusChanged) {
      renderQueueTools();
      syncCards();
      announce(r.item);
    }
  } else if (r.redraw) {
    renderQueue();
    syncCards();
  }
  switch (payload.type) {
    case "snapshot":
      if (typeof payload.running === "boolean") setRunning(payload.running, payload.opens_at);
      break;
    case "state":
      // The authoritative running flag. (Never inferred from progress: an
      // in-flight download keeps reporting after Hold is clicked.)
      setRunning(!!payload.running, payload.opens_at);
      break;
    case "settings":
      applySettingFields(payload);
      break;
    case "library":
      if (payload.gone) {             // deleted there: it can be queued here again
        setDownloaded([payload.gone], false);
        syncCards();
      }
      onLibraryChanged();
      break;
    case "notice":
      toast(payload.message);
      notify("Chive", payload.message, "notice");
      break;
    case "disk":
      if (payload.low) {
        const message = payload.held
          ? "Not enough disk space — the queue is on hold. Free some space, then press Start."
          : "Low disk space at the destination — downloads may stop.";
        toast(message, "error");
        if (payload.held) notify("Chive", message, "disk");
        checkHealth();
      }
      break;
  }
}

// ---------- views: Archive ⇄ Library ----------

function setView(view, { focus = false } = {}) {
  const library = view === "library";
  $("#view-archive").hidden = library;
  $("#view-library").hidden = !library;
  for (const tab of document.querySelectorAll(".view-tabs [role=tab]")) {
    const on = tab.dataset.view === view;
    tab.classList.toggle("active", on);
    tab.setAttribute("aria-selected", on ? "true" : "false");
    tab.tabIndex = on ? 0 : -1;
    if (on && focus) tab.focus();
  }
  if (library) showLibrary();
  const hash = library ? "#library" : "";
  if (location.hash !== hash) history.replaceState(null, "", hash || location.pathname);
}

function bindViews() {
  const tabs = Array.from(document.querySelectorAll(".view-tabs [role=tab]"));
  tabs.forEach((tab, ix) => {
    tab.addEventListener("click", () => setView(tab.dataset.view));
    tab.addEventListener("keydown", (e) => {
      const delta = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!delta) return;
      e.preventDefault();
      setView(tabs[(ix + delta + tabs.length) % tabs.length].dataset.view, { focus: true });
    });
  });
  window.addEventListener("hashchange", () => setView(location.hash === "#library" ? "library" : "archive"));
  // "/" jumps to the search box of the current view (unless you're typing).
  document.addEventListener("keydown", (e) => {
    if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
    const tag = (e.target && e.target.tagName) || "";
    if (["INPUT", "TEXTAREA", "SELECT"].includes(tag) || e.target.isContentEditable) return;
    if (document.querySelector(".modal-overlay:not([hidden])")) return;
    e.preventDefault();
    if ($("#view-library").hidden) $("#channel-url").focus();
    else focusLibrarySearch();
  });
  setView(location.hash === "#library" ? "library" : "archive");
}

// ---------- theme (light ⇄ dark) ----------

const THEME_COLORS = { dark: "#0f1a13", light: "#ffffff" };

function applyTheme(mode) {
  const light = mode === "light";
  if (light) document.documentElement.setAttribute("data-theme", "light");
  else document.documentElement.removeAttribute("data-theme");
  document.querySelector('meta[name="theme-color"]').setAttribute("content", light ? THEME_COLORS.light : THEME_COLORS.dark);
  const tog = $("#theme-toggle");
  tog.setAttribute("aria-checked", light ? "true" : "false");
  tog.setAttribute("aria-label", light ? "Switch to the dark theme" : "Switch to the light theme");
}

function initTheme() {
  // The inline <head> script set data-theme before paint; this syncs the
  // toggle's aria state and the theme-color meta.
  let stored = null;
  try { stored = localStorage.getItem("theme"); } catch (e) { /* private mode */ }
  const prefersLight = window.matchMedia && matchMedia("(prefers-color-scheme: light)").matches;
  applyTheme(stored || (prefersLight ? "light" : "dark"));
  $("#theme-toggle").addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
    applyTheme(next);
    try { localStorage.setItem("theme", next); } catch (e) { /* private mode */ }
  });
}

// ---------- bindings ----------

function bindSource() {
  $("#scrape-form").addEventListener("submit", (e) => { e.preventDefault(); submitSource(); });
  $("#mode-seg").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
  $("#ignore-shorts").addEventListener("change", (e) => {
    state.ignoreShorts = e.target.checked;
    if (state.wanted.url) load({ page: state.wanted.page });
  });
  for (const [part, by] of [["prev", -1], ["next", 1]]) {
    for (const b of paged(part)) b.addEventListener("click", () => turnPage(by, b));
  }
  for (const b of paged("all")) b.addEventListener("click", selectPage);
  for (const b of paged("none")) b.addEventListener("click", clearPageSelection);
  $("#quick-quality").addEventListener("change", (e) => pickQuick(e.target.value));
  $("#quick-sb").addEventListener("click", () => openSettings("sponsorblock"));
  $("#list-more").addEventListener("click", () => { if (state.listMore) state.listMore(); });

  // Title search (debounced) — whole channel for YouTube, the feed for podcasts.
  $("#grid-filter").addEventListener("input", () => {
    clearTimeout(filterTimer);
    filterTimer = setTimeout(load, 350);
  });
  $("#sort-select").addEventListener("change", (e) => load({ sort: e.target.value }));
  $("#toggle-filters").addEventListener("click", (e) => {
    const adv = $("#advanced-filters");
    adv.hidden = !adv.hidden;
    e.currentTarget.classList.toggle("active", !adv.hidden);
    e.currentTarget.setAttribute("aria-expanded", String(!adv.hidden));
  });
  $("#apply-filters").addEventListener("click", () => load({ filters: typedFilters() }));
  $("#reset-filters").addEventListener("click", () => load({ filters: { ...EMPTY_FILTERS } }));
}

/** Open Settings where it was left, or at a section. */
function openSettings(section) {
  openModal($("#settings-modal"));
  if (section) showSettingsSection(section, { focus: true });
  checkHealth();
}

function bindSettings() {
  const modal = $("#settings-modal");
  initSettingsNav();
  $("#settings-btn").addEventListener("click", () => openSettings());
  $("#settings-close").addEventListener("click", () => closeModal(modal));

  $("#sb-mode-seg").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
    state.sbMode = b.dataset.mode === "mark" ? "mark" : "remove";
    renderSbMode();
    persistChoices();
  }));
  const subs = () => saveSettings({
    subtitles: $("#subs-enabled").checked, subtitle_langs: $("#subs-langs").value.trim() || "en",
    subtitle_auto: $("#subs-auto").checked, subtitle_embed: $("#subs-embed").checked,
  });
  for (const id of ["#subs-enabled", "#subs-langs", "#subs-auto", "#subs-embed"]) $(id).addEventListener("change", subs);

  const embeds = () => saveSettings({
    embed_metadata: $("#embed-metadata").checked, embed_thumbnail: $("#embed-thumbnail").checked,
    embed_chapters: $("#embed-chapters").checked,
  });
  for (const id of ["#embed-metadata", "#embed-thumbnail", "#embed-chapters"]) $(id).addEventListener("change", embeds);
  $("#use-archive").addEventListener("change", (e) => saveSettings({ use_archive: e.target.checked }));
  $("#cookies-browser").addEventListener("change", (e) => saveSettings({ cookies_browser: e.target.value }));
  $("#cookies-file").addEventListener("change", (e) => saveSettings({ cookies_file: e.target.value.trim() }));
  $("#concurrency-input").addEventListener("change", (e) => {
    const v = parseInt(e.target.value, 10);
    if (!Number.isFinite(v)) return;
    const n = Math.max(1, Math.min(state.maxConcurrency, v));
    e.target.value = String(n);
    saveSettings({ concurrency: n });
  });
  $("#auto-retry").addEventListener("change", (e) => saveSettings({ auto_retry: e.target.checked }));
  $("#speed-limit").addEventListener("change", (e) => saveSettings({ speed_limit: Number(e.target.value) || 0 }));
  const hours = () => {
    const [from, to] = [$("#hours-from").value, $("#hours-to").value];
    if (from && to) saveSettings({ hours_limited: $("#hours-limited").checked, hours_from: from, hours_to: to });
  };
  for (const id of ["#hours-limited", "#hours-from", "#hours-to"]) $(id).addEventListener("change", hours);
  $("#dest-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const v = $("#dest-input").value.trim();
    if (v) saveSettings({ download_dir: v }, "Destination updated.");
  });
  $("#update-ytdlp").addEventListener("click", updateYtdlp);
  $("#state-banner-close").addEventListener("click", dismissStateWarning);
  $("#music-keep-full").addEventListener("change", (e) => saveSettings({ music_keep_full: e.target.checked }));
  $("#sync-hours").addEventListener("change", (e) => saveSettings({ podcast_sync_hours: Number(e.target.value) }));
}

function bindFollows() {
  $("#follow-btn").addEventListener("click", () => {
    const kind = following();
    const show = kind.shown();
    if (show) setFollow(show, !kind.list().some((f) => f[kind.id] === show[kind.id]));
  });
  $("#sync-all").addEventListener("click", checkForNew);
  $("#opml-file").addEventListener("change", (e) => {
    const file = e.target.files && e.target.files[0];
    if (file) importOpml(file);
    e.target.value = "";
  });
}

function bindQueue() {
  $("#q-start").addEventListener("click", startQueue);
  $("#q-pause").addEventListener("click", holdQueue);
  $("#q-clear").addEventListener("click", clearFinished);
  $("#q-retry-failed").addEventListener("click", retryFailed);
  $("#q-pause-all").addEventListener("click", pauseAll);
  $("#q-resume-all").addEventListener("click", resumeAll);
  $("#q-remove-picked").addEventListener("click", () => tryTo(() => removeFromQueue(Array.from(state.picked))));
  $("#q-next-picked").addEventListener("click", () => moveUpNext(Array.from(state.picked)));
  $("#q-options-picked").addEventListener("click", () => showOptions(pickedItems()));
  initQueueOptions();
  initQueueDrag($("#queue-list"), { move: dropInQueue, step: stepInQueue });
  $("#q-all").addEventListener("change", (e) => {
    state.picked = new Set(e.target.checked ? state.queue.map((i) => i.id) : []);
    for (const row of document.querySelectorAll("#queue-list .qitem")) {
      row.querySelector('[data-action="pick"]').checked = e.target.checked;
    }
    renderQueueTools();
  });
  $("#qb-show").addEventListener("click", showQueue);
  $("#qb-go").addEventListener("click", () =>
    ({ start: startQueue, now: downloadNow, hold: holdQueue, resume: resumeAll, retry: retryFailed })[barAction]?.());
}

async function init() {
  initTheme();
  document.documentElement.dataset.mode = state.mode;
  initModals();
  initLogViewer();
  initLibrary();
  initNotifications();
  bindSource();
  bindSettings();
  bindFollows();
  bindQueue();
  bindViews();
  initEasterEggs();
  freshEmptyLine();
  try { applySettings(await api("/api/settings")); } catch (err) { toast("Could not load settings.", "error"); }
  connectEvents();
  checkHealth();
  // Re-check the toolchain so installing yt-dlp/ffmpeg mid-session clears
  // the warning without a reload (versions are cached server-side).
  setInterval(checkHealth, 30000);
  window.addEventListener("focus", checkHealth);
}

document.addEventListener("DOMContentLoaded", init);
