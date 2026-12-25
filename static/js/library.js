// The Library view: browse, search, filter, play and delete what's archived,
// file by file or by album, show and channel, plus the local podcast feeds.

import { getJSON, post } from "./api.js";
import { $, ICONS, el, svgEl, syncChildren, toast } from "./dom.js";
import { fmtBytes, fmtDuration, plural } from "./format.js";
import { fileUrl, initPlayer, play, resumeIndex } from "./player.js";

const PAGE = 60;
const SOURCE_LABELS = { "": "All", youtube: "YouTube", podcast: "Podcasts", music: "Music", web: "Web", other: "Other" };
const lib = { q: "", source: "", sort: "recent", items: [], total: 0, counts: {}, stale: true, token: 0,
  show: PAGE,         // how many to list: grows with "Load more"
  grouped: false,     // by album, show and channel…
  group: null,        // …and the one that is open
  data: null };
const VIEW_KEY = "chive-library-view";
const WHOLE = 5000;   // an album or show is listed (and played) as a whole

function isVisible() {
  return !$("#view-library").hidden;
}

/** List the library. `show` is how many items; without it, as many as now, so
 *  a refresh leaves you where you were. */
async function load(show = lib.show) {
  lib.show = show;
  const token = ++lib.token;
  const groups = lib.grouped && !lib.group;
  const params = new URLSearchParams(lib.group ? { folder: lib.group.folder, sort: "collection", limit: WHOLE }
    : { q: lib.q, source: lib.source, sort: lib.sort, offset: 0, limit: show });
  let data;
  try {
    data = await getJSON(`/api/library${groups ? "/groups" : ""}?${params}`);
  } catch (err) {
    if (token === lib.token) toast(`Could not load the library: ${err.message}`, "error");
    return;
  }
  if (token !== lib.token) return;           // a newer request superseded this one
  if (lib.group && !data.items.length) { await openGroup(null); return; }      // the last file of it is gone
  lib.data = data;
  lib.items = data.items || [];
  lib.total = data.total;
  lib.counts = data.counts;
  lib.stale = false;
  render(data);
}

const inLibrary = (counts) => Object.values(counts).reduce((a, b) => a + b, 0);

function setBadge(counts) {
  $("#library-count").textContent = String(inLibrary(counts) || "");
}

/** Cards by path: an unchanged item keeps its card, with its image and focus. */
let cards = new Map();
const cardId = (it) => (it.path === undefined ? `group:${it.folder}` : it.path);
function cardFor(it) {
  const key = JSON.stringify(it);
  const known = cards.get(cardId(it));
  return known && known.key === key ? known : { key, node: it.path === undefined ? groupCard(it) : card(it) };
}

const setView = (grouped) => {
  lib.grouped = grouped;
  try { localStorage.setItem(VIEW_KEY, grouped ? "groups" : "files"); } catch (e) { /* private mode */ }
  openGroup(null);
};

/** Open an album, show or channel, or (null) go back to all of them. */
async function openGroup(group) {
  const from = lib.group;
  lib.group = group;
  await load(PAGE);
  if (group) $("#lib-back").focus({ preventScroll: true });
  else if (from) {
    const back = document.querySelector(`.lib-card[data-path="${CSS.escape(cardId(from))}"] .lib-art`);
    if (back) back.focus();
  }
}

function renderGroupHead() {
  const g = lib.group;
  $("#lib-group").hidden = !g;
  $("#lib-toolbar").hidden = $("#lib-sources").hidden = !!g;
  $("#lib-views").querySelectorAll("button").forEach((b) => {
    const on = (b.dataset.view === "groups") === lib.grouped;
    b.classList.toggle("active", on);
    b.setAttribute("aria-checked", on ? "true" : "false");
  });
  if (!g) return;
  $("#lib-group-name").textContent = g.name;
  const seconds = lib.items.reduce((sum, it) => sum + (it.duration || 0), 0);
  $("#lib-group-meta").textContent = [g.artist, plural(lib.items.length, "file"), seconds ? fmtDuration(seconds) : null]
    .filter(Boolean).join(" · ");
  $("#lib-group-play").textContent = lib.items.some((it) => it.played_at) ? "Continue" : "Play all";
}

const groupNoun = (g) => ({ music: ["track", "tracks"], podcast: ["episode", "episodes"] })[g.source]
  || (g.kind === "video" ? ["video", "videos"] : ["file", "files"]);

function groupCard(g) {
  const open = () => openGroup(g);
  return el("article", { class: `lib-card lib-group-card ${g.source === "music" || g.source === "podcast" ? "audio" : "video"}`,
    "data-path": cardId(g) }, [
    el("button", { type: "button", class: "lib-art", title: `Open ${g.name}`, "aria-label": `Open ${g.name}`, onclick: open }, [art(g)]),
    el("div", { class: "lib-body" }, [
      el("h3", { class: "lib-title", title: g.name }, g.name),
      el("div", { class: "lib-meta" }, [g.artist, plural(g.count, ...groupNoun(g)), fmtBytes(g.size)].filter(Boolean).join(" · ")),
      el("div", { class: "lib-foot" }, el("span", { class: `qchip lib-src src-${g.source}` }, SOURCE_LABELS[g.source] || g.source)),
    ]),
  ]);
}

function render(data) {
  const groups = !!data.groups;
  $("#lib-total").textContent = String(lib.total);
  $("#lib-meta").textContent = groups ? "albums, shows & channels" : lib.total === 1 ? "file" : "files";
  $("#lib-size").textContent = data.total_size ? fmtBytes(data.total_size) : "";
  renderSources();
  setBadge(lib.counts);
  renderGroupHead();
  const shown = data.groups || lib.items;
  cards = new Map(shown.map((it) => [cardId(it), cardFor(it)]));
  syncChildren($("#lib-grid"), Array.from(cards.values(), (c) => c.node));
  const empty = $("#lib-empty");
  empty.hidden = shown.length > 0;
  empty.textContent = lib.q || lib.source
    ? "Nothing in your library matches."
    : "Your library is empty — finished downloads appear here.";
  $("#lib-more").hidden = shown.length >= lib.total;
  $("#lib-feeds").hidden = lib.source !== "podcast" || !!lib.group;
  if (!$("#lib-feeds").hidden) loadFeeds();
}

function renderSources() {
  const box = $("#lib-sources");
  const all = inLibrary(lib.counts);
  const hadFocus = box.contains(document.activeElement);
  box.replaceChildren(...Object.entries(SOURCE_LABELS)
    .filter(([id]) => id === "" || lib.counts[id])
    .map(([id, label]) => el("button", {
      type: "button", role: "radio", class: `chip${lib.source === id ? " active" : ""}`,
      "aria-checked": lib.source === id ? "true" : "false",
      onclick: () => { lib.source = id; load(PAGE); },
    }, [label, el("span", { class: "chip-count mono" }, String(id ? lib.counts[id] : all))])));
  if (hadFocus) box.querySelector(".active").focus();
}

function art(it) {
  if (it.cover) return el("img", { src: fileUrl(it.cover), alt: "", loading: "lazy" });
  if (it.thumbnail) return el("img", { src: it.thumbnail, alt: "", loading: "lazy", referrerpolicy: "no-referrer" });
  return el("span", { class: "lib-art-blank" }, [svgEl(it.kind === "video" ? ICONS.play : ICONS.note, 22)]);
}

function card(it) {
  const meta = [
    it.track ? `#${it.track}` : null,
    it.artist && it.artist !== it.collection ? it.artist : null,
    it.collection,
    it.duration ? (it.position ? `${fmtDuration(it.duration - it.position)} left` : fmtDuration(it.duration)) : null,
    fmtBytes(it.size),
  ].filter(Boolean).join(" · ");
  return el("article", { class: `lib-card ${it.kind}`, "data-path": it.path }, [
    el("button", { type: "button", class: "lib-art", title: `Play ${it.title}`, "aria-label": `Play ${it.title}`,
      onclick: () => playFrom(it) }, [art(it), el("span", { class: "lib-play" }, [svgEl(ICONS.play, 18)]),
      it.position && it.duration ? el("span", { class: "lib-progress" }, playedBar(it)) : null]),
    el("div", { class: "lib-body" }, [
      el("h3", { class: "lib-title", title: it.title }, it.title),
      el("div", { class: "lib-meta" }, meta),
      el("div", { class: "lib-foot" }, [
        el("span", { class: `qchip lib-src src-${it.source}` }, SOURCE_LABELS[it.source] || it.source),
        it.played ? el("span", { class: "qchip lib-src" }, "Played") : null,
        el("span", { class: "spacer" }),
        el("button", { type: "button", class: "lib-action", title: "Play", "aria-label": `Play ${it.title}`,
          onclick: () => playFrom(it) }, svgEl(ICONS.play)),
        el("a", { class: "lib-action", href: fileUrl(it.path), download: "", title: "Save a copy",
          "aria-label": `Save a copy of ${it.title}` }, svgEl(ICONS.save)),
        el("button", { type: "button", class: "lib-action danger", title: "Delete from disk",
          "aria-label": `Delete ${it.title}`, onclick: () => remove(it) }, svgEl(ICONS.trash)),
      ]),
    ]),
  ]);
}

function playedBar(it) {
  const bar = el("span", {});
  bar.style.width = `${Math.min(100, (100 * it.position) / it.duration)}%`;
  return bar;
}

/** Play an item, and then what is listed after it. */
function playFrom(it) {
  const items = lib.items.slice();
  play(items, items.indexOf(it), (last) => {
    // The cards say how far you are. If you are back among them, go to that one.
    const among = $("#lib-grid").contains(document.activeElement);
    if (lib.data) render(lib.data);
    const c = document.querySelector(`.lib-card[data-path="${CSS.escape(last.path)}"] .lib-art`);
    if (c && among) c.focus({ preventScroll: true });
  });
}

async function remove(it) {
  if (!confirm(`Delete “${it.title}” from disk?\n\nThis can't be undone. It will also be removed from the download archive, so it can be downloaded again.`)) return;
  try {
    const r = await post("/api/library/delete", { path: it.path });
    toast(`Deleted ${plural(r.removed.length, "file")}.`);
    const ix = lib.items.findIndex((x) => x.path === it.path);
    await load();
    // Its card is gone: carry on from the one that took its place.
    const left = $("#lib-grid").children;
    const next = left[Math.min(ix, left.length - 1)];
    const button = next && (next.querySelector(".lib-action.danger") || next.querySelector(".lib-art"));
    (button || $("#lib-search")).focus({ preventScroll: true });
  } catch (err) {
    toast(err.message, "error");
  }
}

async function loadFeeds() {
  const list = $("#lib-feed-list");
  try {
    const { shows } = await getJSON("/api/library/shows");
    list.replaceChildren(...shows.map((s) => el("div", { class: "lib-feed" }, [
      el("span", { class: "lib-feed-name" }, s.name),
      el("span", { class: "muted mono" }, plural(s.episodes, "episode")),
      el("code", { class: "lib-feed-url mono" }, s.feed_url),
      el("button", {
        type: "button", class: "btn btn-ghost btn-mini",
        onclick: async () => {
          try { await navigator.clipboard.writeText(s.feed_url); toast("Feed URL copied."); }
          catch (e) { toast("Copy failed — select the URL and copy it manually.", "notice"); }
        },
      }, "Copy URL"),
    ])));
    if (!shows.length) list.replaceChildren(el("p", { class: "muted" }, "No archived podcast episodes yet."));
  } catch (err) {
    list.replaceChildren(el("p", { class: "muted" }, err.message));
  }
}

/** Refresh the tab badge, and the view itself if it's showing. */
let refreshTimer = null;
export function onLibraryChanged() {
  lib.stale = true;
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(async () => {
    if (isVisible()) await load();
    else refreshCount();
  }, 400);
}

async function refreshCount() {
  try {
    setBadge((await getJSON("/api/library?limit=1")).counts);
  } catch (e) { /* the badge is cosmetic */ }
}

export function showLibrary() {
  if (lib.stale) load();
}

export async function focusLibrarySearch() {
  if (lib.group) await openGroup(null);
  $("#lib-search").focus();
}

export function initLibrary() {
  let timer = null;
  $("#lib-search").addEventListener("input", (e) => {
    lib.q = e.target.value;
    clearTimeout(timer);
    timer = setTimeout(() => load(PAGE), 250);
  });
  $("#lib-sort").addEventListener("change", (e) => { lib.sort = e.target.value; load(PAGE); });
  $("#lib-more").addEventListener("click", () => load(lib.items.length + PAGE));
  initPlayer();
  try { lib.grouped = localStorage.getItem(VIEW_KEY) === "groups"; } catch (e) { /* private mode */ }
  $("#lib-views").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b) setView(b.dataset.view === "groups");
  });
  $("#lib-back").addEventListener("click", () => openGroup(null));
  $("#lib-group-play").addEventListener("click", () => { if (lib.items.length) playFrom(lib.items[resumeIndex(lib.items)]); });
  refreshCount();
}
