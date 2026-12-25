"""Followed podcasts and channels: follow/unfollow, OPML, and syncing.

Following a show means "keep it archived from now on": a sync queues every
episode published since you followed it, once. Episodes you already have, or
that you deleted or removed from the queue, aren't queued again. (The back
catalogue stays one "Queue all" click away.) Syncs run on demand, and
optionally every N hours in the background.

YouTube channels and playlists work the same, except that YouTube only gives
rough dates ("3 weeks ago"). So following one remembers the videos that are
there at that moment, and anything not seen before is new.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any

from . import config, feeds, library, podcasts, youtube
from .manager import QueueManager


def follows(manager: QueueManager) -> list[dict[str, Any]]:
    return manager.settings_copy().podcast_follows


def follow(manager: QueueManager, feed_url: str, name: str | None = None,
           artwork: str | None = None, since: str | None = None) -> list[dict[str, Any]]:
    feed_url = podcasts.require_http_url(feed_url)
    current = [f for f in follows(manager) if f["feed_url"] != feed_url]
    current.append({"feed_url": feed_url, "name": name or feed_url, "artwork": artwork,
                    "since": since or time.strftime("%Y%m%d")})
    manager.update_settings({"podcast_follows": current})
    return follows(manager)


def unfollow(manager: QueueManager, feed_url: str) -> list[dict[str, Any]]:
    manager.update_settings({"podcast_follows": [f for f in follows(manager) if f["feed_url"] != feed_url]})
    return follows(manager)


def import_opml(manager: QueueManager, text: str) -> int:
    """Follow every show in an OPML file; returns how many were new."""
    shows = feeds.opml_import(text)
    known = {f["feed_url"] for f in follows(manager)}
    today = time.strftime("%Y%m%d")
    merged = follows(manager) + [{**s, "artwork": None, "since": today}
                                 for s in shows if s["feed_url"] not in known]
    manager.update_settings({"podcast_follows": merged})
    return len(merged) - len(known)


def export_opml(manager: QueueManager) -> str:
    return feeds.opml_export(follows(manager))


def new_episodes(feed: dict[str, Any], since: str, have: set[str]) -> list[dict[str, Any]]:
    """Episodes published on/after `since` (YYYYMMDD) not in `have`. Undated
    episodes are skipped — there's no telling whether they're new."""
    out = []
    for ep in feed["episodes"]:
        date = ep.get("upload_date") or ""
        if date and date >= (since or "") and ep["video_id"] not in have:
            out.append(ep)
    return out


def _sync_show(manager: QueueManager, show: dict[str, Any], queue: list[dict[str, Any]]) -> int:
    """Queue one show's new episodes; returns how many were added."""
    feed = podcasts.load_feed(show["feed_url"], fresh=True)
    name, episodes = feed["podcast"], feed["episodes"]
    # Remember what we have of this show, so deleting it later doesn't bring it
    # back. (Matched by show: feeds may number their episodes 1, 2, 3…)
    ours = manager.podcast_downloaded(name, episodes) | {
        it["video_id"] for it in queue if it["source"] == "podcast" and it["collection"] == name}
    manager.seen_episodes.add(library.episode_key(name, e["video_id"])
                              for e in episodes if e["video_id"] in ours)
    fresh = [e for e in new_episodes(feed, show.get("since") or "", ours)
             if library.episode_key(name, e["video_id"]) not in manager.seen_episodes]
    return len(manager.add(fresh, None, [], source="podcast")) if fresh else 0


# ----- YouTube channels and playlists ----------------------------------------


def channel_follows(manager: QueueManager) -> list[dict[str, Any]]:
    return manager.settings_copy().channel_follows


def follow_channel(manager: QueueManager, url: str, shorts: bool = False,
                   quality: str | None = None) -> list[dict[str, Any]]:
    """Follow a channel or playlist. Raises ValueError for a bad address, and
    RuntimeError if it can't be looked up."""
    kind, url = youtube.validate_source(url)
    if kind != "url":
        raise ValueError("Enter a channel or playlist address")
    entries = _latest(manager, url, fresh=False)
    if not entries:
        raise RuntimeError("Nothing found there to follow")
    known = {f["url"]: f for f in channel_follows(manager)}
    if url not in known:
        manager.seen_episodes.add(library.episode_key(url, e["id"]) for e in entries if e.get("id"))
    # Rough dates are never too early, so nothing new is dated before this.
    yesterday = time.strftime("%Y%m%d", time.localtime(time.time() - 86400))
    since = known[url]["since"] if url in known else yesterday
    known[url] = {"url": url, "name": youtube.list_name(entries, url), "shorts": shorts,
                  "quality": quality, "since": since}
    manager.update_settings({"channel_follows": list(known.values())})
    return channel_follows(manager)


def unfollow_channel(manager: QueueManager, url: str) -> list[dict[str, Any]]:
    manager.update_settings({"channel_follows": [f for f in channel_follows(manager) if f["url"] != url]})
    return channel_follows(manager)


def _latest(manager: QueueManager, url: str, fresh: bool = True) -> list[dict[str, Any]]:
    """The newest videos of a channel. A playlist is read whole: new ones may
    be added at its end."""
    end = config.SCRAPE_ALL_CAP if youtube.is_playlist(url) else config.FOLLOW_WINDOW
    return youtube.fetch_entries(url, end, manager.settings_copy().cookie_args(), fresh=fresh)


def _sync_channel(manager: QueueManager, follow: dict[str, Any]) -> int:
    """Queue a followed channel's new videos; returns how many were added."""
    url = follow["url"]
    settings = manager.settings_copy()
    key = lambda e: library.episode_key(url, e["id"])       # noqa: E731

    def unseen(entries):
        return [e for e in entries if e.get("id") and key(e) not in manager.seen_episodes]

    new = unseen(_latest(manager, url))
    if len(new) >= config.FOLLOW_WINDOW and not youtube.is_playlist(url):
        # More than fits the window, after a long time away: look at the rest.
        new = unseen(youtube.fetch_entries(url, config.SCRAPE_ALL_CAP, settings.cookie_args(), fresh=True))
    # Not out yet, or for members only: look again next time.
    ready = [e for e in new if e.get("live_status") not in ("is_live", "is_upcoming", "post_live")
             and (settings.cookie_args() or e.get("availability") not in _MEMBERS)]
    have = manager.downloaded_ids("youtube")
    # An old video can turn up in a channel's newest when others are deleted.
    since = "" if youtube.is_playlist(url) else follow["since"]
    wanted = [e for e in ready if e["id"] not in have and (e.get("upload_date") or since) >= since
              and (follow["shorts"] or not youtube.is_short(e.get("url")))]
    added = manager.add([youtube.entry_to_video(e) for e in reversed(wanted)], follow["quality"],
                        settings.last_sponsorblock, sb_mode=settings.last_sb_mode, follow=url)
    manager.seen_episodes.add(key(e) for e in ready)
    return len(added)


_MEMBERS = ("subscriber_only", "premium_only")


# ----- checking ----------------------------------------------------------------


def sync(manager: QueueManager, kind: str | None = None, only: str | None = None) -> dict[str, Any]:
    """Queue what is new in the followed podcasts, channels (`kind`) or both, or
    in the `only` one with that address. Returns
    {"added": n, "shows": {name: n}, "errors": {name: message}}."""
    queue = manager.snapshot()
    checks = []
    if kind in (None, "podcast"):
        checks += [(f, f["feed_url"], lambda f: _sync_show(manager, f, queue)) for f in follows(manager)]
    if kind in (None, "channel"):
        checks += [(f, f["url"], lambda f: _sync_channel(manager, f)) for f in channel_follows(manager)]
    added_total, per_show, errors = 0, {}, {}
    for show, address, check in checks:
        if only not in (None, address):
            continue
        try:
            added = check(show)
        except Exception as exc:  # one broken feed must not stop the others
            errors[show["name"]] = str(exc) or exc.__class__.__name__
            continue
        if added:
            per_show[show["name"]] = added
            added_total += added
    if kind is None and only is None:
        manager.update_settings({"podcast_last_sync": time.time()}, broadcast=False)
    return {"added": added_total, "shows": per_show, "errors": errors}


class AutoSync:
    """Background thread: syncs followed shows and channels every `podcast_sync_hours`
    and starts the queue when something new was found."""

    def __init__(self, manager: QueueManager, tick: float = 60.0) -> None:
        self.manager = manager
        self.tick = tick

    def start(self) -> AutoSync:
        # A daemon thread: it simply ends with the server.
        threading.Thread(target=self._loop, daemon=True, name="chive-autosync").start()
        return self

    def due(self, now: float | None = None) -> bool:
        s = self.manager.settings_copy()
        if not s.podcast_sync_hours or not (s.podcast_follows or s.channel_follows):
            return False
        return (now or time.time()) - s.podcast_last_sync >= s.podcast_sync_hours * 3600

    def run_once(self) -> dict[str, Any] | None:
        if not self.due():
            return None
        result = sync(self.manager)
        if result["added"]:
            held = not self.manager.start_unless_held()
            self.manager.notify(f"New from what you follow: {result['added']} queued"
                                + (" — the queue is on hold" if held else ""))
        return result

    def _loop(self) -> None:
        while True:
            time.sleep(self.tick)
            try:
                self.run_once()
            except Exception as exc:  # never let the thread die
                print(f"[chive] checking follows failed: {exc}", file=sys.stderr)
