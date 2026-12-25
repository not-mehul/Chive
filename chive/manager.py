"""The download queue: persistence, worker pool, per-item logs and events.

Thread model: one dispatcher thread starts a worker thread per download (up
to the concurrency setting); `_lock` guards items, settings and process
bookkeeping. Every state change is broadcast to SSE listeners as JSON.
"""

from __future__ import annotations

import json
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import IO, Any

from . import catalog, commands, config, library, music, podcasts, progress, schedule, ytdlp
from .models import FINISHED_STATUSES, SOURCES, QueueItem
from .playback import Playback
from .settings import Settings
from .util import (
    atomic_write_json,
    detached_popen_kwargs,
    disk_free,
    force_kill,
    is_download_link,
    is_web_url,
    load_json_safely,
    terminate_proc,
)

_WINDOWS_CTRL_EXIT = (3221225786, -1073741510)   # 0xC000013A: CTRL_BREAK/CTRL_C
_LISTENER_BUFFER = 512
_DISK_SCAN_TTL = 30
_SAFE_ID_RE = re.compile(r"[\w-]{1,80}")
_UNDO_STEPS = 20
_WAITING = ("pending", "paused")
_NAP = 30.0        # seconds; the clock may jump, so never sleep all the way to a set time


@dataclass
class _Removed:
    """Items taken off the queue together, and the order it had before."""
    token: str
    items: list[QueueItem]
    order: list[str]


class QueueManager:
    def __init__(self, state_file: Path = config.STATE_FILE,
                 item_log_dir: Path = config.ITEM_LOG_DIR,
                 start_dispatcher: bool = True,
                 library_file: Path | None = None) -> None:
        self.state_file = state_file
        self.item_log_dir = item_log_dir
        # The library index lives next to the state file.
        self.library = catalog.LibraryIndex(library_file or state_file.with_name("library.json"))
        self.playback = Playback(state_file.with_name("playback.json"))
        self.seen_episodes = library.SeenEpisodes(state_file.with_name("podcasts-seen.json"))
        self.state_warning: str | None = None
        self._lock = threading.Lock()
        self._persist_lock = threading.Lock()   # snapshot+write as one step
        self._wake = threading.Event()
        self._items: dict[str, QueueItem] = {}
        self._order: list[str] = []
        self._removed: deque[_Removed] = deque()    # for undo; not kept after a restart
        self._settings = Settings()
        self._running = False
        self._held = False          # stopped on purpose, as opposed to never started
        self._hours_off_until = 0.0     # "Download now" passes over the chosen hours once
        self._told_opens_at: float | None = None
        self._shutting_down = False
        self._active_procs: dict[str, subprocess.Popen] = {}
        self._dispatched: set[str] = set()
        self._pausing: set[str] = set()
        self._listeners: list[queue.Queue[str]] = []
        self._listeners_lock = threading.Lock()
        # Per-item log: an in-memory tail mirrored to <item_log_dir>/<id>.log.
        self._logs: dict[str, deque[str]] = {}
        self._log_files: dict[str, IO[str]] = {}
        self._dl_scan: dict[tuple[Path, str], tuple[float, set[str]]] = {}
        self._load()
        if start_dispatcher:
            threading.Thread(target=self._dispatch_loop, daemon=True,
                             name="chive-dispatch").start()

    # ----- persistence ---------------------------------------------------

    def _load(self) -> None:
        data, problem = load_json_safely(self.state_file)
        problems = (problem, self.library.warning, self.seen_episodes.warning, self.playback.warning)
        self.state_warning = " ".join(w for w in problems if w) or None
        self._settings = Settings.from_dict(data)
        for raw in data.get("queue") or []:
            if not isinstance(raw, dict):
                continue
            try:
                item = QueueItem.from_dict(raw, self._settings.last_quality)
            except (KeyError, TypeError, ValueError):
                continue
            if item.id in self._items:
                continue
            self._items[item.id] = item
            self._order.append(item.id)

    def _persist(self) -> None:
        with self._persist_lock:
            with self._lock:
                payload = {"version": config.STATE_VERSION, **self._settings.to_dict(),
                           "queue": [asdict(self._items[i]) for i in self._order]}
            try:
                atomic_write_json(self.state_file, payload)
            except OSError as exc:
                print(f"[chive] could not persist state: {exc}", file=sys.stderr)

    # ----- settings --------------------------------------------------------

    def settings(self) -> dict[str, Any]:
        with self._lock:
            return self._settings.to_dict()

    def settings_copy(self) -> Settings:
        with self._lock:
            return self._settings.copy()

    @property
    def download_dir(self) -> Path:
        with self._lock:
            return self._settings.download_dir

    def update_settings(self, changes: dict[str, Any], broadcast: bool = True) -> dict[str, Any]:
        """Validate and apply `changes`; returns what changed. Raises
        ValueError for a bad value (nothing is applied in that case)."""
        if changes.get("download_dir"):
            try:
                p = Path(str(changes["download_dir"]).strip()).expanduser().resolve()
                p.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ValueError(f"download_dir: {exc}") from None
        with self._lock:
            trial = self._settings.copy()
            changed = trial.update(changes)     # raises before anything applies
            self._settings = trial
            if "download_dir" in changed:
                self._dl_scan.clear()
        if changed:
            if broadcast:
                self._broadcast({"type": "settings", **changed})
            self._persist()
            if any(k.startswith("hours_") for k in changed):
                self._say_state()
            self._wake.set()
        return changed

    def push_history(self, url: str) -> None:
        with self._lock:
            if not self._settings.push_history(url):
                return
            history = list(self._settings.history)
        self._broadcast({"type": "settings", "history": history})
        self._persist()

    # ----- queue mutation ----------------------------------------------------

    def add(self, videos: list[dict[str, Any]], quality: str | None,
            sponsorblock: list[str], sb_mode: str = "remove",
            source: str = "youtube", follow: str | None = None) -> list[QueueItem]:
        """Queue `videos`. `follow` is the followed channel they came from, if
        Chive found them by itself: your own last choices then stay as they are."""
        source = source if source in SOURCES else "youtube"
        clean_sb: list[str] = []
        if source == "podcast":
            quality = config.PODCAST_QUALITY
        elif source == "music":
            # The music format is fixed at queue time, like a video preset.
            quality = self.settings_copy().music_format
        else:
            if quality not in config.QUALITY_PRESETS:
                raise ValueError(f"unknown quality preset: {quality}")
            if source == "youtube":
                clean_sb = [c for c in sponsorblock or [] if c in config.SPONSORBLOCK_CATEGORIES]
        sb_mode = sb_mode if sb_mode in config.SPONSORBLOCK_MODES else "remove"
        added: list[QueueItem] = []
        with self._lock:
            # Dedup against non-completed items: a failed/cancelled one should
            # be re-run via Retry; a completed one may be queued again.
            existing = {_identity(it.source, it.video_id, it.collection)
                        for it in self._items.values() if it.status != "completed"}
            for v in videos:
                if not isinstance(v, dict):
                    continue
                vid = v.get("video_id") or v.get("id")
                if not vid or not isinstance(vid, str):
                    continue
                url = v.get("url") or (f"https://www.youtube.com/watch?v={vid}"
                                       if source == "youtube" else None)
                # Links come from feeds and sites: never pass on anything that
                # isn't an address (podcast audio is always a web link).
                if not (is_web_url(url) if source == "podcast" else is_download_link(url)):
                    continue
                extra: dict[str, Any] = {}
                collection = None
                if source == "podcast":
                    extra = podcasts.item_extra(v)
                    collection = extra["tags"]["album"]
                elif source == "music":
                    extra = music.item_extra(v)
                    collection = extra["tags"]["album"]
                identity = _identity(source, vid, collection)
                if identity in existing:
                    continue
                if follow:
                    extra["follow"] = follow
                if v.get("force") is True:      # "Download again"
                    extra["force"] = True
                item = QueueItem(
                    id=str(uuid.uuid4()), video_id=vid, url=url,
                    title=v.get("title") or vid, thumbnail=v.get("thumbnail"),
                    duration=v.get("duration"), quality=quality,
                    sponsorblock=clean_sb, sponsorblock_mode=sb_mode, source=source,
                    collection=collection, extra=extra,
                )
                self._items[item.id] = item
                self._order.append(item.id)
                existing.add(identity)
                added.append(item)
        if source == "podcast" or follow:
            self.seen_episodes.add(_seen_keys(added))
        if added:
            # One event per batch — queueing a 500-episode feed must not send
            # 500 events (each a full client re-render; overflowing buffers).
            self._broadcast({"type": "queued", "items": [asdict(i) for i in added]})
            if source == "youtube" and not follow:
                self.update_settings({"last_quality": quality, "last_sponsorblock": clean_sb,
                                      "last_sb_mode": sb_mode}, broadcast=False)
            self._persist()
            self._wake.set()
        return added

    def remove(self, item_id: str) -> bool:
        return self.remove_many([item_id])[0] == 1

    def remove_many(self, item_ids: Iterable[str]) -> tuple[int, str | None]:
        """Take items off the queue, except any that are downloading. Returns
        how many went, and what to give `undo` to bring them back."""
        wanted = set(item_ids)
        return self._take_off(lambda it: it.id in wanted and it.status != "downloading")

    def clear_finished(self) -> tuple[int, str | None]:
        return self._take_off(lambda it: it.status in FINISHED_STATUSES, forget_failed=True)

    def _take_off(self, goes: Callable[[QueueItem], bool],
                  forget_failed: bool = False) -> tuple[int, str | None]:
        with self._lock:
            # (A worker about to start one of these checks that it is still here.)
            items = [it for it in map(self._items.get, self._order) if goes(it)]
            if not items:
                return 0, None
            batch = _Removed(uuid.uuid4().hex, items, list(self._order))
            for it in items:
                del self._items[it.id]
            self._order = [i for i in self._order if i in self._items]
            self._removed.append(batch)
            expired = [self._removed.popleft()] if len(self._removed) > _UNDO_STEPS else []
        for old in expired:
            self._forget_removed(old)
        for it in items:
            self._close_item_log(it.id)
        if forget_failed:
            # What failed may be tried again at the next check of its show or channel.
            self.seen_episodes.forget(_seen_keys(i for i in items if i.status == "failed"))
        self._broadcast({"type": "cleared", "ids": [i.id for i in items]})
        self._persist()
        return len(items), batch.token

    def undo(self, token: str) -> int | None:
        """Put removed items back where they were. None when it is too late;
        anything queued again in the meantime is left out."""
        with self._lock:
            batch = next((b for b in self._removed if b.token == token), None)
            if batch is None:
                return None
            self._removed.remove(batch)
            queued = {_identity(it.source, it.video_id, it.collection)
                      for it in self._items.values() if it.status != "completed"}
            back = {it.id: it for it in batch.items if it.status == "completed"
                    or _identity(it.source, it.video_id, it.collection) not in queued}
            self._items.update(back)
            self._order = _put_back(self._order, back, batch.order)
            for later in self._removed:         # they too may be undone, in any order
                later.order = _put_back(later.order, set(back).difference(later.order), batch.order)
            left_out = [it for it in batch.items if it.id not in back]
            restored = [asdict(it) for it in back.values()]
            order = list(self._order)
        self._forget_removed(_Removed(token, left_out, []))
        if back:
            self.seen_episodes.add(_seen_keys(back.values()))
            self._broadcast({"type": "restored", "items": restored, "order": order})
            self._persist()
            self._wake.set()
        return len(back)

    def _forget_removed(self, batch: _Removed) -> None:
        """These can't come back any more: drop their logs too."""
        for it in batch.items:
            with self._lock:
                self._logs.pop(it.id, None)
            self._delete_log_file(it.id)

    def set_options(self, item_ids: Iterable[str], changes: dict[str, Any]) -> int:
        """Give items that aren't running or done their own `quality`,
        `sponsorblock`, `sponsorblock_mode` and `subtitles` (None: as in
        Settings), as far as each applies to them. Returns how many changed."""
        wanted = set(item_ids)
        quality, sb = changes.get("quality"), changes.get("sponsorblock")
        mode, subtitles = changes.get("sponsorblock_mode"), changes.get("subtitles")
        if quality is not None and quality not in config.QUALITY_PRESETS:
            raise ValueError(f"unknown quality preset: {quality}")
        if sb is not None and (not isinstance(sb, list)
                               or any(c not in config.SPONSORBLOCK_CATEGORIES for c in sb)):
            raise ValueError("unknown SponsorBlock category")
        if mode is not None and mode not in config.SPONSORBLOCK_MODES:
            raise ValueError(f"unknown SponsorBlock mode: {mode}")
        if subtitles not in (None, True, False):
            raise ValueError("subtitles must be true, false or null")
        snaps = []
        with self._lock:
            for it in map(self._items.get, self._order):
                if it.id not in wanted or it.status in ("downloading", "completed"):
                    continue
                before = asdict(it)
                offered = _offered(it.source)
                if quality in offered and quality != it.quality:
                    it.quality = quality
                    it.progress = 0.0           # another format starts from the beginning
                    it.total_bytes = it.downloaded_bytes = None
                if it.source == "youtube":
                    it.sponsorblock = it.sponsorblock if sb is None else list(sb)
                    it.sponsorblock_mode = mode or it.sponsorblock_mode
                if "subtitles" in changes and it.source in ("youtube", "web"):
                    it.extra.pop("subtitles", None)
                    if subtitles is not None:
                        it.extra["subtitles"] = subtitles
                if asdict(it) != before:
                    snaps.append(asdict(it))
        self._changed(snaps)
        return len(snaps)

    def move(self, item_ids: Iterable[str], before: str | None = None, up_next: bool = False) -> int:
        """Move waiting items, in the order they have, to just `before` another
        one (None: to the end), or `up_next`: ahead of everything that waits.
        Returns how many there were to move."""
        wanted = set(item_ids)
        with self._lock:
            def waits(iid: str) -> bool:
                return self._items[iid].status in _WAITING

            old = self._order
            moving = [i for i in old if i in wanted and waits(i)]
            going = set(moving)
            rest = [i for i in old if i not in going]
            if up_next:
                at = next((n for n, i in enumerate(rest) if waits(i)), None)
                if at is None:      # nothing else is waiting
                    return len(moving)
            elif before is None:
                at = len(rest)
            elif before in old:     # dropped on one that moves too: on what follows it
                after = [i for i in old[old.index(before):] if i not in going]
                at = rest.index(after[0]) if after else len(rest)
            else:
                return 0
            self._order = order = rest[:at] + moving + rest[at:]
            if order == old:
                return len(moving)
            self._broadcast({"type": "order", "order": order})      # (in here: the last one must win)
        self._persist()
        return len(moving)

    def retry(self, item_id: str) -> bool:
        """Try again now, also when it would by itself later."""
        return self._requeue(lambda it: it.id == item_id
                             and (it.status in {"failed", "cancelled"} or it.retry_at() > 0)) == 1

    def retry_failed(self) -> int:
        """Put every failed download back in line (not the ones you cancelled)."""
        return self._requeue(lambda it: it.status == "failed")

    def resume_item(self, item_id: str) -> bool:
        return self._requeue(lambda it: it.id == item_id and it.status == "paused") == 1

    def resume_all(self) -> int:
        return self._requeue(lambda it: it.status == "paused")

    def _requeue(self, goes: Callable[[QueueItem], bool]) -> int:
        with self._lock:
            items = [it for it in map(self._items.get, self._order) if goes(it)]
            for it in items:
                it.extra.pop("retry", None)
                if it.status == "paused":
                    # Keep the last percent so the bar holds its place until yt-dlp
                    # reports progress off the .part file, instead of snapping to 0%.
                    it.message = "Resuming"
                else:
                    # The failed attempt's log is kept; the next run appends below it.
                    it.progress = 0.0
                    it.message = it.started_at = None
                it.status = "pending"
                it.reset_transfer()
                it.finished_at = None
            snaps = [asdict(it) for it in items]
        self._changed(snaps)
        if snaps:
            self._wake.set()
        return len(snaps)

    def _changed(self, snaps: list[dict[str, Any]]) -> None:
        """Tell the page and save, once however many items changed."""
        if len(snaps) == 1:
            self._broadcast({"type": "update", "item": snaps[0]})
        elif snaps:
            self._broadcast({"type": "updated", "items": snaps})
        if snaps:
            self._persist()

    def cancel_item(self, item_id: str) -> bool:
        with self._lock:
            proc = self._active_procs.get(item_id)
        return terminate_proc(proc) if proc is not None else False

    def pause_item(self, item_id: str) -> bool:
        return self._pause(lambda it: it.id == item_id) == 1

    def pause_all(self) -> int:
        """Pause everything waiting or downloading. (Hold lets the download in
        progress finish; this stops it.)"""
        return self._pause(lambda it: True)

    def _pause(self, goes: Callable[[QueueItem], bool]) -> int:
        launching = 0
        with self._lock:
            snaps, procs = [], []
            for it in filter(goes, map(self._items.get, self._order)):
                proc = self._active_procs.get(it.id)
                if proc is not None:
                    self._pausing.add(it.id)
                    procs.append(proc)
                elif it.status == "downloading" and it.id in self._dispatched:
                    self._pausing.add(it.id)    # still launching: stopped as soon as it runs
                    launching += 1
                elif it.status == "pending":
                    it.status, it.message = "paused", "Paused"
                    snaps.append(asdict(it))
        stopped = sum([terminate_proc(p) for p in procs])
        self._changed(snaps)
        return len(snaps) + launching + stopped

    def start(self, now: bool = False) -> None:
        """Start the queue; with `now`, without waiting for the chosen hours."""
        with self._lock:
            self._running, self._held = True, False
            if now:
                self._hours_off_until = self._opens_at() or 0.0
        self._say_state()
        self._wake.set()

    def _opens_at(self) -> float | None:
        """When downloads may start again; None if they may now (caller holds lock)."""
        s = self._settings
        if not s.hours_limited or time.time() < self._hours_off_until:
            return None
        return schedule.opens_at(s.hours_from, s.hours_to)

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {"running": self._running, "opens_at": self._opens_at()}

    def _say_state(self) -> None:
        state = self.state()
        with self._lock:
            self._told_opens_at = state["opens_at"]
        self._broadcast({"type": "state", **state})

    def start_unless_held(self) -> bool:
        """Start on Chive's own initiative: not if the user, or a full disk,
        put the queue on hold. (Never started at all doesn't count as held.)"""
        with self._lock:
            if self._held:
                return False
        self.start()
        return True

    def pause(self) -> None:
        with self._lock:
            self._running, self._held = False, True
            self._hours_off_until = 0.0
        self._say_state()

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [asdict(self._items[i]) for i in self._order]

    def order(self) -> list[str]:
        with self._lock:
            return list(self._order)

    def item(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            it = self._items.get(item_id)
            return asdict(it) if it else None

    # ----- already-downloaded detection ----------------------------------------

    def downloaded_ids(self, source: str = "youtube") -> set[str]:
        """Ids `source` already has in the current download folder: files that
        are really there (a cached look at finished items, the library index
        and "[<id>]" file names) plus, when it is in use, the download archive.
        Per source: having a video doesn't mean having its album."""
        with self._lock:
            finished = [(it.video_id, _output_paths(it)) for it in self._items.values()
                        if it.status == "completed" and it.source == source]
            folder = self._settings.download_dir
            use_archive = self._settings.use_archive and source in ("youtube", "web")
            scan = self._dl_scan.get((folder, source))
        if scan and time.time() - scan[0] < _DISK_SCAN_TTL:
            disk = scan[1]
        else:
            disk = self.library.ids(folder, source)
            if source == "youtube":
                disk |= library.scan_video_ids(folder)
            disk |= {vid for vid, paths in finished
                     if any(catalog.rel_of(folder, p) and Path(p).exists() for p in paths)}
            with self._lock:
                self._dl_scan[(folder, source)] = (time.time(), disk)
        return disk | library.archive_ids(folder) if use_archive else disk

    def podcast_downloaded(self, collection: str, episodes: list[dict[str, Any]]) -> set[str]:
        folder = self.download_dir / library.safe_segment(collection or "Podcasts")
        recorded = self.library.ids(self.download_dir, "podcast", collection)
        return (library.podcast_downloaded(folder, episodes)
                | {e["video_id"] for e in episodes if e.get("video_id") in recorded})

    # ----- per-item logs -------------------------------------------------------

    def _log_path(self, item_id: str) -> Path | None:
        # Ids are uuids we mint, but restored state is user-editable JSON —
        # never let an id become a path traversal.
        if not _SAFE_ID_RE.fullmatch(item_id or ""):
            return None
        return self.item_log_dir / f"{item_id}.log"

    def _open_item_log(self, item_id: str) -> None:
        path = self._log_path(item_id)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a", encoding="utf-8")  # noqa: SIM115 — closed in _close_item_log
        except OSError as exc:
            print(f"[chive] could not open item log: {exc}", file=sys.stderr)
            return
        with self._lock:
            old = self._log_files.pop(item_id, None)
            self._log_files[item_id] = fh
        if old is not None:
            old.close()

    def _close_item_log(self, item_id: str) -> None:
        with self._lock:
            fh = self._log_files.pop(item_id, None)
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass

    def _delete_log_file(self, item_id: str) -> None:
        self._close_item_log(item_id)
        path = self._log_path(item_id)
        if path is not None:
            path.unlink(missing_ok=True)

    def _log_line(self, item_id: str, line: str) -> None:
        with self._lock:
            buf = self._logs.setdefault(item_id, deque(maxlen=config.LOG_MAX_LINES))
            buf.append(line)
            fh = self._log_files.get(item_id)
            if fh is not None:
                try:
                    fh.write(line + "\n")
                    fh.flush()
                except (OSError, ValueError):
                    pass

    def get_log(self, item_id: str) -> list[str] | None:
        """The item's log — from memory this session, else from disk (logs
        outlive a restart). None when nothing was ever logged."""
        with self._lock:
            buf = self._logs.get(item_id)
            if buf is not None:
                return list(buf)
        path = self._log_path(item_id)
        if path is None or not path.is_file():
            return None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                return [ln.rstrip("\n") for ln in deque(fh, maxlen=config.LOG_MAX_LINES)]
        except OSError:
            return None

    def _open_debug_log(self, item: QueueItem, cmd: list[str]) -> IO[str] | None:
        """With CHIVE_DEBUG, record every raw output line with a wall-clock
        offset, so streaming cadence (vs one end-of-run flush) is visible."""
        if not config.DEBUG:
            return None
        try:
            config.DEBUG_LOG_DIR.mkdir(parents=True, exist_ok=True)
            safe_vid = re.sub(r"[^\w.-]", "_", item.video_id)[:40]
            path = config.DEBUG_LOG_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe_vid}.log"
            fh = open(path, "w", encoding="utf-8")  # noqa: SIM115 — closed by _process
            fh.write(f"# title: {item.title}\n# quality: {item.quality}\n")
            fh.write("# cmd: " + " ".join(cmd) + "\n")
            fh.write("# Each line is prefixed with seconds since the process started.\n\n")
            fh.flush()
            print(f"[chive] debug log → {path}", file=sys.stderr)
            return fh
        except OSError as exc:
            print(f"[chive] could not open debug log: {exc}", file=sys.stderr)
            return None

    # ----- SSE listeners -------------------------------------------------------

    def listen(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=_LISTENER_BUFFER)
        with self._listeners_lock:
            self._listeners.append(q)
        return q

    def library_changed(self, gone: dict[str, Any] | None = None) -> None:
        """Files were added/removed outside a download (e.g. a library delete).
        `gone` names an item that is no longer there at all."""
        with self._lock:
            self._dl_scan.clear()
        self._broadcast({"type": "library", **({"gone": gone} if gone else {})})

    def notify(self, message: str) -> None:
        """A user-facing notice (toast / desktop notification in the UI)."""
        self._broadcast({"type": "notice", "message": message})

    def drop(self, q: queue.Queue[str]) -> None:
        with self._listeners_lock:
            if q in self._listeners:
                self._listeners.remove(q)

    def _broadcast(self, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, default=str)
        with self._listeners_lock:
            listeners = list(self._listeners)
        for q in listeners:
            try:
                q.put_nowait(data)
            except queue.Full:
                # A slow listener (background tab): evict the OLDEST event so
                # the newest survives — crucially terminal status updates,
                # whose loss would leave a row stuck mid-download.
                try:
                    q.get_nowait()
                    q.put_nowait(data)
                except (queue.Empty, queue.Full):
                    pass

    # ----- dispatcher + workers ------------------------------------------------

    def _next_item(self) -> QueueItem | None:
        """Claim the next pending item if a slot is free (caller holds lock)."""
        if not self._running or self._shutting_down:
            return None
        if len(self._active_procs) + len(self._dispatched) >= self._settings.concurrency:
            return None
        if self._opens_at() is not None:
            return None
        now = time.time()
        for iid in self._order:
            it = self._items[iid]
            if (it.status == "pending" and it.retry_at() <= now
                    and iid not in self._active_procs and iid not in self._dispatched):
                self._dispatched.add(iid)
                return it
        return None

    def _nap(self) -> float | None:
        """How long the dispatcher may sleep: until something is due, if it is."""
        with self._lock:
            if not self._running:
                return None
            now = time.time()
            due = [it.retry_at() for it in self._items.values() if it.retry_at() > now]
            if self._settings.hours_limited:
                due.append(self._opens_at() or now + _NAP)      # …or until the hours end
            return min(max(min(due) - now, 0.05), _NAP) if due else None

    def _announce_hours(self) -> None:
        """Tell the page when the hours begin or end."""
        with self._lock:
            changed = self._running and self._opens_at() != self._told_opens_at
        if changed:
            self._say_state()

    def _dispatch_loop(self) -> None:
        while True:
            self._wake.wait(self._nap())
            self._wake.clear()
            self._announce_hours()
            while True:
                with self._lock:
                    item = self._next_item()
                if item is None:
                    break
                threading.Thread(target=self._process, args=(item,), daemon=True,
                                 name=f"chive-dl-{item.id[:8]}").start()

    def build_command(self, item: QueueItem) -> list[str]:
        return commands.build_command(item, self.settings_copy())

    def _process(self, item: QueueItem) -> None:
        """Run one download, whatever happens: an unexpected error must fail the
        item, not leave it "downloading" and holding a slot for good."""
        try:
            self._download(item)
        except Exception as exc:
            traceback.print_exc()
            with self._lock:
                proc = self._active_procs.pop(item.id, None)
                self._pausing.discard(item.id)
            if proc is not None:
                force_kill(proc)
                proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
            self._fail_before_start(item, f"Unexpected error: {exc or exc.__class__.__name__}")

    def _hold_for_disk_space(self, item: QueueItem, free: int) -> None:
        """Too little space to start: stop the queue and leave the item waiting,
        rather than failing everything behind it one by one."""
        with self._lock:
            self._dispatched.discard(item.id)
            already_held, self._running, self._held = not self._running, False, True
        if already_held:        # another worker noticed first
            return
        self._say_state()
        self._broadcast({"type": "disk", "free_bytes": free, "low": True, "held": True})

    def _download(self, item: QueueItem) -> None:
        # Refuse to start when critically low on space — a failed write
        # halfway through is worse than not starting.
        free = disk_free(self.download_dir)
        if free is not None and free < config.DISK_HARD_MIN:
            self._hold_for_disk_space(item, free)
            return
        with self._lock:
            if self._items.get(item.id) is not item or item.status != "pending":
                # Removed or paused since it was picked: give the slot back.
                self._dispatched.discard(item.id)
                self._wake.set()
                return
            item.status = "downloading"
            item.started_at = time.time()
        self._begin_item_log(item)
        self._broadcast({"type": "update", "item": asdict(item)})

        cmd = self.build_command(item)
        self._log_line(item.id, "$ " + " ".join(cmd))
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                encoding="utf-8", errors="replace",
                env=ytdlp.download_env(), **detached_popen_kwargs())
        except OSError as exc:
            msg = "yt-dlp not found on PATH" if isinstance(exc, FileNotFoundError) else str(exc)
            self._fail_before_start(item, msg)
            return
        with self._lock:
            self._dispatched.discard(item.id)
            if self._shutting_down:          # raced with shutdown(): no orphans
                force_kill(proc)
                proc.wait()
                proc.stdout.close()
                return
            self._active_procs[item.id] = proc
            pause_now = item.id in self._pausing
        if pause_now:
            terminate_proc(proc)

        outcome = self._consume_output(item, proc, cmd)
        rc = proc.wait()
        with self._lock:
            self._active_procs.pop(item.id, None)
            paused = item.id in self._pausing
            self._pausing.discard(item.id)
            shutting_down = self._shutting_down
        if shutting_down:
            # Leave the item as-is: it is restored as pending on the next
            # launch and resumes from its .part file.
            self._log_line(item.id, "[chive] server shutting down — will resume on next launch")
            self._close_item_log(item.id)
            return
        if paused and rc != 0:          # with 0 it had finished before the pause arrived
            self._end_item(item, "paused", "Paused — partial file kept for resume")
        elif rc == 0 and outcome == progress.ARCHIVED:
            self._end_item(item, "completed", "Skipped — already in archive")
        elif rc == 0 and outcome == progress.ON_DISK:
            self._end_item(item, "completed", "Already on disk")
        elif rc == 0:
            self._end_item(item, "completed", "Saved")
        elif rc < 0 or (config.IS_WINDOWS and rc in _WINDOWS_CTRL_EXIT):
            self._end_item(item, "cancelled", "Stopped")
        elif outcome != progress.NETWORK or not self._try_again_later(item):
            self._end_item(item, "failed", item.message or f"yt-dlp exited {rc}")
        self._wake.set()

    def _try_again_later(self, item: QueueItem) -> bool:
        """Put an item back in line for a later try. False once it had them all."""
        with self._lock:
            retry = item.extra.get("retry")
            count = retry.get("count", 0) if isinstance(retry, dict) else 0
            if not self._settings.auto_retry or count >= len(schedule.RETRY_DELAYS):
                return False
            at = time.time() + schedule.RETRY_DELAYS[count]
            item.extra["retry"] = {"count": count + 1, "at": at}
            item.status = "pending"
            item.reset_transfer()
            snap = asdict(item)
        self._log_line(item.id, f"=== {item.message} — trying again at "
                                f"{time.strftime('%H:%M', time.localtime(at))}")
        self._close_item_log(item.id)
        self._changed([snap])
        return True

    def _consume_output(self, item: QueueItem, proc: subprocess.Popen, cmd: list[str]) -> str | None:
        """Stream the child's output into progress, events and the log. Returns
        ARCHIVED / ON_DISK when yt-dlp skipped the download, NETWORK when its
        last error was one."""
        outcome: str | None = None
        last_emit = 0.0
        last_sent: tuple[float, str | None] = (-1.0, None)
        logged_step = -1
        debug_fh = self._open_debug_log(item, cmd)
        t0 = time.time()
        assert proc.stdout is not None
        try:
            # readline() rather than iterating: iterator read-ahead can buffer
            # lines, surfacing progress as one 0%→100% jump at the end.
            for raw in iter(proc.stdout.readline, ""):
                line = raw.rstrip("\n").rstrip("\r")
                if debug_fh is not None:
                    try:
                        debug_fh.write(f"[+{time.time() - t0:8.3f}s] {line}\n")
                        debug_fh.flush()
                    except OSError:       # stop debugging; never stop reading
                        try:
                            debug_fh.close()
                        except OSError:
                            pass
                        debug_fh = None
                with self._lock:
                    kind = progress.apply_line(item, line)
                    pct = item.progress
                if kind in (progress.ARCHIVED, progress.ON_DISK, progress.NETWORK):
                    outcome = kind
                elif kind == progress.ERROR and outcome == progress.NETWORK:
                    outcome = None
                if kind == progress.PROGRESS:
                    # Raw progress arrives many times a second; the log gets a
                    # readable summary every 10% instead.
                    step = int(pct // 10)
                    if step < logged_step:
                        logged_step = -1            # a new stream started
                    if step > logged_step:
                        logged_step = step
                        self._log_line(item.id, progress.summary(item))
                elif kind == progress.POSTPROCESS:
                    self._log_line(item.id, "[postprocess] " + line[6:].strip())
                else:
                    self._log_line(item.id, line)
                now = time.time()
                current = (item.progress, item.message)
                if current != last_sent and now - last_emit > 0.15:
                    self._broadcast({"type": "progress", "item": asdict(item)})
                    last_emit, last_sent = now, current
        except Exception as exc:  # keep the worker alive, but leave a trace
            self._log_line(item.id, f"[chive] output reader error: {exc!r}")
        finally:
            if debug_fh is not None:
                debug_fh.close()
            proc.stdout.close()           # otherwise every download leaks its pipe
        if (item.progress, item.message) != last_sent:
            # Let the bar reach its final value before the completion event.
            self._broadcast({"type": "progress", "item": asdict(item)})
        return outcome

    def _begin_item_log(self, item: QueueItem) -> None:
        """Open the log for a new attempt. Earlier attempts (a retry, a resume,
        a previous session) stay above a separator."""
        with self._lock:
            known = item.id in self._logs
        if not known:
            previous = self.get_log(item.id) or []
            with self._lock:
                self._logs.setdefault(item.id, deque(previous, maxlen=config.LOG_MAX_LINES))
        self._open_item_log(item.id)
        with self._lock:
            resuming = bool(self._logs[item.id])
        if resuming:
            self._log_line(item.id, "")
        self._log_line(item.id, f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} · "
                                f"{'resuming' if resuming else 'starting'}: {item.title}")

    def _fail_before_start(self, item: QueueItem, message: str) -> None:
        with self._lock:
            self._dispatched.discard(item.id)
            self._pausing.discard(item.id)
        self._end_item(item, "failed", message)
        self._wake.set()

    def _end_item(self, item: QueueItem, status: str, message: str) -> None:
        self._log_line(item.id, f"=== {status}: {message}")
        self._close_item_log(item.id)
        with self._lock:
            item.status = status
            item.message = message
            item.finished_at = time.time()
            item.reset_transfer()
            if status in FINISHED_STATUSES:
                item.extra.pop("retry", None)
            if status == "completed":
                item.progress = 100.0
                size = _files_size(item)     # real size beats the estimate
                if size:
                    item.total_bytes = size
                if item.total_bytes:
                    item.downloaded_bytes = item.total_bytes
                self._dl_scan.clear()     # the library just changed
            snap = asdict(item)
            root = self._settings.download_dir
        if status == "completed" and self._record_in_library(item, root):
            self._broadcast({"type": "library"})
        self._broadcast({"type": "update", "item": snap})
        self._persist()

    def _record_in_library(self, item: QueueItem, root: Path) -> bool:
        files = [f for f in item.extra.get("files") or [] if Path(f.get("path", "")).is_file()]
        if not files and item.output_file and Path(item.output_file).is_file():
            files = [{"path": item.output_file, "title": item.title}]
        if not files:
            return False
        tags = item.extra.get("tags") or {}
        meta = {
            "source": item.source, "video_id": item.video_id, "url": item.url,
            "collection": item.collection or tags.get("album"),
            "artist": tags.get("artist"), "thumbnail": item.thumbnail,
            "date": tags.get("date") or item.extra.get("upload_date"),
            "title": item.title, "duration": item.duration,
        }
        try:
            return bool(self.library.record(root, files, meta))
        except OSError as exc:      # the download itself is fine
            print(f"[chive] could not save the library index: {exc}", file=sys.stderr)
            return False

    def shutdown(self, timeout: float = 5.0) -> None:
        """Stop every running download before the server exits. Downloads run
        in their own process group, so they would otherwise outlive the server —
        and, restored as pending on the next launch, a second process would
        then write to the same .part file. Idempotent."""
        with self._lock:
            if self._shutting_down:
                return
            self._shutting_down = True
            self._running = False
            procs = list(self._active_procs.values())
            removed = list(self._removed)
            self._removed.clear()
        for batch in removed:
            self._forget_removed(batch)
        for proc in procs:
            terminate_proc(proc, escalate=False)
        deadline = time.time() + timeout
        for proc in procs:
            try:
                proc.wait(timeout=max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                force_kill(proc)
        self._persist()


def _identity(source: str, video_id: str, collection: str | None) -> tuple[str, ...]:
    """What makes an item the same as another. Ids are only unique within a
    source, and a podcast's only within its show (some just count 1, 2, 3…)."""
    return (source, collection or "", video_id) if source == "podcast" else (source, video_id)


def _offered(source: str) -> Iterable[str]:
    """The qualities an item can have. (An episode is saved as published.)"""
    return {"podcast": (), "music": config.MUSIC_FORMATS}.get(source, config.QUALITY_PRESETS)


def _seen_keys(items: Iterable[QueueItem]) -> list[str]:
    """How SeenEpisodes knows these: podcast episodes, and videos of followed channels."""
    shows = ((i.collection or "" if i.source == "podcast" else i.extra.get("follow"), i) for i in items)
    return [library.episode_key(show, i.video_id) for show, i in shows if show is not None]


def _put_back(order: list[str], back: Iterable[str], before: list[str]) -> list[str]:
    """`order` with the ids in `back` returned to where they were in `before`:
    each behind the closest earlier one that is still there."""
    here, back = set(order), set(back)
    behind: dict[str | None, list[str]] = {}
    last = None
    for iid in before:
        if iid in back:
            behind.setdefault(last, []).append(iid)
        elif iid in here:
            last = iid
    out = behind.get(None, [])[:]
    for iid in order:
        out += [iid, *behind.get(iid, [])]
    return out


def _output_paths(item: QueueItem) -> list[str]:
    """What a finished item left on disk: its file, or all its album tracks."""
    paths = [f.get("path") for f in item.extra.get("files") or []] or [item.output_file]
    return [p for p in paths if p]


def _files_size(item: QueueItem) -> float | None:
    """Bytes on disk for a finished item: its file, or all its album tracks."""
    total = 0.0
    for p in _output_paths(item):
        try:
            total += Path(p).stat().st_size if Path(p).is_file() else 0
        except OSError:
            pass
    return total or None
