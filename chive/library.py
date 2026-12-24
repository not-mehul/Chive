"""What is already archived on disk, and how archived files are named.

YouTube files embed the 11-char video id as "[<id>]" (our output template).
Podcast files are "<title> [<tag>].<ext>", the tag derived from the episode's
guid so same-titled episodes ("Trailer", "Bonus") never share a file.
"""

from __future__ import annotations

import hashlib
import re
import sys
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import config
from .util import atomic_write_json, load_json_safely

# Written next to a download; on their own they don't mean we have it.
_SIDECAR_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".srt", ".vtt", ".ass", ".lrc",
                     ".json", ".description", ".nfo"}
_MAX_SEGMENT_BYTES = 200
_IN_PROGRESS_SUFFIXES = (".part", ".ytdl", ".temp")
VIDEO_ID_RE = re.compile(r"\[([0-9A-Za-z_-]{11})\]")
POD_TAG_RE = re.compile(r"\[([0-9a-f]{8})\]$")
# Unsafe on some filesystem, plus `%` (yt-dlp output-template syntax).
_FS_BAD = re.compile(r'[<>:"/\\|?*%\x00-\x1f]')


def safe_segment(name: str) -> str:
    """A filesystem-safe path segment, also safe as literal text in a yt-dlp
    output template."""
    s = _FS_BAD.sub("", name or "")
    s = re.sub(r"\s+", " ", s).strip().strip(".")[:120]
    # File systems limit names to 255 bytes: 85 Japanese characters. This
    # leaves room for a tag, the extension and temporary suffixes.
    if len(s.encode("utf-8", "ignore")) > _MAX_SEGMENT_BYTES:
        s = s.encode("utf-8", "ignore")[:_MAX_SEGMENT_BYTES].decode("utf-8", "ignore").rstrip(" .")
    return s or "untitled"


def pod_tag(guid: str) -> str:
    """Short stable tag for a podcast episode, embedded in its filename."""
    return hashlib.sha1((guid or "").encode("utf-8")).hexdigest()[:8]


def podcast_filename(title: str, guid: str, ext: str) -> str:
    return f"{safe_segment(title)} [{pod_tag(guid)}].{ext}"


def _finished_files(folder: Path, recursive: bool):
    try:
        for p in (folder.rglob("*") if recursive else folder.iterdir()):
            # Skip in-progress artifacts: a half-finished download is not archived.
            if p.suffix.lower() in _IN_PROGRESS_SUFFIXES:
                continue
            if p.is_file():
                yield p
    except OSError:
        return


def scan_video_ids(folder: Path) -> set[str]:
    """YouTube ids of finished downloads anywhere under `folder`, except in
    the Music/<artist>/<album> and Web/<site>/<uploader> folders."""
    ids: set[str] = set()
    for p in _finished_files(folder, recursive=True):
        if p.suffix.lower() in _SIDECAR_SUFFIXES:
            continue
        parts = p.relative_to(folder).parts
        if len(parts) >= 4 and parts[0] in (config.MUSIC_DIR, config.WEB_DIR):
            continue
        m = VIDEO_ID_RE.search(p.name)
        if m:
            ids.add(m.group(1))
    return ids


def archive_ids(folder: Path) -> set[str]:
    """Ids recorded in yt-dlp's download archive (`<folder>/archive.txt`)."""
    path = folder / "archive.txt"
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return set()
    return {tok[-1] for tok in (ln.split() for ln in text.splitlines()) if tok}


def podcast_downloaded(folder: Path, episodes: list[dict[str, Any]]) -> set[str]:
    """Guids of `episodes` with a finished file in the show's `folder`.
    Files from before the tag existed ("<title>.<ext>") still match by title."""
    tags: set[str] = set()
    stems: set[str] = set()
    for p in _finished_files(folder, recursive=False):
        stems.add(p.stem)
        m = POD_TAG_RE.search(p.stem)
        if m:
            tags.add(m.group(1))
    have: set[str] = set()
    for ep in episodes:
        guid = ep.get("video_id") or ""
        if pod_tag(guid) in tags or safe_segment(ep.get("title") or "") in stems:
            have.add(guid)
    return have


def episode_key(show: str, guid: str) -> str:
    """A short stable key for one episode of one show. The show is part of it
    because some feeds number their episodes 1, 2, 3…"""
    return hashlib.sha1(f"{show}\n{guid}".encode()).hexdigest()[:16]


class SeenEpisodes:
    """Podcast episodes Chive has queued or found on disk at some point, so
    checking followed shows doesn't bring back ones you deleted or removed.
    Persisted as JSON; thread-safe; the oldest are dropped beyond `limit`."""

    def __init__(self, path: Path, limit: int = 50_000) -> None:
        self.path = path
        self.limit = limit
        self._lock = threading.Lock()
        data, self.warning = load_json_safely(path)
        raw = data.get("seen")
        self._seen = dict.fromkeys(k for k in raw if isinstance(k, str)) if isinstance(raw, list) else {}

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self._seen

    def add(self, keys: Iterable[str]) -> None:
        with self._lock:
            new = [k for k in keys if k not in self._seen]
            if not new:
                return
            self._seen.update(dict.fromkeys(new))
            for k in list(self._seen)[: max(0, len(self._seen) - self.limit)]:
                del self._seen[k]
            self._save()

    def forget(self, keys: Iterable[str]) -> None:
        with self._lock:
            known = [k for k in keys if k in self._seen]
            for k in known:
                self._seen.pop(k, None)
            if known:
                self._save()

    def _save(self) -> None:
        try:
            atomic_write_json(self.path, {"version": 1, "seen": list(self._seen)})
        except OSError as exc:
            print(f"[chive] could not save {self.path.name}: {exc}", file=sys.stderr)
