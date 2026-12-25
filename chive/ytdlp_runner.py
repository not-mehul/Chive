"""Run yt-dlp through its Python API with flushing progress hooks.

Why this exists: the standalone `yt-dlp.exe` — and even `python -m yt_dlp` —
buffer their progress output on Windows so it never reaches the parent process's
pipe until the very end, making downloads appear to jump straight from 0% to
100% with no live speed or ETA. Emitting progress from a `progress_hooks`
callback with an explicit `flush()` sidesteps all of that: the bytes leave this
process immediately, regardless of platform stdio buffering.

The server invokes this with the same yt-dlp CLI flags it would otherwise pass
to the binary; `yt_dlp.parse_options` turns them into the API options, so every
feature (formats, SponsorBlock, subtitles, cookies, archive, …) is preserved.

Progress is reported for the *whole item*: a "best video + best audio" pick is
two downloads, and per-stream progress would run 0→100% twice. A `before_dl`
step records the planned streams so each hook call can be folded into one
overall figure.

After the move, a final step (ChiveFinishPP) applies Chive's own tags and
cover art and — for music albums — splits the file into one tagged track per
chapter (see chive/tagging.py). The tags arrive as `--chive-tags <json>`,
which is removed from argv before yt-dlp parses it.

Lines emitted (each flushed, newline-terminated):
  [YTPROG] downloaded|total|estimate|speed|eta|status|ext
  [YTPP]   <postprocessor name>          (a postprocessing phase started)
  [YTFILE] {"path": …, "title": …}       (a finished file; one per album track)
  [chive]  <message>                     (a note for the item log)

Run by path (not as a package module); it adds the repository root to
sys.path to import chive.tagging.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_SUBTITLE_EXTS = {"vtt", "srt", "ass", "ssa", "ttml", "srv1", "srv2", "srv3", "json3", "lrc"}
_PLAN_PP = "ChivePlan"


def _emit(line: str) -> None:
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def new_plan() -> dict[str, Any]:
    """Per-item stream plan: [(format_id, expected size)] and finished sizes."""
    return {"formats": [], "done": {}}


def progress_fields(d: dict[str, Any], plan: dict[str, Any]) -> tuple | None:
    """The [YTPROG] fields for one hook call — aggregated across the item's
    planned streams when there are several. None to skip (subtitle files)."""
    info = d.get("info_dict") or {}
    ext = info.get("ext")
    if ext in _SUBTITLE_EXTS:
        return None
    downloaded = d.get("downloaded_bytes")
    total, estimate = d.get("total_bytes"), d.get("total_bytes_estimate")
    speed, eta, status = d.get("speed"), d.get("eta"), d.get("status")
    raw = (downloaded, total, estimate, speed, eta, status, ext)

    formats = plan.get("formats") or []
    fid = info.get("format_id")
    ids = [f for f, _ in formats]
    if len(formats) < 2 or fid not in ids or downloaded is None:
        return raw
    idx = ids.index(fid)
    current = total or estimate
    if status == "finished":
        plan["done"][fid] = downloaded or current
    sizes = [plan["done"].get(f) or (current if f == fid else size) for f, size in formats]
    if not all(sizes):
        return raw   # a stream's size is unknown: per-stream progress is the best we have
    overall = float(sum(sizes))
    done = float(sum(sizes[:idx]) + downloaded)
    if speed:
        eta = max(0.0, (overall - done) / speed)
    if status == "finished" and idx < len(formats) - 1:
        status = "downloading"   # the item isn't finished until its last stream is
    return (done, overall, None, speed, eta, status, ext)


def pop_chive_tags(argv: list[str]) -> tuple[list[str], dict[str, Any] | None]:
    """Remove `--chive-tags <json>` from argv; return (argv, tags)."""
    if "--chive-tags" not in argv:
        return argv, None
    i = argv.index("--chive-tags")
    raw = argv[i + 1] if i + 1 < len(argv) else "{}"
    try:
        tags = json.loads(raw)
    except json.JSONDecodeError:
        tags = None
    return argv[:i] + argv[i + 2:], tags if isinstance(tags, dict) else None


def finish(info: dict[str, Any], tags: dict[str, Any] | None, ffmpeg: str | None) -> list[dict[str, Any]]:
    """Tag (and, for albums, split) the downloaded file; return the finished
    files as [{path, title, track?, duration}]."""
    from chive import tagging

    path = Path(info.get("filepath") or "")
    single = [{"path": str(path), "title": info.get("title"), "duration": info.get("duration")}]
    if not tags or not path.is_file():
        return single
    if not ffmpeg:
        _emit("[chive] ffmpeg not found — skipping tags and track splitting")
        return single

    cover_dest = (Path(tags["cover_save"]) if tags.get("cover_save")
                  else path.with_name(f".{path.stem}.cover.jpg"))
    cover = tagging.prepare_cover(ffmpeg, tags.get("cover_url") or info.get("thumbnail"),
                                  cover_dest, square=bool(tags.get("square")))
    control = ("mode", "cover_url", "cover_save", "square", "keep_full")
    base = {k: v for k, v in tags.items() if k not in control}
    try:
        spans = tagging.chapter_spans(info.get("chapters") or [], info.get("duration"))
        if tags.get("mode") == "album" and len(spans) >= 2:
            _emit("[YTPP] ChiveSplit")
            files = tagging.split_album(
                ffmpeg, path, spans, base, cover, path.parent,
                on_track=lambda n, total, title: _emit(f"[chive] track {n:02d}/{total:02d}: {title}"))
            if not tags.get("keep_full"):
                path.unlink(missing_ok=True)
            return files
        if tags.get("mode") == "album":
            _emit("[chive] no chapters found — keeping the album as a single track")
        base.setdefault("title", info.get("title"))
        tagging.tag_file(ffmpeg, path, base, cover)
        return [{"path": str(path), "title": base.get("title"), "track": base.get("track"),
                 "duration": info.get("duration")}]
    except (OSError, RuntimeError) as exc:
        _emit(f"[chive] tagging failed ({exc}) — the file is kept untagged")
        return single
    finally:
        if cover and not tags.get("cover_save"):
            cover.unlink(missing_ok=True)


_DURATION_RE = re.compile(r"^\s*Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)", re.MULTILINE)


def ffmpeg_duration(ffmpeg: str, path: str) -> float | None:
    """A file's length in seconds, read from what ffmpeg says about its input.
    ffmpeg exits with an error here, since it is given nothing to do."""
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-i", "file:" + path], stdin=subprocess.DEVNULL,
                             capture_output=True, encoding="utf-8", errors="replace").stderr
    except OSError:
        return None
    m = _DURATION_RE.search(out)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else None


def why_not(ffmpeg: str) -> str:
    """Why yt-dlp thinks there is no ffmpeg, for the item's log."""
    try:
        r = subprocess.run([ffmpeg, "-bsfs"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"{ffmpeg} can't be started: {exc}"
    return (f"{shutil.which(ffmpeg) or ffmpeg} stopped with exit code {r.returncode}: "
            + " / ".join(r.stdout.strip().splitlines()[-3:]))


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # for chive.tagging
    import yt_dlp
    from yt_dlp.postprocessor.common import PostProcessor
    from yt_dlp.postprocessor.embedthumbnail import EmbedThumbnailPP
    from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
    from yt_dlp.utils import PostProcessingError

    argv, chive_tags = pop_chive_tags(sys.argv[1:])
    parsed = yt_dlp.parse_options(argv)
    opts = dict(parsed.ydl_opts)
    # The progress hook below is our single source of progress; suppress
    # yt-dlp's own progress line so it doesn't also spam the captured log.
    opts["noprogress"] = True
    plan = new_plan()

    class ChivePlanPP(PostProcessor):
        """Runs before the download with the full info dict — the only point
        where the list of streams to fetch (requested_formats) is visible."""

        def run(self, info):
            plan["formats"] = [
                (f.get("format_id"), f.get("filesize") or f.get("filesize_approx"))
                for f in info.get("requested_formats") or []
            ]
            plan["done"] = {}
            return [], info

    def progress_hook(d: dict) -> None:
        fields = progress_fields(d, plan)
        if fields is not None:
            _emit("[YTPROG] " + "|".join(str(v) for v in fields))

    def postprocessor_hook(d: dict) -> None:
        name = str(d.get("postprocessor") or "")
        if d.get("status") == "started" and name != _PLAN_PP:
            _emit("[YTPP] " + name)

    opts.setdefault("progress_hooks", []).append(progress_hook)
    opts.setdefault("postprocessor_hooks", []).append(postprocessor_hook)

    class ChiveFinishPP(PostProcessor):
        """Last step: Chive's tags/cover/album split, then report the files."""

        def run(self, info):
            ffmpeg = FFmpegPostProcessor(self._downloader)
            for f in finish(info, chive_tags, ffmpeg.executable if ffmpeg.available else None):
                _emit("[YTFILE] " + json.dumps(f))
            return [], info

    embed_thumbnail = EmbedThumbnailPP.run

    def embed_if_possible(self, info):
        """yt-dlp fails the whole download when the thumbnail can't be embedded
        (WebM doesn't take one). The file is fine, so only say so."""
        try:
            return embed_thumbnail(self, info)
        except PostProcessingError as exc:
            _emit(f"[chive] the thumbnail could not be embedded ({exc}) — the download itself is fine")
            leftovers = [t["filepath"] for t in info.get("thumbnails") or [] if t.get("filepath")]
            return [] if self._already_have_thumbnail else leftovers, info

    EmbedThumbnailPP.run = embed_if_possible

    probe_duration = FFmpegPostProcessor._get_real_video_duration

    def duration_without_ffprobe(self, filepath, fatal=True):
        """yt-dlp measures the video before cutting SponsorBlock segments, and
        fails the download when ffprobe is missing. ffmpeg, which does the
        cutting, can tell as well."""
        try:
            return probe_duration(self, filepath, True)
        except PostProcessingError:
            if not self.available:
                _emit("[chive] " + why_not(self._paths.get("ffmpeg") or "ffmpeg"))
                if fatal:
                    raise PostProcessingError("ffmpeg not found") from None
                return None
            duration = ffmpeg_duration(self.executable, filepath)
            if duration is None and fatal:
                raise
            return duration

    FFmpegPostProcessor._get_real_video_duration = duration_without_ffprobe

    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.add_post_processor(ChivePlanPP(), when="before_dl")
        ydl.add_post_processor(ChiveFinishPP(), when="after_move")
        info_file = getattr(parsed.options, "load_info_filename", None)
        if not parsed.urls and info_file:
            return int(ydl.download_with_info_file(info_file) or 0)
        return int(ydl.download(parsed.urls) or 0)


if __name__ == "__main__":
    sys.exit(main())
