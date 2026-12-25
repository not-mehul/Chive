"""Real downloads through chive/ytdlp_runner.py and real yt-dlp — offline, from
a local HTTP server. Skipped when the yt_dlp module isn't installed."""

import hashlib
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import support
from support import (
    HAS_FFMPEG,
    MediaServer,
    make_audio,
    make_image,
    make_item,
    make_manager,
    make_video,
    probe,
    status_of,
    wait_for,
)

from chive import commands, config, ytdlp
from chive.settings import Settings


@unittest.skipUnless(ytdlp.runner_cmd(), "yt_dlp module not installed")
class RunnerIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = MediaServer()
        cls.url = cls.media.add("ep.mp3", 256 * 1024)

    @classmethod
    def tearDownClass(cls):
        cls.media.close()

    def setUp(self):
        # Random bytes aren't a real MP3, so skip ffmpeg metadata embedding.
        self.m = make_manager(start_dispatcher=True, embed_metadata=False)
        self.addCleanup(self.m.shutdown)

    def _download(self, vid, title, url=None, extra=()):
        real = self.m.build_command
        # Patch *before* queueing: once the queue is running, the dispatcher
        # may start the new item immediately.
        with mock.patch.object(self.m, "build_command",
                               side_effect=lambda i: real(i)[:-2] + list(extra) + ["--", i.url]):
            (it,) = self.m.add([{"video_id": vid, "url": url or self.url, "title": title,
                                 "collection": "Show"}], None, [], source="podcast")
            self.m.start()
            wait_for(lambda: status_of(self.m, it.id) in ("completed", "failed"), timeout=60)
        return self.m.item(it.id)

    def test_download_with_readable_log(self):
        it = self._download("g-1", "Ep")
        self.assertEqual((it["status"], it["message"]), ("completed", "Saved"), it["message"])
        self.assertTrue(it["output_file"].endswith(".mp3"))
        log = self.m.get_log(it["id"])
        self.assertTrue(any("[download] Destination" in ln for ln in log))   # not silenced
        self.assertTrue(any(ln.startswith("[progress]") for ln in log))
        self.assertFalse(any("[YTPROG]" in ln for ln in log))
        self.assertFalse(any("ChivePlan" in ln for ln in log))               # internal step hidden

    def test_same_titled_episodes_are_both_saved(self):
        a = self._download("guid-a", "Trailer")
        b = self._download("guid-b", "Trailer", url=self.media.add("ep2.mp3", 64 * 1024))
        self.assertEqual((a["message"], b["message"]), ("Saved", "Saved"))
        self.assertNotEqual(a["output_file"], b["output_file"])
        files = sorted(p.name for p in (self.m.download_dir / "Show").iterdir())
        self.assertEqual(len(files), 2)
        have = self.m.podcast_downloaded("Show", [{"video_id": "guid-a", "title": "Trailer"},
                                                  {"video_id": "guid-c", "title": "Trailer"}])
        self.assertEqual(have, {"guid-a"})

    def test_archive_skip_is_reported(self):
        archive = str(self.m.download_dir / "archive.txt")
        extra = ["--download-archive", archive]
        first = self._download("g-2", "A", extra=extra)
        self.assertEqual(first["message"], "Saved")
        again = self._download("g-3", "B", extra=extra)
        self.assertEqual((again["status"], again["message"]),
                         ("completed", "Skipped — already in archive"))

    def test_download_again_replaces_the_file(self):
        first = self._download("again", "Again")
        path = Path(first["output_file"])
        path.write_bytes(b"old")
        (it,) = self.m.add([{"video_id": "again", "url": self.url, "title": "Again",
                             "collection": "Show", "force": True}], None, [], source="podcast")
        wait_for(lambda: status_of(self.m, it.id) in ("completed", "failed"), timeout=60)
        self.assertEqual(self.m.item(it.id)["message"], "Saved")
        self.assertEqual(path.stat().st_size, 256 * 1024)

    def test_downloads_run_in_utf8_whatever_the_system_uses(self):
        # cp1252 is what Python uses for a pipe on most Windows systems.
        with mock.patch.dict(os.environ, {"PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}):
            it = self._download("g-utf8", "日本語")
        self.assertEqual(it["message"], "Saved")
        self.assertTrue(any("filepath:" in ln and "日本語" in ln for ln in self.m.get_log(it["id"])))
        self.assertTrue(Path(it["output_file"]).is_file())
        self.assertIn("日本語", it["output_file"])

    def test_an_address_is_never_read_as_an_option(self):
        # Past the queue's own check, so this exercises the `--` alone.
        marker = support.tmpdir() / "ran"
        (it,) = self.m.add([{"video_id": "opt", "url": self.url, "title": "Opt",
                             "collection": "Show"}], None, [], source="podcast")
        self.m._items[it.id].url = f"--print-to-file=x {marker}"
        self.m.start()
        wait_for(lambda: status_of(self.m, it.id) in ("completed", "failed"), timeout=60)
        self.assertEqual(status_of(self.m, it.id), "failed")
        self.assertFalse(any("no such option" in ln or "Usage" in ln for ln in self.m.get_log(it.id)))
        self.assertTrue(any("is not a valid URL" in ln for ln in self.m.get_log(it.id)))

    def test_shutdown_then_resume_from_partial_file(self):
        self.media.delay = 0.05
        self.addCleanup(setattr, self.media, "delay", 0.0)
        url = self.media.add("slow.mp3", 1024 * 1024)
        (it,) = self.m.add([{"video_id": "slow", "url": url, "title": "Slow",
                             "collection": "Show"}], None, [], source="podcast")
        self.m.start()
        wait_for(lambda: (self.m.item(it.id) or {}).get("progress", 0) > 10, timeout=30)
        self.m.shutdown()
        restarted = support.QueueManager(state_file=self.m.state_file,
                                         item_log_dir=self.m.item_log_dir)
        self.addCleanup(restarted.shutdown)
        self.media.delay = 0.0
        restarted.start()
        wait_for(lambda: status_of(restarted, it.id) == "completed", timeout=60)
        log = restarted.get_log(it.id)
        self.assertTrue(any("Resuming download at byte" in ln for ln in log), "\n".join(log))
        self.assertTrue(any("resuming: Slow" in ln for ln in log))


@unittest.skipUnless(ytdlp.runner_cmd() and HAS_FFMPEG, "needs the yt_dlp module and ffmpeg")
class MusicIntegrationTests(unittest.TestCase):
    """Real music downloads through yt-dlp + the runner's tagger/splitter."""

    @classmethod
    def setUpClass(cls):
        cls.media = MediaServer()
        d = support.tmpdir()
        cls.album_url = cls.media.add("album.mp3", 1)
        cls.media.files["album.mp3"] = make_audio(d / "album.mp3", 30).read_bytes()
        cls.cover_url = cls.media.add("thumb.png", 1)
        cls.media.files["thumb.png"] = make_image(d / "thumb.png").read_bytes()

    @classmethod
    def tearDownClass(cls):
        cls.media.close()

    def test_full_album_is_split_into_tagged_tracks(self):
        """yt-dlp only learns chapters from a real site, so feed it an info JSON
        (as a site extractor would produce) via --load-info-json."""
        d = support.tmpdir()
        info = d / "album.info.json"
        info.write_text(json.dumps({
            "id": "albumvid001", "title": "Band - Allium (Full Album)", "uploader": "Band - Topic",
            "url": self.album_url, "ext": "mp3", "extractor": "generic", "extractor_key": "Generic",
            "webpage_url": self.album_url, "duration": 30, "thumbnail": self.cover_url,
            "chapters": [{"start_time": 0, "end_time": 10, "title": "01. Shoots"},
                         {"start_time": 10, "end_time": 20, "title": "Band - Bulbs (Official Audio)"},
                         {"start_time": 20, "end_time": 30, "title": "Blossom"}]}))
        folder = d / "Music" / "Band" / "Allium"
        tags = {"mode": "album", "artist": "Band", "album": "Allium", "album_artist": "Band", "date": "2024",
                "square": True, "cover_save": str(folder / "cover.jpg")}
        out = subprocess.run(
            [*ytdlp.runner_cmd(), "--load-info-json", str(info), "--newline", "--no-colors",
             "-o", str(folder / "Allium.%(ext)s"), "--no-quiet", "--chive-tags", json.dumps(tags)],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        reported = [json.loads(ln[8:]) for ln in out.stdout.splitlines() if ln.startswith("[YTFILE]")]
        self.assertEqual([f["title"] for f in reported], ["Shoots", "Bulbs", "Blossom"])
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["01 - Shoots.mp3", "02 - Bulbs.mp3", "03 - Blossom.mp3", "cover.jpg"])
        p = probe(folder / "02 - Bulbs.mp3")
        self.assertEqual((p["tags"]["title"], p["tags"]["track"], p["tags"]["album"], p["tags"]["artist"],
                          p["tags"]["date"]), ("Bulbs", "2/3", "Allium", "Band", "2024"))
        self.assertIn(("video", "mjpeg", 1), p["streams"])

    def test_queued_track_is_tagged_and_lands_in_the_library(self):
        m = make_manager(start_dispatcher=True)
        self.addCleanup(m.shutdown)
        (it,) = m.add([{"video_id": "t1", "url": self.album_url, "title": "Green Shoots",
                        "thumbnail": self.cover_url, "artist": "The Chives", "album": "Allium",
                        "year": "2024", "track": 3, "track_total": 9, "music_mode": "track"}],
                      None, [], source="music")
        m.start()
        wait_for(lambda: status_of(m, it.id) in ("completed", "failed"), timeout=60)
        item = m.item(it.id)
        self.assertEqual(item["status"], "completed", item["message"])
        path = m.download_dir / "Music" / "The Chives" / "Allium" / "03 - Green Shoots.mp3"
        self.assertEqual(item["output_file"], str(path))
        tags = probe(path)["tags"]
        self.assertEqual((tags["title"], tags["track"], tags["album"]), ("Green Shoots", "3/9", "Allium"))
        lib = m.library.get("Music/The Chives/Allium/03 - Green Shoots.mp3")
        self.assertEqual((lib["source"], lib["video_id"], lib["artist"]), ("music", "t1", "The Chives"))
        log = m.get_log(it.id)
        self.assertIn("[postprocess] ChiveFinish", log)


@unittest.skipUnless(ytdlp.module_available(), "yt_dlp module not installed")
class FormatSelectionTests(unittest.TestCase):
    """What each quality really picks, decided by yt-dlp from a format list."""

    AUDIO = [dict(format_id="m4a", ext="m4a", vcodec="none", acodec="mp4a.40.2", abr=128),
             dict(format_id="opus", ext="webm", vcodec="none", acodec="opus", abr=140)]

    @staticmethod
    def _video(fid, height, ext, width=None, fps=30):
        return dict(format_id=fid, height=height, width=width or height * 16 // 9, ext=ext, fps=fps,
                    vcodec="avc1" if ext == "mp4" else "vp9", acodec="none")

    def _pick(self, quality, formats):
        import yt_dlp
        cmd = commands.build_command(make_item(quality=quality), Settings())
        opts = yt_dlp.parse_options(cmd[len(ytdlp.runner_cmd()):]).ydl_opts
        with yt_dlp.YoutubeDL({"format": opts["format"], "format_sort": opts.get("format_sort", []),
                               "quiet": True, "no_warnings": True}) as ydl:
            info = {"id": "x", "title": "t", "extractor": "e", "extractor_key": "E", "webpage_url": "http://x",
                    "formats": [{"url": "http://x/" + f["format_id"], "protocol": "https", **f} for f in formats]}
            return ydl.process_video_result(info, download=False)["format_id"]

    def test_resolution_comes_before_container(self):
        v = self._video
        formats = [v("mp4-720", 720, "mp4"), v("webm-1080", 1080, "webm"), v("mp4-1080", 1080, "mp4"),
                   v("webm-2160", 2160, "webm"), *self.AUDIO]
        self.assertEqual(self._pick("4k", formats), "webm-2160+m4a")
        self.assertEqual(self._pick("1080p", formats), "mp4-1080+m4a")      # MP4 between equals
        self.assertEqual(self._pick("720p", formats), "mp4-720+m4a")

    def test_vertical_video_uses_its_short_side(self):
        formats = [self._video("hd", 1920, "mp4", width=1080), self._video("sd", 1280, "mp4", width=720), *self.AUDIO]
        self.assertEqual(self._pick("1080p", formats), "hd+m4a")
        self.assertEqual(self._pick("720p", formats), "sd+m4a")

    def test_the_closest_is_used_when_nothing_is_small_enough(self):
        formats = [self._video("uhd", 2160, "mp4"), self._video("qhd", 1440, "mp4"), *self.AUDIO]
        self.assertEqual(self._pick("1080p", formats), "qhd+m4a")

    def test_every_quality_copes_with_a_single_unknown_file(self):
        for quality in config.QUALITY_PRESETS:
            self.assertEqual(self._pick(quality, [dict(format_id="0", ext="mp4")]), "0", quality)


@unittest.skipUnless(ytdlp.runner_cmd() and HAS_FFMPEG, "needs the yt_dlp module and ffmpeg")
class VideoIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = MediaServer()
        d = support.tmpdir()
        for path in (make_video(d / "clip.webm"), make_video(d / "clip.mp4"), make_audio(d / "clip.mp3", 1),
                     make_image(d / "thumb.jpg")):
            cls.media.add(path.name, 1)
            cls.media.files[path.name] = path.read_bytes()
        cls.base = cls.media.add("x", 1)[:-1]

    @classmethod
    def tearDownClass(cls):
        cls.media.close()

    def _from_site(self, ext, title="Clip", **env):
        """Chive's own command, run on what a site's extractor would report."""
        d = support.tmpdir()
        info = d / "v.info.json"
        info.write_text(json.dumps({
            "id": "abcdefghijk", "title": title, "uploader": "Chan", "extractor": "youtube",
            "extractor_key": "Youtube", "webpage_url": self.base, "thumbnail": self.base + "thumb.jpg",
            "formats": [{"format_id": "1", "url": self.base + "clip." + ext, "ext": ext, "height": 240,
                         "width": 320, "vcodec": "x", "acodec": "x", "protocol": "http"}]}))
        s = Settings()
        s.update({"download_dir": str(d / "dl"), "use_archive": False})
        cmd = commands.build_command(make_item(), s)[:-2] + ["--load-info-json", str(info)]
        out = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                             env={**os.environ, **env})
        files = [json.loads(ln[8:]) for ln in out.stdout.splitlines() if ln.startswith("[YTFILE]")]
        return out, files, d / "dl"

    def test_webm_without_room_for_a_thumbnail_is_not_a_failure(self):
        out, files, folder = self._from_site("webm")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("thumbnail could not be embedded", out.stdout)
        self.assertEqual([p.name for p in folder.rglob("*") if p.is_file()], ["Clip [abcdefghijk].webm"])
        self.assertTrue(files[0]["path"].endswith("Clip [abcdefghijk].webm"))

    def test_mp4_still_gets_its_thumbnail(self):
        out, files, folder = self._from_site("mp4")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(1, [pic for _, _, pic in probe(files[0]["path"])["streams"]])
        self.assertEqual(len([p for p in folder.rglob("*") if p.is_file()]), 1)

    def test_long_non_latin_title_in_a_legacy_encoding(self):
        # cp1252 is what Python uses for a pipe on most Windows systems.
        out, files, _ = self._from_site("webm", title="長い題名" * 25, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        name = Path(files[0]["path"]).name
        self.assertTrue(name.startswith("長い題名") and name.endswith(" [abcdefghijk].webm"), name)
        self.assertTrue(Path(files[0]["path"]).is_file())

    def test_direct_links_to_files_in_any_site_mode(self):
        m = make_manager(start_dispatcher=True)
        self.addCleanup(m.shutdown)
        items = m.add([{"video_id": n, "url": self.base + n, "title": n} for n in ("clip.mp4", "clip.mp3")],
                      "1080p", [], source="web")
        m.start()
        for it in items:
            wait_for(lambda it=it: status_of(m, it.id) in ("completed", "failed"), timeout=60)
            self.assertEqual(m.item(it.id)["message"], "Saved")


@unittest.skipUnless(ytdlp.runner_cmd() and HAS_FFMPEG and os.name != "nt", "needs yt_dlp, ffmpeg and symlinks")
class SponsorCutTests(unittest.TestCase):
    """A 10-second video with a sponsor from 2 to 5 s, and a stand-in for the
    SponsorBlock service."""

    def setUp(self):
        d = support.tmpdir()
        self.media = MediaServer()
        self.addCleanup(self.media.close)
        base = self.media.add("clip.mp4", 1).removesuffix("clip.mp4")
        self.media.files["clip.mp4"] = make_video(d / "clip.mp4", 10).read_bytes()
        segment = {"segment": [2, 5], "category": "sponsor", "actionType": "skip", "videoDuration": 10, "UUID": "x"}
        sha = hashlib.sha256(b"abcdefghijk").hexdigest()[:4]
        self.media.files[f"api/skipSegments/{sha}"] = json.dumps(
            [{"videoID": "abcdefghijk", "segments": [segment]}]).encode()
        info = d / "v.info.json"
        info.write_text(json.dumps({
            "id": "abcdefghijk", "title": "Clip", "extractor": "youtube", "extractor_key": "Youtube",
            "webpage_url": base, "duration": 10,
            "formats": [{"format_id": "1", "url": base + "clip.mp4", "ext": "mp4", "height": 240, "width": 320,
                         "vcodec": "avc1", "acodec": "mp4a", "protocol": "http"}]}), encoding="utf-8")
        self.s = Settings()
        self.s.update({"download_dir": str(d / "dl"), "use_archive": False, "embed_thumbnail": False})
        self.cmd = commands.build_command(make_item(sponsorblock=["sponsor"]), self.s)[:-2] + [
            "--sponsorblock-api", base.rstrip("/"), "--load-info-json", str(info)]
        self.tools = support.tmpdir()

    def _run(self, *tools):
        """Download with only these programs installed."""
        for tool in tools:
            (self.tools / tool).symlink_to(shutil.which(tool))
        r = subprocess.run(self.cmd, capture_output=True, encoding="utf-8", timeout=60,
                           env={**os.environ, "PATH": str(self.tools)})
        files = list(Path(self.s.download_dir).rglob("*.mp4"))
        return r.returncode, r.stdout + r.stderr, files

    def test_the_cut_is_the_same_without_ffprobe(self):
        for tools in (("ffmpeg",), ("ffprobe",)):                # the second round has both
            rc, out, files = self._run(*tools)
            self.assertEqual((rc, len(files)), (0, 1), out)
            self.assertAlmostEqual(probe(files[0])["duration"], 7, delta=0.5)
            files[0].unlink()

    def test_without_ffmpeg_the_error_names_ffmpeg(self):
        rc, out, _ = self._run()
        self.assertNotEqual(rc, 0)
        self.assertIn("ffmpeg not found", out)
        self.assertNotIn("ffprobe", out)


if __name__ == "__main__":
    unittest.main()
