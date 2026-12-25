"""The library (index, listing, safe file access, delete), local podcast
feeds, OPML, followed-show syncing, and their API endpoints."""

import json
import os
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import support
from support import fake_command, make_manager, status_of, wait_for

from chive import catalog, feeds, library, podcasts, subscriptions, youtube
from chive.api import create_app
from chive.manager import QueueManager
from chive.playback import Playback


def _populate(root: Path) -> None:
    files = {
        "Uploader/A Video [abcDEF12345].mp4": 3000,
        "Garden Talk/Ep One [245be930].mp3": 2000,
        "Garden Talk/cover.jpg": 10,
        "Music/Band/Album/01 - Intro.mp3": 1000,
        "Music/Band/Album/02 - Song.mp3": 1500,
        "Music/Band/Album/cover.jpg": 10,
        "Web/Vimeo/Someone/Talk [42].webm": 500,
        "loose.mp3": 100,
        "notes.txt": 5,
        ".hidden.mp3": 5,
    }
    for rel, size in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        catalog.invalidate()
        self.root = support.tmpdir()
        _populate(self.root)
        self.index = catalog.LibraryIndex(support.tmpdir() / "library.json")

    def test_listing_merges_scan_and_index(self):
        self.index.record(self.root, [{"path": str(self.root / "Music/Band/Album/02 - Song.mp3"),
                                       "title": "Song", "track": 2}],
                          {"source": "music", "collection": "Album", "artist": "Band", "video_id": "vid"})
        lib = catalog.list_library(self.root, self.index)
        by_path = {i["path"]: i for i in lib["items"]}
        self.assertEqual(lib["total"], 6)                                  # media only, no hidden/txt
        song = by_path["Music/Band/Album/02 - Song.mp3"]
        self.assertEqual((song["title"], song["track"], song["artist"]), ("Song", 2, "Band"))
        self.assertEqual(song["cover"], "Music/Band/Album/cover.jpg")
        video = by_path["Uploader/A Video [abcDEF12345].mp4"]
        self.assertEqual((video["title"], video["source"], video["kind"]), ("A Video", "youtube", "video"))
        self.assertEqual(by_path["Garden Talk/Ep One [245be930].mp3"]["source"], "podcast")
        self.assertEqual(by_path["Web/Vimeo/Someone/Talk [42].webm"]["source"], "web")
        self.assertEqual(by_path["loose.mp3"]["source"], "other")
        self.assertEqual(lib["counts"], {"youtube": 1, "podcast": 1, "music": 2, "web": 1, "other": 1})
        self.assertEqual(self.index.ids(self.root, "music"), {"vid"})
        self.assertEqual(self.index.ids(self.root, "youtube"), set())
        self.assertEqual(self.index.ids(support.tmpdir(), "music"), set())           # another folder

    def test_search_filter_sort_and_paging(self):
        L = lambda **kw: catalog.list_library(self.root, self.index, **kw)
        self.assertEqual([i["path"] for i in L(query="garden")["items"]], ["Garden Talk/Ep One [245be930].mp3"])
        self.assertEqual(L(source="music")["total"], 2)
        self.assertEqual(L(sort="size")["items"][0]["path"], "Uploader/A Video [abcDEF12345].mp4")
        self.assertEqual([i["title"] for i in L(sort="collection", source="music")["items"]],
                         ["01 - Intro", "02 - Song"])
        page = L(sort="title", offset=2, limit=2)
        self.assertEqual((len(page["items"]), page["total"]), (2, 6))

    def test_groups_are_the_folders(self):
        self.index.record(self.root, [{"path": str(self.root / f"Music/Band/Album/{n}.mp3"), "title": n, "track": t}
                                      for t, n in ((1, "01 - Intro"), (2, "02 - Song"))],
                          {"source": "music", "collection": "The Album", "artist": "Band", "thumbnail": "https://t/1"})
        G = lambda **kw: catalog.list_groups(self.root, self.index, **kw)
        d = G(sort="title")
        self.assertEqual([(g["name"], g["folder"], g["count"]) for g in d["groups"]], [
            ("Garden Talk", "Garden Talk", 1), ("Loose files", "", 1), ("Someone", "Web/Vimeo/Someone", 1),
            ("The Album", "Music/Band/Album", 2), ("Uploader", "Uploader", 1)])
        album = d["groups"][3]
        self.assertEqual((album["artist"], album["cover"], album["thumbnail"], album["size"], album["kind"]),
                         ("Band", "Music/Band/Album/cover.jpg", "https://t/1", 2500, "audio"))
        self.assertEqual((d["total"], d["counts"]["music"]), (5, 2))
        self.assertEqual([g["name"] for g in G(source="music")["groups"]], ["The Album"])
        self.assertEqual([(g["name"], g["count"]) for g in G(query="intro")["groups"]], [("The Album", 1)])
        self.assertEqual(G(sort="size")["groups"][0]["name"], "Uploader")
        os.utime(self.root / "loose.mp3", (2e9, 2e9))
        catalog.invalidate()
        self.assertEqual(G()["groups"][0]["folder"], "")                  # newest first
        L = lambda f: [i["title"] for i in catalog.list_library(self.root, self.index, folder=f, sort="collection")["items"]]
        self.assertEqual(L("Music/Band/Album"), ["01 - Intro", "02 - Song"])
        self.assertEqual((L(""), L("Music")), (["loose"], []))

    def test_episodes_play_in_the_order_they_came_out(self):
        for n, (name, date) in enumerate((("B", "20250101"), ("A", "2025-02-01"), ("C", "20241231"))):
            p = self.root / "Pod" / f"{name}.mp3"
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(b"x")
            self.index.record(self.root, [{"path": str(p)}], {"source": "podcast", "title": name, "date": date, "video_id": str(n)})
        catalog.invalidate()
        got = catalog.list_library(self.root, self.index, folder="Pod", sort="collection")
        self.assertEqual([i["title"] for i in got["items"]], ["C", "B", "A"])

    def test_resolve_rel_refuses_escapes(self):
        outside = self.root.parent / "outside.mp3"
        outside.write_bytes(b"x")
        for bad in ("../outside.mp3", "/etc/passwd", "", "notes.txt", "Garden Talk", "a\x00b.mp3"):
            with self.assertRaises((ValueError, FileNotFoundError)):
                catalog.resolve_rel(self.root, bad)
        with self.assertRaises(FileNotFoundError):
            catalog.resolve_rel(self.root, "missing.mp3")
        link = self.root / "link.mp3"
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("symlinks not available")
        with self.assertRaises(ValueError):                   # a symlink pointing outside
            catalog.resolve_rel(self.root, "link.mp3")

    def test_delete_removes_sidecars_archive_entry_and_empty_folders(self):
        video = self.root / "Uploader" / "A Video [abcDEF12345].mp4"
        (video.parent / "A Video [abcDEF12345].en.srt").write_text("subs")
        (video.parent / "A Video [abcDEF12345].info.json").write_text("{}")
        (self.root / "archive.txt").write_text("youtube abcDEF12345\nyoutube keepme12345\n")
        result = catalog.delete(self.root, "Uploader/A Video [abcDEF12345].mp4", self.index)
        self.assertEqual(len(result["removed"]), 3)
        self.assertTrue(result["archive_cleared"])
        self.assertEqual((self.root / "archive.txt").read_text(), "youtube keepme12345\n")
        self.assertFalse((self.root / "Uploader").exists())          # pruned
        # An album folder with only its cover left is pruned too.
        catalog.delete(self.root, "Music/Band/Album/01 - Intro.mp3", self.index)
        self.assertTrue((self.root / "Music/Band/Album").exists())
        catalog.delete(self.root, "Music/Band/Album/02 - Song.mp3", self.index)
        self.assertFalse((self.root / "Music").exists())
        with self.assertRaises(ValueError):
            catalog.delete(self.root, "Garden Talk/cover.jpg", self.index)   # images aren't deletable

    def test_index_survives_reload_and_forgets(self):
        path = support.tmpdir() / "lib.json"
        idx = catalog.LibraryIndex(path)
        idx.record(self.root, [{"path": str(self.root / "loose.mp3")}, {"path": "/elsewhere.mp3"}],
                   {"source": "music", "video_id": "x", "title": "Loose"})
        again = catalog.LibraryIndex(path)
        self.assertEqual(set(again.snapshot()), {"loose.mp3"})          # outside paths ignored
        self.assertEqual(again.get("loose.mp3")["title"], "Loose")
        again.forget("loose.mp3")
        self.assertIsNone(catalog.LibraryIndex(path).get("loose.mp3"))


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.path = support.tmpdir() / "playback.json"
        self.p = Playback(self.path)

    def test_goes_on_where_you_stopped_until_it_is_played(self):
        self.assertEqual(self.p.note("a", 8, 600)["position"], 0)             # hardly begun
        self.assertEqual(self.p.note("a", 200.04, 600)["position"], 200)
        self.assertEqual(Playback(self.path).of("a")["position"], 200)
        done = self.p.note("a", 580, 600)
        self.assertEqual((done["position"], done["played"]), (0, True))
        again = self.p.note("a", 100, 600)                                  # played, and on again
        self.assertEqual((again["position"], again["played"]), (100, True))
        self.assertFalse(self.p.note("short", 9, 20)["played"])              # a short clip isn't over at once
        self.assertEqual(self.p.note("live", 100, None)["position"], 100)
        self.p.forget("a")
        self.assertEqual(Playback(self.path).of("a"), {"position": 0, "played": False, "played_at": None})

    def test_bad_values_and_damaged_files(self):
        for bad in ((float("nan"), 5), (-1, 5), (5, float("inf")), ("x", 5)):
            with self.assertRaises(ValueError):
                self.p.note("a", *bad)
        self.path.write_text('{"files": {"a": 5, "b": {"at": "x", "when": 1}, "c": {"at": 50, "when": 1}}}')
        p = Playback(self.path)
        self.assertEqual([p.of(k)["position"] for k in "abc"], [0, 0, 50])


class FeedTests(unittest.TestCase):
    def setUp(self):
        catalog.invalidate()
        self.root = support.tmpdir()
        _populate(self.root)
        self.index = catalog.LibraryIndex(support.tmpdir() / "library.json")
        self.index.record(self.root, [{"path": str(self.root / "Garden Talk/Ep One [245be930].mp3"),
                                       "title": "Ep <One> & Two"}],
                          {"source": "podcast", "video_id": "guid-1", "artist": "Host",
                           "date": "2025-06-10", "duration": 3725})

    def test_archived_shows(self):
        shows = feeds.archived_shows(self.root, self.index)
        self.assertEqual(shows, [{"name": "Garden Talk", "slug": "Garden%20Talk", "episodes": 1,
                                  "cover": "Garden Talk/cover.jpg"}])

    def test_rss_is_valid_and_escaped(self):
        xml = feeds.podcast_rss(self.root, "Garden Talk", self.index, "http://127.0.0.1:8765/")
        root = ET.fromstring(xml)                                         # well-formed despite <, &
        item = root.find("channel/item")
        self.assertEqual(item.findtext("title"), "Ep <One> & Two")
        self.assertEqual(item.findtext("guid"), "guid-1")
        self.assertEqual(item.findtext("pubDate"), "Tue, 10 Jun 2025 00:00:00 GMT")
        enc = item.find("enclosure")
        self.assertTrue(enc.get("url").startswith("http://127.0.0.1:8765/api/library/file?path=Garden%20Talk%2F"))
        self.assertEqual((enc.get("length"), enc.get("type")), ("2000", "audio/mpeg"))
        self.assertEqual(item.findtext("{http://www.itunes.com/dtds/podcast-1.0.dtd}duration"), "1:02:05")
        self.assertIsNone(feeds.podcast_rss(self.root, "Uploader", self.index, "http://x/"))

    def test_opml_roundtrip(self):
        follows = [{"feed_url": "https://a/feed", "name": "A & B"}, {"feed_url": "http://c/rss", "name": "C"}]
        parsed = feeds.opml_import(feeds.opml_export(follows))
        self.assertEqual(parsed, follows)

    def test_opml_import_variants(self):
        nested = """<opml version="1.0"><body><outline text="Podcasts">
          <outline text="X" xmlUrl="https://x/feed"/><outline title="Y" xmlurl="https://y/feed"/>
          <outline text="bad" xmlUrl="file:///etc/passwd"/><outline text="dup" xmlUrl="https://x/feed"/>
        </outline></body></opml>"""
        self.assertEqual([s["feed_url"] for s in feeds.opml_import(nested)], ["https://x/feed", "https://y/feed"])
        for bad in ("<rss/>", "not xml", '<!DOCTYPE x [<!ENTITY a "b">]><opml/>'):
            with self.assertRaises(ValueError):
                feeds.opml_import(bad)


def _feed(*eps):
    return {"podcast": "Show", "author": "Host", "artwork": "https://a/art.jpg", "episodes": [
        {"video_id": g, "url": f"https://cdn/{g}.mp3", "title": f"Ep {g}", "upload_date": d,
         "collection": "Show", "author": "Host", "artwork": "https://a/art.jpg"} for g, d in eps]}


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.m = make_manager()

    def test_follow_unfollow_import(self):
        subscriptions.follow(self.m, "https://a/feed", "A", since="20250101")
        subscriptions.follow(self.m, "https://a/feed", "A again")             # re-follow replaces
        self.assertEqual([f["name"] for f in subscriptions.follows(self.m)], ["A again"])
        with self.assertRaises(ValueError):
            subscriptions.follow(self.m, "file:///x")
        added = subscriptions.import_opml(self.m, feeds.opml_export(
            [{"feed_url": "https://a/feed", "name": "A"}, {"feed_url": "https://b/feed", "name": "B"}]))
        self.assertEqual(added, 1)
        subscriptions.unfollow(self.m, "https://a/feed")
        self.assertEqual([f["feed_url"] for f in subscriptions.follows(self.m)], ["https://b/feed"])

    def test_new_episodes_since_following(self):
        eps = subscriptions.new_episodes(_feed(("old", "20240101"), ("new", "20250301"), ("nodate", "")),
                                         "20250101", have=set())
        self.assertEqual([e["video_id"] for e in eps], ["new"])

    def test_sync_queues_only_new_unqueued_episodes(self):
        subscriptions.follow(self.m, "https://a/feed", "Show", since="20250101")
        feed = _feed(("old", "20240101"), ("n1", "20250301"), ("n2", "20250302"))
        with mock.patch.object(podcasts, "load_feed", return_value=feed) as load:
            first = subscriptions.sync(self.m)
            again = subscriptions.sync(self.m)
        self.assertTrue(load.call_args.kwargs["fresh"])                   # always re-fetched
        self.assertEqual((first["added"], again["added"]), (2, 0))
        queued = self.m.snapshot()
        self.assertEqual(sorted(i["video_id"] for i in queued), ["n1", "n2"])
        self.assertEqual(queued[0]["extra"]["tags"]["artist"], "Host")      # tagged from the feed
        self.assertGreater(self.m.settings_copy().podcast_last_sync, 0)

    def _sync(self, feed):
        with mock.patch.object(podcasts, "load_feed", return_value=feed):
            return subscriptions.sync(self.m)["added"]

    def test_removed_and_deleted_episodes_stay_gone(self):
        subscriptions.follow(self.m, "https://a/feed", "Show", since="20250101")
        folder = self.m.download_dir / "Show"
        folder.mkdir(parents=True)
        on_disk = folder / library.podcast_filename("Ep had", "had", "mp3")
        on_disk.write_bytes(b"x")
        feed = _feed(("had", "20250301"), ("n1", "20250302"))
        self.assertEqual(self._sync(feed), 1)
        on_disk.unlink()
        self.m.remove(self.m.snapshot()[0]["id"])
        self.assertEqual(self._sync(feed), 0)
        # …also after a restart; and a genuinely new episode still arrives.
        self.m = QueueManager(state_file=self.m.state_file, item_log_dir=self.m.item_log_dir,
                              start_dispatcher=False)
        self.assertEqual(self._sync(_feed(("n1", "20250302"), ("n2", "20250303"))), 1)

    def test_shows_with_the_same_episode_ids_do_not_hide_each_other(self):
        feed = _feed(("1", "20250301"))
        other = {"podcast": "Other", "artwork": None,
                 "episodes": [{**feed["episodes"][0], "collection": "Other"}]}
        subscriptions.follow(self.m, "https://a/feed", "Show", since="20250101")
        self.assertEqual(self._sync(feed), 1)
        self.assertEqual(self._sync(other), 1)                  # both episode "1"s are queued
        self.assertEqual([i["collection"] for i in self.m.snapshot()], ["Show", "Other"])

    def test_clearing_a_failed_episode_lets_it_be_tried_again(self):
        subscriptions.follow(self.m, "https://a/feed", "Show", since="20250101")
        feed = _feed(("bad", "20250301"), ("stopped", "20250301"))
        self.assertEqual(self._sync(feed), 2)
        for it in self.m._items.values():
            it.status = "failed" if it.video_id == "bad" else "cancelled"
        self.m.clear_finished()
        self.assertEqual(self._sync(feed), 1)
        self.assertEqual(self.m.snapshot()[0]["video_id"], "bad")

    def test_one_broken_feed_does_not_stop_the_others(self):
        # A space makes http.client raise InvalidURL, which is not an OSError.
        subscriptions.follow(self.m, "http://127.0.0.1/a feed", "Bad address")
        subscriptions.follow(self.m, "https://b/feed", "Odd")
        subscriptions.follow(self.m, "https://c/feed", "Show", since="20250101")
        real = podcasts.load_feed

        def load(url, fresh=False):
            if url == "https://b/feed":
                raise KeyError("surprise")
            return _feed(("n1", "20250301")) if url == "https://c/feed" else real(url, fresh=fresh)
        with mock.patch.object(podcasts, "load_feed", side_effect=load):
            r = subscriptions.sync(self.m)
        self.assertEqual((r["added"], set(r["errors"])), (1, {"Bad address", "Odd"}))
        self.assertGreater(self.m.settings_copy().podcast_last_sync, 0)

    def test_sync_reports_feed_errors(self):
        subscriptions.follow(self.m, "https://a/feed", "Broken")
        with mock.patch.object(podcasts, "load_feed", side_effect=RuntimeError("404")):
            r = subscriptions.sync(self.m)
        self.assertEqual(r["errors"], {"Broken": "404"})

    def test_auto_sync_due_and_run(self):
        auto = subscriptions.AutoSync(self.m)
        self.assertFalse(auto.due())                                       # off by default
        subscriptions.follow(self.m, "https://a/feed", "Show", since="20250101")
        self.m.update_settings({"podcast_sync_hours": 6})
        self.assertTrue(auto.due())
        q = self.m.listen()
        with mock.patch.object(podcasts, "load_feed", return_value=_feed(("n1", "20250301"))):
            result = auto.run_once()
        self.assertEqual(result["added"], 1)
        self.assertTrue(self.m.is_running())                               # started the queue
        events = [json.loads(q.get_nowait())["type"] for _ in range(q.qsize())]
        self.assertIn("notice", events)
        self.assertFalse(auto.due())                                       # just synced
        self.assertTrue(auto.due(now=time.time() + 7 * 3600))
        self.m.pause()

    def test_auto_sync_respects_hold(self):
        subscriptions.follow(self.m, "https://a/feed", "Show", since="20250101")
        self.m.update_settings({"podcast_sync_hours": 6})
        self.m.start()
        self.m.pause()                                                    # Hold
        q = self.m.listen()
        with mock.patch.object(podcasts, "load_feed", return_value=_feed(("n1", "20250301"))):
            self.assertEqual(subscriptions.AutoSync(self.m).run_once()["added"], 1)
        self.assertFalse(self.m.is_running())
        events = [json.loads(q.get_nowait()) for _ in range(q.qsize())]
        self.assertTrue(any("on hold" in e.get("message", "") for e in events if e["type"] == "notice"))


class ChannelFollowTests(unittest.TestCase):
    URL = "https://www.youtube.com/@chan"

    def setUp(self):
        self.m = make_manager()
        self.listed = [self.entry("a"), self.entry("b")]
        self.calls = []

        def fetch(url, end, cookies=(), fresh=False):
            self.calls.append((end, fresh))
            return self.listed[:end]
        patcher = mock.patch.object(youtube, "fetch_entries", side_effect=fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def entry(self, vid, **extra):
        return {"id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "title": vid.upper(),
                "channel": "Chan", "playlist_title": "Mix", **extra}

    def sync(self):
        before = {i["id"] for i in self.m.snapshot()}
        r = subscriptions.sync(self.m, "channel")
        self.assertEqual(r["errors"], {})
        return [i["video_id"] for i in self.m.snapshot() if i["id"] not in before]

    def test_only_videos_added_after_following_are_queued_once(self):
        self.m.update_settings({"last_quality": "4k", "last_sponsorblock": ["intro"]})
        (f,) = subscriptions.follow_channel(self.m, "@chan", quality="720p")
        self.assertEqual((f["url"], f["name"], f["quality"]), (self.URL, "Chan", "720p"))
        self.assertEqual(self.sync(), [])
        self.listed[:0] = [self.entry("d"), self.entry("c")]
        self.assertEqual(self.sync(), ["c", "d"])                         # oldest first
        self.assertTrue(self.calls[-1][1], "looks again, not at the cache")
        item = self.m.snapshot()[0]
        self.assertEqual((item["quality"], item["sponsorblock"]), ("720p", ["intro"]))
        self.assertEqual(self.m.settings()["last_quality"], "4k")       # your own choice stays
        for i in self.m.snapshot():
            self.m.remove(i["id"])
        self.assertEqual(self.sync(), [])                                 # removed means removed

    def test_shorts_streams_and_members_videos(self):
        subscriptions.follow_channel(self.m, self.URL)
        self.listed += [self.entry("s", url="https://www.youtube.com/shorts/s"),
                        self.entry("live", live_status="is_live"), self.entry("m", availability="subscriber_only")]
        self.assertEqual(self.sync(), [])
        self.listed[-2]["live_status"] = "was_live"                       # over: now it can be saved
        self.assertEqual(self.sync(), ["live"])
        self.m.update_settings({"cookies_browser": "firefox"})
        self.assertEqual(self.sync(), ["m"])
        subscriptions.follow_channel(self.m, self.URL, shorts=True)       # change of mind: from now on
        self.listed.append(self.entry("s2", url="https://www.youtube.com/shorts/s2"))
        self.assertEqual(self.sync(), ["s2"])

    def test_an_old_video_that_moves_up_is_not_new(self):
        subscriptions.follow_channel(self.m, self.URL)
        self.listed.append(self.entry("old", upload_date="20200101"))
        self.assertEqual(self.sync(), [])
        # …but in a playlist, any video that wasn't there is.
        self.listed = [self.entry("a")]
        subscriptions.follow_channel(self.m, "https://www.youtube.com/playlist?list=PL1")
        self.assertEqual(subscriptions.channel_follows(self.m)[1]["name"], "Mix")
        self.listed.append(self.entry("old2", upload_date="20200101"))
        self.assertIn("old2", self.sync())

    def test_a_long_time_away_looks_past_the_newest(self):
        subscriptions.follow_channel(self.m, self.URL)
        self.listed = [self.entry(f"n{i}") for i in range(70)] + self.listed
        self.assertEqual(len(self.sync()), 70)

    def test_a_failed_video_that_was_cleared_is_tried_again(self):
        subscriptions.follow_channel(self.m, self.URL)
        self.listed.append(self.entry("c"))
        self.assertEqual(self.sync(), ["c"])
        self.m._items[self.m.snapshot()[0]["id"]].status = "failed"
        _, undo = self.m.clear_finished()
        self.m.undo(undo)
        self.assertEqual(self.sync(), [])
        self.m.clear_finished()
        self.assertEqual(self.sync(), ["c"])

    def test_auto_check_covers_channels(self):
        subscriptions.follow_channel(self.m, self.URL)
        self.m.update_settings({"podcast_sync_hours": 6})
        self.listed.append(self.entry("c"))
        self.assertEqual(subscriptions.AutoSync(self.m).run_once()["added"], 1)
        self.assertTrue(self.m.is_running())
        self.m.pause()

    def test_endpoints_and_restart(self):
        client = create_app(self.m).test_client()
        self.assertEqual(client.post("/api/youtube/follow", json={"url": "some name"}).status_code, 400)
        r = client.post("/api/youtube/follow", json={"url": self.URL, "shorts": True, "quality": "nope"})
        self.assertEqual(r.get_json()["follows"][0]["quality"], "1080p")
        fresh = QueueManager(state_file=self.m.state_file, item_log_dir=self.m.item_log_dir, start_dispatcher=False)
        self.assertEqual(subscriptions.channel_follows(fresh), subscriptions.channel_follows(self.m))
        self.assertEqual(client.post("/api/youtube/sync", json={}).get_json()["added"], 0)
        self.assertEqual(client.post("/api/youtube/unfollow", json={"url": self.URL}).get_json()["follows"], [])
        self.listed.clear()
        self.assertEqual(client.post("/api/youtube/follow", json={"url": self.URL}).status_code, 502)


class ManagerLibraryTests(unittest.TestCase):
    def test_ids_follow_the_files(self):
        m = make_manager(use_archive=False)
        clip = m.download_dir / "Web" / "clip.mp4"
        clip.parent.mkdir(parents=True)
        clip.write_bytes(b"x")
        (it,) = m.add([{"video_id": "w1", "url": "https://w/1", "title": "Clip"}], "1080p", [], source="web")
        m._items[it.id].output_file = str(clip)
        m._end_item(m._items[it.id], "completed", "Saved")
        self.assertIn("w1", m.downloaded_ids("web"))
        first = m.download_dir
        m.update_settings({"download_dir": str(support.tmpdir())})
        self.assertNotIn("w1", m.downloaded_ids("web"))            # not in this folder
        m.update_settings({"download_dir": str(first)})
        self.assertIn("w1", m.downloaded_ids("web"))
        clip.unlink()                                          # deleted outside Chive
        m.library_changed()
        self.assertNotIn("w1", m.downloaded_ids("web"))

    def test_archive_counts_only_while_it_is_used(self):
        m = make_manager(use_archive=True)
        m.download_dir.mkdir(parents=True, exist_ok=True)
        (m.download_dir / "archive.txt").write_text("youtube aaaaaaaaaaa\n")
        self.assertIn("aaaaaaaaaaa", m.downloaded_ids())
        m.update_settings({"use_archive": False})
        self.assertNotIn("aaaaaaaaaaa", m.downloaded_ids())

    def test_a_file_counts_for_its_own_source(self):
        m = make_manager(use_archive=False)
        for rel in ("Chan/A [aaaaaaaaaaa].mp4", "Web/Site/Someone/B [bbbbbbbbbbb].mp4",
                    "Music/Artist/Album/01 - C [ccccccccccc].mp3", "Web/D [ddddddddddd].mp4"):
            path = m.download_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        # The last one is by a channel that happens to be called "Web".
        self.assertEqual(m.downloaded_ids("youtube"), {"aaaaaaaaaaa", "ddddddddddd"})
        self.assertEqual(m.downloaded_ids("music"), set())

    def test_recorded_episode_counts_only_for_its_show(self):
        m = make_manager()
        f = m.download_dir / "renamed.mp3"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
        m.library.record(m.download_dir, [{"path": str(f)}],
                         {"source": "podcast", "video_id": "1", "collection": "A", "title": "x"})
        eps = [{"video_id": "1", "title": "Ep"}, {"video_id": "2", "title": "Ep 2"}]
        self.assertEqual(m.podcast_downloaded("A", eps), {"1"})
        self.assertEqual(m.podcast_downloaded("B", eps), set())

    def test_leftover_sidecars_are_not_a_download(self):
        d = support.tmpdir()
        (d / "A [aaaaaaaaaaa].jpg").write_bytes(b"x")
        (d / "B [bbbbbbbbbbb].webm").write_bytes(b"x")
        self.assertEqual(library.scan_video_ids(d), {"bbbbbbbbbbb"})

    def test_finished_album_is_recorded_track_by_track(self):
        m = make_manager(start_dispatcher=True)
        self.addCleanup(m.shutdown)
        folder = m.download_dir / "Music" / "Band" / "Album"
        q = m.listen()
        with mock.patch.object(m, "build_command", return_value=fake_command("tracks", str(folder))):
            (it,) = m.add([{"video_id": "alb", "url": "https://y/alb", "title": "Band - Album",
                            "artist": "Band", "album": "Album", "music_mode": "album"}], None, [],
                          source="music")
            m.start()
            wait_for(lambda: status_of(m, it.id) == "completed")
        item = m.item(it.id)
        self.assertEqual(item["output_file"], str(folder))                # several tracks → their folder
        self.assertEqual(item["total_bytes"], 1000.0)
        self.assertEqual(item["quality"], "mp3")                           # music format from settings
        lib = catalog.list_library(m.download_dir, m.library)
        tracks = sorted((i["track"], i["title"], i["collection"]) for i in lib["items"] if i["source"] == "music")
        self.assertEqual(tracks, [(1, "One", "Album"), (2, "Two", "Album")])
        self.assertIn("alb", m.downloaded_ids("music"))
        self.assertNotIn("alb", m.downloaded_ids("youtube"))            # the video itself can still be saved
        types = [json.loads(q.get_nowait())["type"] for _ in range(q.qsize())]
        self.assertIn("library", types)


class LibraryApiTests(unittest.TestCase):
    def setUp(self):
        catalog.invalidate()
        self.m = make_manager()
        _populate(self.m.download_dir)
        self.client = create_app(self.m).test_client()

    def test_list_and_filters(self):
        d = self.client.get("/api/library?source=music&sort=title&limit=1").get_json()
        self.assertEqual((d["total"], len(d["items"])), (2, 1))
        d = self.client.get("/api/library?source=bogus&sort=bogus&offset=-5").get_json()
        self.assertEqual(d["total"], 6)

    def test_groups_and_positions(self):
        groups = self.client.get("/api/library/groups?source=music&sort=title").get_json()["groups"]
        self.assertEqual([g["folder"] for g in groups], ["Music/Band/Album"])
        path = "Music/Band/Album/02 - Song.mp3"
        r = self.client.post("/api/library/position", json={"path": path, "position": 60, "duration": 300})
        self.assertEqual(r.get_json()["position"], 60)
        items = lambda: self.client.get("/api/library?folder=Music/Band/Album&sort=collection").get_json()["items"]
        self.assertEqual([i["position"] for i in items()], [0, 60])
        for bad, status in (({"path": path}, 400), ({"path": "../x.mp3", "position": 5}, 400),
                            ({"path": "none.mp3", "position": 5}, 404), ({"path": path, "position": "x"}, 400)):
            self.assertEqual(self.client.post("/api/library/position", json=bad).status_code, status, bad)
        # A file that is deleted and downloaded again starts from the beginning.
        self.client.post("/api/library/delete", json={"path": path})
        self.assertEqual(self.m.playback.of(path)["position"], 0)

    def test_file_serving_supports_ranges_and_refuses_escapes(self):
        r = self.client.get("/api/library/file?path=loose.mp3", headers={"Range": "bytes=0-9"})
        try:
            self.assertEqual((r.status_code, len(r.data)), (206, 10))
        finally:
            r.close()
        self.assertEqual(self.client.get("/api/library/file?path=../../etc/passwd").status_code, 400)
        self.assertEqual(self.client.get("/api/library/file?path=missing.mp3").status_code, 404)
        self.assertEqual(self.client.get("/api/library/file?path=notes.txt").status_code, 400)

    def test_delete(self):
        r = self.client.post("/api/library/delete", json={"path": "loose.mp3"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse((self.m.download_dir / "loose.mp3").exists())
        self.assertEqual(self.client.post("/api/library/delete", json={"path": "loose.mp3"}).status_code, 404)
        self.assertEqual(self.client.post("/api/library/delete", json={"path": "../x.mp3"}).status_code, 400)
        # The page hears which item is gone, once none of its files are left.
        paths = [self.m.download_dir / "Music" / "A" / f"{n}.mp3" for n in (1, 2)]
        paths[0].parent.mkdir(parents=True)
        for p in paths:
            p.write_bytes(b"x")
        self.m.library.record(self.m.download_dir, [{"path": str(p)} for p in paths],
                              {"source": "music", "video_id": "alb", "collection": "A"})
        q = self.m.listen()
        for p in paths:
            self.client.post("/api/library/delete", json={"path": p.relative_to(self.m.download_dir).as_posix()})
        gone = [json.loads(q.get_nowait()).get("gone") for _ in range(q.qsize())]
        self.assertEqual(gone, [None, {"source": "music", "video_id": "alb", "collection": "A"}])
        # Deleting must be a same-origin JSON request like every other write.
        self.assertEqual(self.client.post("/api/library/delete", data={"path": "x"}).status_code, 415)

    def test_feeds(self):
        shows = self.client.get("/api/library/shows").get_json()["shows"]
        self.assertEqual(shows[0]["feed_url"], "http://localhost/feeds/Garden%20Talk.xml")
        r = self.client.get("/feeds/Garden%20Talk.xml")
        self.assertEqual((r.status_code, r.mimetype), (200, "application/rss+xml"))
        self.assertEqual(self.client.get("/feeds/Nope.xml").status_code, 404)
        self.assertEqual(self.client.get("/feeds/..%2Fx.xml").status_code, 404)

    def test_follow_endpoints_and_opml(self):
        r = self.client.post("/api/podcast/follow", json={"feed_url": "https://a/feed", "name": "A"})
        self.assertEqual(r.get_json()["follows"][0]["name"], "A")
        self.assertEqual(self.client.post("/api/podcast/follow", json={"feed_url": "ftp://x"}).status_code, 400)
        opml = self.client.get("/api/podcast/opml")
        self.assertIn("attachment", opml.headers["Content-Disposition"])
        self.assertIn(b"https://a/feed", opml.data)
        r = self.client.post("/api/podcast/opml", json={"opml": opml.data.decode().replace("a/feed", "b/feed")})
        self.assertEqual(r.get_json()["added"], 1)
        self.assertEqual(self.client.post("/api/podcast/opml", json={"opml": "<x"}).status_code, 400)
        self.assertEqual(self.client.post("/api/podcast/opml", json={}).status_code, 400)
        self.assertEqual(len(self.client.get("/api/podcast/follows").get_json()["follows"]), 2)
        with mock.patch.object(subscriptions, "sync", return_value={"added": 0, "shows": {}, "errors": {}}):
            self.assertEqual(self.client.post("/api/podcast/sync", json={}).get_json()["added"], 0)
        r = self.client.post("/api/podcast/unfollow", json={"feed_url": "https://a/feed"})
        self.assertEqual(len(r.get_json()["follows"]), 1)

    def test_settings_validation_for_new_fields(self):
        self.assertEqual(self.client.post("/api/settings", json={"podcast_sync_hours": 5}).status_code, 400)
        s = self.client.post("/api/settings", json={"podcast_sync_hours": 6, "music_format": "m4a",
                                                    "podcast_follows": [{"feed_url": "https://evil"}]}).get_json()
        self.assertEqual((s["podcast_sync_hours"], s["music_format"], s["podcast_follows"]), (6, "m4a", []))

    def test_resolve_endpoints(self):
        from chive import music, web
        with mock.patch.object(music, "resolve", return_value={"kind": "single", "videos": [{"video_id": "x"}]}):
            r = self.client.post("/api/music/resolve", json={"input": "https://y/x"}).get_json()
        self.assertEqual(r["videos"][0]["downloaded"], False)
        self.assertEqual(self.client.post("/api/web/resolve", json={"url": "nope"}).status_code, 400)
        with mock.patch.object(web, "resolve", side_effect=RuntimeError("unsupported site")):
            r = self.client.post("/api/web/resolve", json={"url": "https://x.com/v"})
        self.assertEqual((r.status_code, r.get_json()["error"]), (502, "unsupported site"))


if __name__ == "__main__":
    unittest.main()
