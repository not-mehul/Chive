// The Library's player: goes on where you stopped, and then to the next file.

import { post } from "./api.js";
import { $, el, toast } from "./dom.js";
import { fmtDuration } from "./format.js";
import { closeModal, openModal } from "./modal.js";

const REPORT_EVERY = 10;            // seconds of playing
const AUTOPLAY_KEY = "chive-play-on";

export const fileUrl = (rel) => `/api/library/file?path=${encodeURIComponent(rel)}`;

/** Where playing a list should begin: at what you stopped in last, else after
 *  the last one you finished, else at the first. */
export function resumeIndex(items) {
  const last = items.reduce((best, it, ix) => (it.played_at && (best < 0 || it.played_at > items[best].played_at) ? ix : best), -1);
  if (last < 0) return 0;
  if (items[last].position > 0) return last;
  return items[last].played && last + 1 < items.length ? last + 1 : 0;
}

let now = null;       // what is on: { items, ix, media, started, told, onDone }

/** Tell the server how far it is; the item remembers too. */
function report() {
  if (!now || !now.started) return Promise.resolve();
  const { media, items, ix } = now;
  const it = items[ix];
  now.told = media.currentTime;
  const body = { path: it.path, position: media.currentTime, duration: isFinite(media.duration) ? media.duration : null };
  return post("/api/library/position", body, { keepalive: true }).then((r) => Object.assign(it, r)).catch(() => {});
}

function show(ix) {
  const { items } = now;
  const it = items[ix];
  report();
  if (now.media) stop(now.media);
  const media = el(it.kind === "video" ? "video" : "audio",
    { src: fileUrl(it.path), controls: true, autoplay: true, preload: "metadata", playsinline: true });
  const mine = Object.assign(now, { ix, media, started: false, told: 0 });
  const isOn = () => now === mine && now.media === media;
  const note = el("p", { class: "hint player-meta" }, [it.collection, it.artist].filter(Boolean).join(" · "));

  media.addEventListener("loadedmetadata", () => {
    if (!isOn()) return;
    if (it.position > 0 && it.position < media.duration) {
      media.currentTime = it.position;
      const again = el("button", { type: "button", class: "link-btn", onclick: () => { media.currentTime = 0; again.remove(); } },
        `Went on at ${fmtDuration(it.position)}. Start over`);
      note.after(again);
    }
    now.started = true;
  }, { once: true });
  media.addEventListener("timeupdate", () => { if (isOn() && Math.abs(media.currentTime - now.told) >= REPORT_EVERY) report(); });
  media.addEventListener("pause", () => { if (isOn() && !media.ended) report(); });
  media.addEventListener("ended", () => {
    if (!isOn()) return;
    report();
    if ($("#player-on").checked && ix + 1 < items.length) show(ix + 1);
  });
  media.addEventListener("error", () => {
    if (isOn()) note.after(el("p", { class: "hint is-error" },
      "This browser can't play that format. Use “Save a copy” to open it in another player."));
  }, { once: true });

  const cover = it.cover ? fileUrl(it.cover) : it.kind !== "video" && it.thumbnail;
  $("#player-body").replaceChildren(...[cover && el("img", { class: "player-cover", src: cover, alt: "" }), media, note].filter(Boolean));
  $("#player-title").textContent = it.title;
  $("#player-place").textContent = items.length > 1 ? `${ix + 1} of ${items.length}` : "";
  $("#player-nav").hidden = items.length < 2;
  $("#player-prev").disabled = ix === 0;
  $("#player-next").disabled = ix + 1 >= items.length;
  $("#player-next").title = ix + 1 < items.length ? `Next: ${items[ix + 1].title}` : "";
}

function stop(media) {
  media.pause();
  media.removeAttribute("src");
  media.load();
}

/** Play `items[ix]`, then the ones after it. When the player has closed and its
 *  position is saved, `onDone(item)` hears which one was on. */
export function play(items, ix, onDone) {
  now = { items, ix, media: null, started: false, told: 0, onDone };
  show(ix);
  openModal($("#player-modal"), {
    onClose: () => {
      const saved = report();
      const was = now;
      now = null;
      stop(was.media);
      $("#player-body").replaceChildren();
      saved.then(() => was.onDone(was.items[was.ix]));
    },
  });
}

export function initPlayer() {
  $("#player-close").addEventListener("click", () => closeModal($("#player-modal")));
  for (const [id, by] of [["#player-prev", -1], ["#player-next", 1]]) {
    $(id).addEventListener("click", () => { if (now && now.items[now.ix + by]) show(now.ix + by); });
  }
  const on = $("#player-on");
  try { on.checked = localStorage.getItem(AUTOPLAY_KEY) !== "off"; } catch (e) { /* private mode */ }
  on.addEventListener("change", () => {
    try { localStorage.setItem(AUTOPLAY_KEY, on.checked ? "on" : "off"); }
    catch (e) { toast("This browser won't remember that.", "notice"); }
  });
  window.addEventListener("pagehide", report);
}
