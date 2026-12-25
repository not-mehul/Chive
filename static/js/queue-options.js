// The Options dialog: quality, subtitles and SponsorBlock for one item in the
// queue, or for several at once.

import { post } from "./api.js";
import { $, ICONS, el, svgEl, toast } from "./dom.js";
import { plural } from "./format.js";
import { closeModal, openModal } from "./modal.js";

/** Whether an item can still be given its own options. (Podcasts are saved as
 *  they were published.) */
export const hasOptions = (it) => it.source !== "podcast" && !["downloading", "completed"].includes(it.status);

let ids = [];

/** Fill a list with `options` ([value, label]) and choose what the items have;
 *  where they differ, "Leave as they are". */
function choose(select, options, values, same = new Set(values).size === 1) {
  const all = same ? options : [["", "Leave as they are"], ...options];
  select.replaceChildren(...all.map(([value, label]) => el("option", { value }, label)));
  select.value = same ? values[0] : "";
}

const showCategories = () => { $("#opt-sb-list").hidden = !["remove", "mark"].includes($("#opt-sb").value); };

export function openOptions(items, { qualities, musicFormats, sbOptions, sponsorblock, subtitles }) {
  const them = items.filter(hasOptions);
  if (!them.length) return;
  ids = them.map((i) => i.id);
  $("#options-title").textContent = them.length === 1 ? them[0].title || them[0].video_id : `Options for ${plural(them.length, "item")}`;

  const videos = them.filter((i) => i.source !== "music");
  choose($("#opt-quality"), (videos.length ? qualities : musicFormats).map((q) => [q.id, q.label]), them.map((i) => i.quality));

  $("#opt-subs-row").hidden = !videos.length;
  choose($("#opt-subs"), [["settings", `As in Settings (${subtitles ? "on" : "off"})`], ["on", "On"], ["off", "Off"]],
    (videos.length ? videos : them).map((i) => ({ true: "on", false: "off" })[(i.extra || {}).subtitles] || "settings"));

  const youtube = them.filter((i) => i.source === "youtube");
  $("#opt-sb-row").hidden = !youtube.length;
  const has = (i) => (i.sponsorblock || []).length;
  const modes = youtube.map((i) => (has(i) ? i.sponsorblock_mode || "remove" : "off"));
  choose($("#opt-sb"), [["off", "Off"], ["remove", "Cut segments out"], ["mark", "Mark as chapters"]], modes,
    new Set(youtube.map((i, ix) => `${modes[ix]} ${[...(i.sponsorblock || [])].sort()}`)).size === 1);
  const ticked = new Set((youtube.find(has) || { sponsorblock }).sponsorblock);
  $("#opt-sb-list").replaceChildren(...sbOptions.map(({ id, label: name }) => {
    const input = el("input", { type: "checkbox", id: `opt-sb-${id}`, value: id });
    input.checked = ticked.has(id);
    return el("label", { class: "check", for: input.id }, [input, el("span", { class: "box" }, [svgEl(ICONS.check, 12)]), name]);
  }));
  showCategories();
  if (!youtube.length) $("#opt-sb-list").hidden = true;
  openModal($("#options-modal"));
}

async function save(e) {
  e.preventDefault();
  const changes = {};
  const [quality, subs, sb] = ["#opt-quality", "#opt-subs", "#opt-sb"].map((s) => $(s).value);
  if (quality) changes.quality = quality;
  if (subs && !$("#opt-subs-row").hidden) changes.subtitles = { on: true, off: false }[subs] ?? null;
  if (sb && !$("#opt-sb-row").hidden) {
    changes.sponsorblock = sb === "off" ? []
      : Array.from($("#opt-sb-list").querySelectorAll("input:checked"), (i) => i.value);
    if (sb !== "off") changes.sponsorblock_mode = sb;
  }
  try {
    const { changed } = await post("/api/queue/options", { ids, ...changes });
    closeModal($("#options-modal"));
    if (changed) toast(`Changed ${plural(changed, "item")}.`);
  } catch (err) { toast(err.message, "error"); }
}

export function initQueueOptions() {
  $("#options-form").addEventListener("submit", save);
  $("#opt-sb").addEventListener("change", showCategories);
  for (const id of ["#options-close", "#options-cancel"]) $(id).addEventListener("click", () => closeModal($("#options-modal")));
}
