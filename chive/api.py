"""The Flask app: JSON endpoints plus a Server-Sent Events stream.

Built by `create_app(manager)` so tests can run isolated instances.

Request guard: the bridge drives yt-dlp, writes files and runs pip on your
machine, so it must only obey its own page:
  * Host must be one we serve (blocks DNS-rebinding, where an attacker's
    domain is re-pointed at 127.0.0.1 to read our API).
  * State-changing requests must be JSON (browsers can't send that
    cross-site without a CORS preflight, which we never grant) and must not
    carry a foreign Origin.
"""

from __future__ import annotations

import json
import mimetypes
import queue
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException

from . import (
    __version__,
    catalog,
    config,
    feeds,
    music,
    podcasts,
    progress,
    subscriptions,
    web,
    youtube,
    ytdlp,
)
from .manager import QueueManager
from .settings import API_FIELDS
from .util import disk_free, disk_total, reveal_path

# Some Windows registries map .js to text/plain, and browsers refuse to run an
# ES module served with a non-JavaScript type. Pin the types we serve.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_REQUEST_BYTES = 8 * 1024 * 1024
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def allowed_hosts_for(bind_host: str, extra: str | None = None) -> frozenset[str] | None:
    """Hostnames to accept. Bound to loopback → only loopback names (plus any
    in CHIVE_ALLOWED_HOSTS). Bound elsewhere → any, unless the list is set."""
    extras = {h.strip().lower() for h in (extra or "").split(",") if h.strip()}
    if bind_host in LOOPBACK_HOSTS:
        return LOOPBACK_HOSTS | extras
    return frozenset(extras) or None


def _body() -> dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _int_arg(data: dict[str, Any], key: str, default: int,
             lo: int | None = None, hi: int | None = None) -> int:
    """An integer field; `default` when missing or malformed; clamped."""
    try:
        val = int(data.get(key)) if data.get(key) not in (None, "") else default
    except (TypeError, ValueError):
        val = default
    if lo is not None:
        val = max(lo, val)
    if hi is not None:
        val = min(hi, val)
    return val


def _opt_int(data: dict[str, Any], key: str) -> int | None:
    try:
        return int(data[key]) if data.get(key) not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _error(message: str, status: int):
    return jsonify({"error": message}), status


def create_app(manager: QueueManager,
               allowed_hosts: frozenset[str] | None = LOOPBACK_HOSTS) -> Flask:
    app = Flask(__name__, static_folder=str(config.STATIC_DIR), static_url_path="/static")
    # Requests are small JSON documents (the largest: an OPML import).
    app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES

    # ----- guard & errors ----------------------------------------------------

    @app.before_request
    def _guard():
        if allowed_hosts is not None:
            host = (urlparse("//" + (request.host or "")).hostname or "").lower()
            if host not in allowed_hosts:
                return _error(f"host '{host}' is not allowed (see CHIVE_ALLOWED_HOSTS)", 403)
        if request.path.startswith("/api/") and request.method not in _SAFE_METHODS:
            origin = request.headers.get("Origin")
            if origin and urlparse(origin).netloc != request.host:
                return _error("cross-origin request refused", 403)
            if not request.is_json:
                return _error("expected a JSON request (Content-Type: application/json)", 415)
        return None

    @app.errorhandler(Exception)
    def _api_error(exc: Exception):
        """API callers always get JSON, never an HTML traceback page."""
        if isinstance(exc, HTTPException):
            if not request.path.startswith("/api/"):
                return exc
            return _error(exc.description, exc.code or 500)
        app.logger.exception("unhandled error on %s", request.path)
        return _error(str(exc) or exc.__class__.__name__, 500)

    # ----- page & health -------------------------------------------------------

    @app.route("/")
    def index():
        return send_from_directory(config.STATIC_DIR, "index.html")

    @app.route("/api/health")
    def health():
        dl_dir = manager.download_dir
        js_runtime, youtube_problem = ytdlp.youtube_support()
        ffmpeg = ytdlp.ffmpeg()
        free = disk_free(dl_dir)
        return jsonify({
            "ok": True,
            "version": __version__,
            "yt_dlp": ytdlp.available(),
            "yt_dlp_version": ytdlp.version(),
            "yt_dlp_source": ytdlp.source(),   # "module" streams reliably; "binary" may buffer
            "js_runtime": js_runtime,
            "youtube_problem": youtube_problem,
            "ffmpeg": ffmpeg.path is not None,
            "ffmpeg_problem": ffmpeg.problem,
            "ffprobe": ytdlp.ffprobe_available(),
            "ffmpeg_version": ffmpeg.version,
            "download_dir": str(dl_dir),
            "disk_free": free,
            "disk_total": disk_total(dl_dir),
            "disk_low": free is not None and free < config.DISK_SOFT_WARN,
            "disk_hard_min": config.DISK_HARD_MIN,
            "state_warning": manager.state_warning,   # a damaged state file was replaced
        })

    # ----- sources ---------------------------------------------------------------

    @app.post("/api/search")
    def api_search():
        query = (_body().get("query") or "").strip()
        if not query:
            return _error("query is required", 400)
        try:
            return jsonify({"channels": youtube.search_channels(query)})
        except RuntimeError as exc:
            return _error(str(exc), 502)

    @app.post("/api/scrape")
    def api_scrape():
        data = _body()
        raw = (data.get("url") or "").strip()
        if not raw:
            return _error("url is required", 400)
        try:
            kind, value = youtube.validate_source(raw)
        except ValueError as exc:
            return _error(str(exc), 400)
        if kind == "query":
            return jsonify({"needs_search": True, "query": value})
        page = _int_arg(data, "page", 1, lo=1)
        filters = {
            "query": (data.get("query") or "").strip() or None,
            "duration_min": _opt_int(data, "duration_min"),
            "duration_max": _opt_int(data, "duration_max"),
            "views_min": _opt_int(data, "views_min"),
            "views_max": _opt_int(data, "views_max"),
            "date_from": youtube.norm_date(data.get("date_from")),
            "date_to": youtube.norm_date(data.get("date_to")),
        }
        try:
            result = youtube.scrape_channel(
                value, page, config.SCRAPE_PAGE_SIZE,
                ignore_shorts=bool(data.get("ignore_shorts", True)),
                filters=filters, sort=data.get("sort") or "newest",
                cookies=manager.settings_copy().cookie_args())
        except RuntimeError as exc:
            return _error(str(exc), 502)
        result["resolved_url"] = value
        have = manager.downloaded_ids("youtube")
        for v in result.get("videos", []):
            v["downloaded"] = v.get("video_id") in have
        if page == 1:
            manager.push_history(value)
        return jsonify(result)

    @app.post("/api/podcast/search")
    def api_podcast_search():
        query = (_body().get("query") or "").strip()
        if not query:
            return _error("query is required", 400)
        try:
            return jsonify({"shows": podcasts.search_podcasts(query)})
        except RuntimeError as exc:
            return _error(str(exc), 502)

    @app.post("/api/podcast/episodes")
    def api_podcast_episodes():
        data = _body()
        try:
            feed = podcasts.require_http_url(data.get("feed_url") or "")
        except ValueError as exc:
            return _error(str(exc), 400)
        try:
            result = podcasts.fetch_episodes(
                feed,
                page=_int_arg(data, "page", 1, lo=1),
                page_size=_int_arg(data, "page_size", config.PODCAST_PAGE_SIZE,
                                   lo=1, hi=config.PODCAST_MAX_PAGE_SIZE),
                query=(data.get("query") or "").strip() or None)
        except RuntimeError as exc:
            return _error(str(exc), 502)
        have = manager.podcast_downloaded(result["podcast"], result["videos"])
        for v in result["videos"]:
            v["downloaded"] = v["video_id"] in have
        result["followed"] = any(f["feed_url"] == feed for f in subscriptions.follows(manager))
        return jsonify(result)

    def _resolved(resolver, text, source):
        try:
            more = _body().get("more") is True
            result = resolver(text, cookies=manager.settings_copy().cookie_args(),
                              limit=config.RESOLVE_MAX if more else config.RESOLVE_LIMIT)
        except ValueError as exc:
            return _error(str(exc), 400)
        except RuntimeError as exc:
            return _error(str(exc), 502)
        have = manager.downloaded_ids(source)
        for v in result["videos"]:
            v["downloaded"] = v.get("video_id") in have
        result["can_list_more"] = bool(result.get("capped")) and not more
        return jsonify(result)

    @app.post("/api/music/resolve")
    def api_music_resolve():
        return _resolved(music.resolve, _body().get("input") or "", "music")

    @app.post("/api/web/resolve")
    def api_web_resolve():
        return _resolved(web.resolve, _body().get("url") or "", "web")

    # ----- follows ----------------------------------------------------

    @app.get("/api/podcast/follows")
    def api_follows():
        return jsonify({"follows": subscriptions.follows(manager),
                        "sync_hours": manager.settings_copy().podcast_sync_hours})

    @app.post("/api/podcast/follow")
    def api_follow():
        data = _body()
        try:
            follows = subscriptions.follow(manager, data.get("feed_url") or "",
                                           data.get("name"), data.get("artwork"))
        except ValueError as exc:
            return _error(str(exc), 400)
        return jsonify({"follows": follows})

    @app.post("/api/podcast/unfollow")
    def api_unfollow():
        return jsonify({"follows": subscriptions.unfollow(manager, _body().get("feed_url") or "")})

    @app.post("/api/podcast/sync")
    def api_sync():
        return _check_follows("podcast", _body().get("feed_url"))

    def _check_follows(kind, only):
        result = subscriptions.sync(manager, kind, only)
        if result["added"]:
            manager.start()
        return jsonify(result)

    @app.post("/api/youtube/follow")
    def api_channel_follow():
        data = _body()
        try:
            follows = subscriptions.follow_channel(manager, data.get("url") or "",
                                                   data.get("shorts") is True, data.get("quality"))
        except ValueError as exc:
            return _error(str(exc), 400)
        except RuntimeError as exc:
            return _error(str(exc), 502)
        return jsonify({"follows": follows})

    @app.post("/api/youtube/unfollow")
    def api_channel_unfollow():
        return jsonify({"follows": subscriptions.unfollow_channel(manager, _body().get("url") or "")})

    @app.post("/api/youtube/sync")
    def api_channel_sync():
        return _check_follows("channel", _body().get("url"))

    @app.get("/api/podcast/opml")
    def api_opml_export():
        return Response(subscriptions.export_opml(manager), mimetype="text/x-opml",
                        headers={"Content-Disposition": 'attachment; filename="chive-podcasts.opml"'})

    @app.post("/api/podcast/opml")
    def api_opml_import():
        text = _body().get("opml")
        if not isinstance(text, str) or not text.strip():
            return _error("opml text is required", 400)
        if len(text) > 5_000_000:
            return _error("OPML file is too large", 413)
        try:
            added = subscriptions.import_opml(manager, text)
        except ValueError as exc:
            return _error(str(exc), 400)
        return jsonify({"added": added, "follows": subscriptions.follows(manager)})

    # ----- library ---------------------------------------------------------------

    @app.get("/api/library")
    def api_library():
        a = request.args
        sort = a.get("sort") if a.get("sort") in catalog.SORTS else "recent"
        found = catalog.list_library(
            manager.download_dir, manager.library, query=a.get("q", ""), source=_library_source(),
            sort=sort, offset=_int_arg(a, "offset", 0, lo=0),
            limit=_int_arg(a, "limit", 60, lo=1, hi=5000), folder=a.get("folder"))
        for it in found["items"]:
            it.update(manager.playback.of(it["path"]))
        return jsonify(found)

    def _library_source():
        source = request.args.get("source")
        return source if source in catalog.SOURCES else ""

    @app.get("/api/library/groups")
    def api_library_groups():
        a = request.args
        return jsonify(catalog.list_groups(manager.download_dir, manager.library, query=a.get("q", ""),
                                           source=_library_source(), sort=a.get("sort", "")))

    @app.post("/api/library/position")
    def api_library_position():
        """Where the player is in a file, to go on from there another time."""
        data = _body()
        try:
            path = catalog.resolve_rel(manager.download_dir, data.get("path") or "", catalog.MEDIA_EXTS)
            rel = catalog.rel_of(manager.download_dir, path)
            return jsonify(manager.playback.note(rel, data.get("position"), data.get("duration")))
        except (TypeError, ValueError) as exc:
            return _error(str(exc), 400)
        except FileNotFoundError:
            return _error("file not found", 404)

    @app.route("/api/library/file", methods=["GET", "HEAD"])
    def api_library_file():
        try:
            path = catalog.resolve_rel(manager.download_dir, request.args.get("path", ""))
        except ValueError as exc:
            return _error(str(exc), 400)
        except FileNotFoundError:
            return _error("file not found", 404)
        # conditional=True → Range requests, so players can seek.
        return send_file(path, conditional=True, max_age=0)

    @app.post("/api/library/delete")
    def api_library_delete():
        try:
            result = catalog.delete(manager.download_dir, _body().get("path") or "", manager.library)
        except ValueError as exc:
            return _error(str(exc), 400)
        except FileNotFoundError:
            return _error("file not found", 404)
        except OSError as exc:
            return _error(f"could not delete: {exc}", 500)
        manager.playback.forget(_body().get("path"))
        item = result.pop("item")
        still_there = item and item["video_id"] in manager.library.ids(
            manager.download_dir, item["source"], item["collection"])      # an album's other tracks
        manager.library_changed(None if still_there else item)
        return jsonify({"ok": True, **result})

    @app.get("/api/library/shows")
    def api_library_shows():
        shows = feeds.archived_shows(manager.download_dir, manager.library)
        for s in shows:
            s["feed_url"] = f"{request.host_url}feeds/{s['slug']}.xml"
        return jsonify({"shows": shows})

    @app.get("/feeds/<path:name>.xml")
    def podcast_feed(name):
        if "/" in name or name.startswith("."):
            return _error("not found", 404)
        xml = feeds.podcast_rss(manager.download_dir, name, manager.library, request.host_url)
        if xml is None:
            return _error("no archived episodes for that show", 404)
        return Response(xml, mimetype="application/rss+xml")

    # ----- queue -----------------------------------------------------------------

    @app.get("/api/queue")
    def api_queue():
        return jsonify({"items": manager.snapshot(), **manager.state(),
                        "download_dir": str(manager.download_dir)})

    @app.post("/api/queue/add")
    def api_queue_add():
        data = _body()
        videos = data.get("videos")
        if not isinstance(videos, list) or not videos:
            return _error("videos must be a non-empty list", 400)
        try:
            added = manager.add(
                videos, data.get("quality") or config.DEFAULT_QUALITY,
                data.get("sponsorblock") or [],
                sb_mode=data.get("sponsorblock_mode") or "remove",
                source=data.get("source") or "youtube")
        except ValueError as exc:
            return _error(str(exc), 400)
        return jsonify({"added": [asdict(i) for i in added], "count": len(added)})

    # Not ".../log?id=": ad blockers take that for a tracker and stop it.
    @app.get("/api/queue/output")
    def api_queue_log():
        item_id = request.args.get("id")
        if not item_id:
            return _error("id is required", 400)
        log = manager.get_log(item_id)
        item = manager.item(item_id)
        return jsonify({"lines": log or [], "available": log is not None,
                        "status": item["status"] if item else None})

    def _item_action(action):
        item_id = _body().get("id")
        if not item_id or not isinstance(item_id, str):
            return _error("id is required", 400)
        return jsonify({"ok": bool(action(item_id))})

    def _ids():
        """The items a request is about: one (`id`) or several (`ids`)."""
        ids = _body().get("ids", [_body().get("id")])
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("id, or a list of ids, is required")
        return ids

    @app.post("/api/queue/remove")
    def api_queue_remove():
        """`undo` brings them back."""
        try:
            removed, undo = manager.remove_many(_ids())
        except ValueError as exc:
            return _error(str(exc), 400)
        return jsonify({"ok": removed > 0, "removed": removed, "undo": undo})

    @app.post("/api/queue/options")
    def api_queue_options():
        """Quality, SponsorBlock and subtitles for these items only."""
        try:
            return jsonify({"changed": manager.set_options(_ids(), _body())})
        except (ValueError, TypeError) as exc:
            return _error(str(exc), 400)

    @app.post("/api/queue/move")
    def api_queue_move():
        """To before another item (`before`), to the end (null), or up next (`next`)."""
        before = _body().get("before")
        if before is not None and not isinstance(before, str):
            return _error("before must be an id", 400)
        try:
            moved = manager.move(_ids(), before, up_next=_body().get("next") is True)
        except ValueError as exc:
            return _error(str(exc), 400)
        return jsonify({"moved": moved, "order": manager.order()})

    @app.post("/api/queue/undo")
    def api_queue_undo():
        restored = manager.undo(str(_body().get("undo") or ""))
        if restored is None:
            return _error("It's too late to undo that.", 410)
        return jsonify({"restored": restored})

    @app.post("/api/queue/retry-failed")
    def api_queue_retry_failed():
        return jsonify({"changed": manager.retry_failed()})

    @app.post("/api/queue/pause-all")
    def api_queue_pause_all():
        return jsonify({"changed": manager.pause_all()})

    @app.post("/api/queue/resume-all")
    def api_queue_resume_all():
        return jsonify({"changed": manager.resume_all()})

    @app.post("/api/queue/retry")
    def api_queue_retry():
        return _item_action(manager.retry)

    @app.post("/api/queue/cancel")
    def api_queue_cancel():
        return _item_action(manager.cancel_item)

    @app.post("/api/queue/pause-item")
    def api_queue_pause_item():
        return _item_action(manager.pause_item)

    @app.post("/api/queue/resume-item")
    def api_queue_resume_item():
        return _item_action(manager.resume_item)

    @app.post("/api/queue/clear")
    def api_queue_clear():
        removed, undo = manager.clear_finished()
        return jsonify({"removed": removed, "undo": undo})

    @app.post("/api/queue/start")
    def api_queue_start():
        manager.start(now=_body().get("now") is True)
        return jsonify(manager.state())

    @app.post("/api/queue/pause")
    def api_queue_pause():
        manager.pause()
        return jsonify(manager.state())

    @app.post("/api/queue/reveal")
    def api_queue_reveal():
        item = manager.item(_body().get("id") or "")
        target: Path = manager.download_dir
        if item and item.get("output_file") and Path(item["output_file"]).exists():
            target = Path(item["output_file"])
        else:
            target.mkdir(parents=True, exist_ok=True)
        try:
            reveal_path(target)
        except (OSError, RuntimeError) as exc:
            return _error(str(exc), 400)
        return jsonify({"ok": True, "path": str(target)})

    # ----- settings & tools ----------------------------------------------------

    @app.route("/api/settings", methods=["GET", "POST"])
    def api_settings():
        if request.method == "POST":
            changes = {k: v for k, v in _body().items() if k in API_FIELDS}
            try:
                manager.update_settings(changes)
            except ValueError as exc:
                return _error(str(exc), 400)
        return jsonify({
            **manager.settings(),
            "max_concurrency": config.MAX_CONCURRENCY,
            "cookie_browsers": list(config.COOKIE_BROWSERS),
            "sb_modes": list(config.SPONSORBLOCK_MODES),
            "sponsorblock": [{"id": k, "label": v} for k, v in config.SPONSORBLOCK_LABELS.items()],
            "sort_orders": list(config.SORT_ORDERS),
            "indeterminate_phases": sorted(progress.INDETERMINATE_PHASES),
            "music_formats": [{"id": k, "label": f["label"], "hint": f["hint"]}
                              for k, f in config.MUSIC_FORMATS.items()],
            "podcast_sync_choices": list(config.PODCAST_SYNC_CHOICES),
            "qualities": [
                {"id": k, "label": p["label"], "hint": p["hint"],
                 "audio_only": bool(p.get("audio_only"))}
                for k, p in config.QUALITY_PRESETS.items()
            ],
        })

    @app.post("/api/tools/update-ytdlp")
    def api_update_ytdlp():
        cmd = ytdlp.update_command()
        if cmd is None:
            return _error("yt-dlp is not installed", 400)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            return _error("yt-dlp update timed out", 504)
        except OSError as exc:
            return _error(str(exc), 500)
        ytdlp.invalidate_versions()
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        ok = proc.returncode == 0
        return jsonify({"ok": ok, "output": output[-2000:], "version": ytdlp.version(),
                        "hint": None if ok else ytdlp.explain_update_failure(output)})

    # ----- live events -----------------------------------------------------------

    @app.route("/api/events")
    def api_events():
        def stream():
            # Registered here, not above: a client that leaves before the stream
            # starts never runs this, so nothing would unregister its listener.
            listener = manager.listen()
            try:
                snapshot = {"type": "snapshot", "items": manager.snapshot(), **manager.state()}
                yield f"data: {json.dumps(snapshot, default=str)}\n\n".encode()
                while True:
                    try:
                        yield f"data: {listener.get(timeout=15)}\n\n".encode()
                    except queue.Empty:
                        yield b": keepalive\n\n"
            finally:
                manager.drop(listener)

        # No "Connection" header: it is hop-by-hop, and waitress (PEP 3333)
        # rejects it with an AssertionError, killing the stream before it opens.
        response = Response(stream(), mimetype="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        response.direct_passthrough = True
        return response

    return app
