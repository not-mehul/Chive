"""The download queue: mutations, persistence, events, logs and the real
download lifecycle (driven by tests/fake_ytdlp.py instead of yt-dlp)."""

import json
import subprocess
import sys
import time
import unittest
from unittest import mock

import support
from support import fake_command, make_manager, status_of, wait_for

from chive import config, schedule
from chive import manager as manager_mod
from chive.manager import QueueManager
from chive.models import QueueItem
from chive.util import detached_popen_kwargs


def _videos(*ids):
    return [{"video_id": i, "title": f"Title {i}"} for i in ids]


def _drain(q):
    out = []
    while not q.empty():
        out.append(json.loads(q.get_nowait()))
    return out


class QueueMutationTests(unittest.TestCase):
    def setUp(self):
        self.m = make_manager()

    def test_add_dedupes_and_validates(self):
        added = self.m.add(_videos("a", "b", "a"), "1080p", ["sponsor", "bogus"])
        self.assertEqual([i.video_id for i in added], ["a", "b"])
        self.assertEqual(added[0].sponsorblock, ["sponsor"])
        self.assertEqual(self.m.add(_videos("a"), "1080p", []), [])       # still queued
        with self.assertRaises(ValueError):
            self.m.add(_videos("c"), "8k", [])
        self.assertEqual(self.m.add([{"title": "no id"}, "junk"], "1080p", []), [])

    def test_completed_items_may_be_queued_again(self):
        (it,) = self.m.add(_videos("a"), "1080p", [])
        self.m._items[it.id].status = "completed"
        self.assertEqual(len(self.m.add(_videos("a"), "1080p", [])), 1)

    def test_podcast_items_ignore_quality_and_sponsorblock(self):
        (it,) = self.m.add([{"video_id": "g", "url": "http://x/e.mp3", "collection": "Show"}],
                           None, ["sponsor"], source="podcast")
        self.assertEqual(it.quality, config.PODCAST_QUALITY)
        self.assertEqual(it.sponsorblock, [])
        self.assertEqual(it.collection, "Show")
        # A podcast episode without a URL can't be downloaded.
        self.assertEqual(self.m.add([{"video_id": "h"}], None, [], source="podcast"), [])

    def test_same_id_in_another_source_or_show_is_not_a_duplicate(self):
        ep = {"video_id": "1", "url": "https://x/1.mp3", "title": "One"}
        for show in ("A", "B"):
            self.assertEqual(len(self.m.add([{**ep, "collection": show}], None, [], source="podcast")), 1)
            self.assertEqual(self.m.add([{**ep, "collection": show}], None, [], source="podcast"), [])
        video = {"video_id": "v", "url": "https://x/v", "title": "V"}
        for source in ("youtube", "music", "web"):
            self.assertEqual(len(self.m.add([video], "1080p", [], source=source)), 1, source)
        self.assertEqual(self.m.add([video], "1080p", [], source="music"), [])

    def test_only_links_are_queued(self):
        bad = ["--config-locations=x", "-v", "file:///etc/passwd", "FILE:/etc/passwd", "/etc/passwd", "C:\\x",
               "ytdl", "", 5, "https://x/\x00"]
        for source in ("podcast", "web", "music", "youtube"):
            added = self.m.add([{"video_id": f"b{n}", "url": u, "title": "t"} for n, u in enumerate(bad) if u],
                               "1080p", [], source=source)
            self.assertEqual(added, [], source)
        self.assertEqual(len(self.m.add([{"video_id": "w", "url": "kaltura:1:2"}], "1080p", [], source="web")), 1)
        self.assertEqual(self.m.add([{"video_id": "p", "url": "kaltura:1:2"}], None, [], source="podcast"), [])

    def test_add_remembers_choices(self):
        self.m.add(_videos("a"), "720p", ["intro"], sb_mode="mark")
        s = self.m.settings()
        self.assertEqual((s["last_quality"], s["last_sponsorblock"], s["last_sb_mode"]),
                         ("720p", ["intro"], "mark"))

    def test_one_event_per_batch(self):
        q = self.m.listen()
        self.m.add(_videos(*[f"v{i}" for i in range(5)]), "1080p", [])
        queued = [e for e in _drain(q) if e["type"] == "queued"]
        self.assertEqual(len(queued), 1)
        self.assertEqual(len(queued[0]["items"]), 5)

    def test_remove_retry_clear(self):
        a, b, c = self.m.add(_videos("a", "b", "c"), "1080p", [])
        self.m._items[a.id].status = "downloading"
        self.assertFalse(self.m.remove(a.id))            # can't remove mid-download
        self.assertTrue(self.m.remove(b.id))
        self.assertFalse(self.m.remove("nope"))
        self.assertFalse(self.m.retry(c.id))              # only failed/cancelled
        self.m._items[c.id].status = "failed"
        self.assertTrue(self.m.retry(c.id))
        self.assertEqual(status_of(self.m, c.id), "pending")
        self.m._items[a.id].status = "completed"
        q = self.m.listen()
        self.assertEqual(self.m.clear_finished()[0], 1)
        cleared = [e for e in _drain(q) if e["type"] == "cleared"]
        self.assertEqual(cleared[0]["ids"], [a.id])
        self.assertEqual([i["id"] for i in self.m.snapshot()], [c.id])

    def test_pause_and_resume_pending(self):
        (a,) = self.m.add(_videos("a"), "1080p", [])
        self.assertTrue(self.m.pause_item(a.id))
        self.assertEqual(status_of(self.m, a.id), "paused")
        self.assertFalse(self.m.pause_item(a.id))
        self.assertTrue(self.m.resume_item(a.id))
        self.assertEqual(status_of(self.m, a.id), "pending")
        self.assertFalse(self.m.resume_item(a.id))

    def test_settings_update_validates_and_broadcasts(self):
        q = self.m.listen()
        changed = self.m.update_settings({"concurrency": 3, "embed_thumbnail": False})
        self.assertEqual(changed, {"concurrency": 3, "embed_thumbnail": False})
        events = [e for e in _drain(q) if e["type"] == "settings"]
        self.assertEqual(events[0]["concurrency"], 3)
        with self.assertRaises(ValueError):
            self.m.update_settings({"concurrency": "many"})
        self.assertEqual(self.m.settings()["concurrency"], 3)

    def test_bad_download_dir_is_rejected(self):
        blocker = support.tmpdir() / "file"
        blocker.write_text("x")
        with self.assertRaises(ValueError):
            self.m.update_settings({"download_dir": str(blocker / "sub")})

    def test_full_listener_keeps_newest_event(self):
        q = self.m.listen()
        for i in range(q.maxsize):
            q.put_nowait(f"old{i}")
        self.m._broadcast({"type": "update", "marker": "terminal"})
        drained = [q.get_nowait() for _ in range(q.qsize())]
        self.assertTrue(any("terminal" in x for x in drained))
        self.assertLessEqual(len(drained), q.maxsize)

    def test_downloaded_ids_cache_refreshes_after_completion(self):
        dl = self.m.download_dir
        (dl / "A [aaaaaaaaaaa].mp4").write_text("x")
        self.assertIn("aaaaaaaaaaa", self.m.downloaded_ids())
        (dl / "B [bbbbbbbbbbb].mp4").write_text("x")
        self.assertNotIn("bbbbbbbbbbb", self.m.downloaded_ids())   # cached scan
        it = support.make_item(id="z")
        self.m._end_item(it, "completed", "Saved")                  # library changed
        self.assertIn("bbbbbbbbbbb", self.m.downloaded_ids())


class PersistenceTests(unittest.TestCase):
    def test_state_roundtrip_and_restore(self):
        m = make_manager(concurrency=2, subtitles=True)
        a, b = m.add(_videos("a", "b"), "720p", ["sponsor"])
        m._items[a.id].status = "downloading"        # as if interrupted
        m._items[a.id].speed = "1 MiB/s"
        m._persist()
        m2 = QueueManager(state_file=m.state_file, item_log_dir=m.item_log_dir,
                          start_dispatcher=False)
        self.assertEqual(m2.settings()["concurrency"], 2)
        self.assertTrue(m2.settings()["subtitles"])
        restored = {i["video_id"]: i for i in m2.snapshot()}
        self.assertEqual(restored["a"]["status"], "pending")
        self.assertEqual(restored["a"]["message"], "Restored — will resume")
        self.assertIsNone(restored["a"]["speed"])
        self.assertEqual(restored["b"]["quality"], "720p")

    def test_corrupt_records_are_skipped(self):
        d = support.tmpdir()
        (d / "state.json").write_text(json.dumps({
            "concurrency": "x",
            "queue": [{"video_id": "ok", "url": "https://u/1", "status": "weird"},
                      {"title": "missing id"}, "junk",
                      {"video_id": "opt", "url": "--version"},
                      {"video_id": "ok2", "url": "https://u/1", "progress": "NaNx"}],
        }))
        m = QueueManager(state_file=d / "state.json", item_log_dir=d / "logs",
                         start_dispatcher=False)
        self.assertEqual([i["video_id"] for i in m.snapshot()], ["ok"])
        self.assertEqual(m.snapshot()[0]["status"], "pending")
        self.assertEqual(m.settings()["concurrency"], 1)

    def _restart(self, d):
        return QueueManager(state_file=d / "state.json", item_log_dir=d / "logs", start_dispatcher=False)

    def test_damaged_state_is_set_aside_and_restored_from_backup(self):
        d = support.tmpdir()
        m = self._restart(d)
        m.update_settings({"concurrency": 3})
        m.add(_videos("a"), "1080p", [])
        self.assertIsNone(self._restart(d).state_warning)          # a good start keeps a backup
        (d / "state.json").write_text('{"queue": [')
        with mock.patch("sys.stderr"):
            again = self._restart(d)
        self.assertEqual([i["video_id"] for i in again.snapshot()], ["a"])
        self.assertEqual(again.settings()["concurrency"], 3)
        self.assertIn("restored its last backup", again.state_warning)
        (kept,) = d.glob("state.json.damaged-*")
        self.assertEqual(kept.read_text(), '{"queue": [')

    def test_damaged_state_without_a_backup_is_kept(self):
        d = support.tmpdir()
        (d / "state.json").write_bytes(b"\xff\xfe garbage")
        with mock.patch("sys.stderr"):
            m = self._restart(d)
        m.update_settings({"concurrency": 2})
        self.assertIn("started fresh", m.state_warning)
        (kept,) = d.glob("state.json.damaged-*")
        self.assertEqual(kept.read_bytes(), b"\xff\xfe garbage")

    def test_item_from_dict_sanitises(self):
        it = QueueItem.from_dict({"video_id": "v", "url": "https://u/1", "sponsorblock": ["x", "intro"],
                                  "sponsorblock_mode": "?", "source": "??"}, "1080p")
        self.assertEqual((it.sponsorblock, it.sponsorblock_mode, it.source),
                         (["intro"], "remove", "youtube"))


class BulkActionTests(unittest.TestCase):
    """Many items at once: one change, one event and one save, not one each."""

    def setUp(self):
        self.m = make_manager()
        self.items = self.m.add(_videos("a", "b", "c", "d", "e"), "1080p", [])
        self.events = self.m.listen()
        self.saves = 0
        persist = self.m._persist

        def counted():
            self.saves += 1
            persist()
        self.m._persist = counted

    def order(self):
        return "".join(i["video_id"] for i in self.m.snapshot())

    def set(self, **statuses):
        for it in self.items:
            it.status = statuses.get(it.video_id, it.status)

    def assert_one_event(self, kind):
        self.assertEqual([e["type"] for e in _drain(self.events)], [kind])
        self.assertEqual(self.saves, 1)

    def test_remove_many_leaves_what_is_downloading(self):
        self.set(b="downloading")
        removed, _ = self.m.remove_many([i.id for i in self.items[:3]] + ["nope"])
        self.assertEqual(removed, 2)
        self.assertEqual(self.order(), "bde")
        self.assert_one_event("cleared")

    def test_undo_puts_items_back_in_their_places(self):
        a, b, c, d, _ = self.items
        self.set(d="failed")
        self.m._open_item_log(d.id)
        self.m._log_line(d.id, "why it failed")
        _, first = self.m.remove_many([a.id, c.id])
        _, second = self.m.remove_many([b.id, d.id])
        self.assertEqual(self.order(), "e")
        self.assertEqual(self.m.undo(first), 2)
        self.assertEqual(self.order(), "ace")
        self.assertEqual(self.m.undo(second), 2)
        self.assertEqual(self.order(), "abcde")
        self.assertEqual(status_of(self.m, d.id), "failed")
        self.assertEqual(self.m.get_log(d.id), ["why it failed"])
        self.assertIsNone(self.m.undo(second))          # only once
        fresh = QueueManager(state_file=self.m.state_file, item_log_dir=self.m.item_log_dir,
                             start_dispatcher=False)
        self.assertEqual(len(fresh.snapshot()), 5)

    def test_undo_does_not_queue_something_twice(self):
        _, token = self.m.remove_many([self.items[0].id, self.items[1].id])
        self.m.add(_videos("a"), "720p", [])
        self.assertEqual(self.m.undo(token), 1)
        self.assertEqual(self.order(), "bcdea")

    def test_undo_brings_back_cleared_items(self):
        self.set(a="completed", c="failed", e="cancelled")
        removed, token = self.m.clear_finished()
        self.assertEqual((removed, self.order()), (3, "bd"))
        self.m.undo(token)
        self.assertEqual(self.order(), "abcde")

    def test_only_the_last_removals_can_be_undone(self):
        with mock.patch.object(manager_mod, "_UNDO_STEPS", 2):
            self.m._open_item_log(self.items[0].id)
            tokens = [self.m.remove_many([it.id])[1] for it in self.items[:3]]
        self.assertIsNone(self.m.undo(tokens[0]))
        self.assertIsNone(self.m.get_log(self.items[0].id))
        self.assertEqual(self.m.undo(tokens[1]), 1)

    def test_retry_failed_leaves_cancelled_ones(self):
        self.set(a="failed", b="cancelled", c="failed", d="completed")
        self.assertEqual(self.m.retry_failed(), 2)
        self.assertEqual([i["status"] for i in self.m.snapshot()],
                         ["pending", "cancelled", "pending", "completed", "pending"])
        self.assert_one_event("updated")

    def test_pause_all_and_resume_all(self):
        self.set(a="completed", b="failed")
        self.assertEqual(self.m.pause_all(), 3)
        self.assertEqual([i["status"] for i in self.m.snapshot()],
                         ["completed", "failed", "paused", "paused", "paused"])
        self.assert_one_event("updated")
        self.assertEqual(self.m.resume_all(), 3)
        self.assertEqual(status_of(self.m, self.items[2].id), "pending")
        self.assertEqual(self.m.resume_all(), 0)

    def test_pause_all_stops_running_downloads(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], **detached_popen_kwargs())
        self.addCleanup(proc.wait)
        self.items[0].status = "downloading"
        self.m._active_procs[self.items[0].id] = proc
        self.assertEqual(self.m.pause_all(), 5)
        self.assertIn(self.items[0].id, self.m._pausing)
        self.assertNotEqual(proc.wait(timeout=10), 0)


class ItemOptionsTests(unittest.TestCase):
    def setUp(self):
        self.m = make_manager()

    def test_options_are_for_the_chosen_items_only(self):
        a, b = self.m.add(_videos("a", "b"), "1080p", ["sponsor"])
        self.m._items[a.id].progress = 40.0
        q = self.m.listen()
        self.assertEqual(self.m.set_options([a.id], {"quality": "720p", "sponsorblock": ["intro"],
                                                     "sponsorblock_mode": "mark", "subtitles": True}), 1)
        cmd, other = (" ".join(self.m.build_command(self.m._items[i.id])) for i in (a, b))
        self.assertIn("--sponsorblock-mark intro", cmd)
        self.assertIn("--write-subs", cmd)
        self.assertIn("--sponsorblock-remove sponsor", other)
        self.assertNotIn("--write-subs", other)
        self.assertEqual((a.quality, a.progress, b.quality), ("720p", 0.0, "1080p"))
        self.assertEqual([e["type"] for e in _drain(q)], ["update"])
        self.assertEqual(self.m.settings()["last_quality"], "1080p")
        # Only what is given changes; None goes back to what Settings say.
        self.m.update_settings({"subtitles": True})
        self.m.set_options([a.id, b.id], {"subtitles": False})
        self.assertNotIn("--write-subs", self.m.build_command(a))
        self.m.set_options([a.id], {"subtitles": None})
        self.assertIn("--write-subs", self.m.build_command(a))
        self.assertEqual((a.quality, a.sponsorblock), ("720p", ["intro"]))

    def test_options_apply_where_they_fit(self):
        (video, busy) = self.m.add(_videos("a", "busy"), "1080p", [])
        (album,) = self.m.add([{"video_id": "m", "url": "https://x/m"}], None, [], source="music")
        (ep,) = self.m.add([{"video_id": "e", "url": "https://x/e.mp3", "collection": "S"}], None, [], source="podcast")
        busy.status = "downloading"
        ids = [video.id, album.id, ep.id, busy.id]
        self.assertEqual(self.m.set_options(ids, {"quality": "4k", "sponsorblock": ["intro"]}), 1)
        self.assertEqual(self.m.set_options(ids, {"quality": "m4a"}), 2)
        self.assertEqual([i.quality for i in (video, album, ep, busy)], ["m4a", "m4a", config.PODCAST_QUALITY, "1080p"])
        self.assertEqual((album.sponsorblock, ep.sponsorblock), ([], []))
        for bad in ({"quality": "8k"}, {"sponsorblock": ["x"]}, {"sponsorblock": "intro"},
                    {"sponsorblock_mode": "x"}, {"subtitles": "yes"}):
            with self.assertRaises(ValueError):
                self.m.set_options(ids, bad)

    def _ids(self):
        return "".join(i["video_id"] for i in self.m.snapshot())

    def test_moving(self):
        items = {i.video_id: i for i in self.m.add(_videos(*"abcde"), "1080p", [])}
        items["a"].status = "completed"
        ids = lambda s: [items[c].id for c in s]
        q = self.m.listen()
        for moving, where, want in (("d", {"up_next": True}, "adbce"), ("e", {"before": items["b"].id}, "adebc"),
                                    ("d", {}, "aebcd"), ("bd", {"before": items["b"].id}, "aebdc"),
                                    ("e", {"before": items["a"].id}, "eabdc")):
            self.assertEqual(self.m.move(ids(moving), **where), len(moving))
            self.assertEqual(self._ids(), want, moving)
        self.assertEqual([e["type"] for e in _drain(q)], ["order"] * 5)
        self.assertEqual(self.m.move(ids("a")), 0)                      # done: nowhere to go
        self.assertEqual(self.m.move(ids("b"), before="gone"), 0)
        fresh = QueueManager(state_file=self.m.state_file, item_log_dir=self.m.item_log_dir, start_dispatcher=False)
        self.assertEqual([i["video_id"] for i in fresh.snapshot()], list("eabdc"))


class ScheduleTests(unittest.TestCase):
    @staticmethod
    def _at(clock):
        return time.mktime(time.strptime(f"2025-06-10 {clock}", "%Y-%m-%d %H:%M"))

    def test_hours(self):
        for start, end, now, opens in (("23:00", "07:00", "23:00", None), ("23:00", "07:00", "06:59", None),
                                       ("23:00", "07:00", "07:00", "23:00"), ("09:00", "17:00", "12:00", None),
                                       ("09:00", "17:00", "08:59", "09:00"), ("08:00", "08:00", "12:00", None)):
            got = schedule.opens_at(start, end, self._at(now))
            self.assertEqual(got, opens and self._at(opens), (start, end, now))
        self.assertEqual(schedule.opens_at("09:00", "17:00", self._at("17:00")), self._at("09:00") + 86400)

    def test_nothing_starts_outside_the_hours_unless_asked(self):
        m = make_manager()
        m.add(_videos("a"), "1080p", [])
        with mock.patch.object(schedule, "opens_at", return_value=time.time() + 3600) as opens:
            m.update_settings({"hours_limited": True})
            q = m.listen()
            m.start()
            (told,) = _drain(q)
            self.assertEqual((told["running"], told["opens_at"]), (True, opens.return_value))
            self.assertIsNone(m._next_item())
            m.start(now=True)
            self.assertIsNone(m.state()["opens_at"])
            self.assertIsNotNone(m._next_item())
            m._dispatched.clear()
            m.pause()                                                   # and Hold ends the exception
            m.start()
            self.assertIsNone(m._next_item())
            opens.return_value = None                                   # the hours begin
            _drain(q)
            m._announce_hours()
            self.assertEqual([e["opens_at"] for e in _drain(q)], [None])
            self.assertIsNotNone(m._next_item())

    def test_the_dispatcher_wakes_up_by_itself(self):
        m = make_manager(start_dispatcher=True, hours_limited=True)
        self.addCleanup(m.shutdown)
        out = m.download_dir / "a.mp4"
        m.build_command = lambda it: fake_command("ok", str(out))
        begins = time.time() + 0.3
        with mock.patch.object(schedule, "opens_at", side_effect=lambda *_: begins if time.time() < begins else None):
            m.start()
            (it,) = m.add(_videos("a"), "1080p", [])
            wait_for(lambda: status_of(m, it.id) == "completed")
        self.assertGreaterEqual(m.item(it.id)["started_at"], begins)


class AutoRetryTests(unittest.TestCase):
    NETWORK = "[youtube] v: Unable to download API page: <urlopen error [Errno -3] Temporary failure in name resolution>"

    def _run(self, *errors, **settings):
        """A manager whose downloads fail with each of `errors`, then work."""
        m = make_manager(start_dispatcher=True, **settings)
        self.addCleanup(m.shutdown)
        left = list(errors)
        m.build_command = lambda it: (fake_command("fail", left.pop(0)) if left
                                      else fake_command("ok", str(m.download_dir / "a.mp4")))
        (it,) = m.add(_videos("a"), "1080p", [])
        return m, it.id

    def test_network_errors_are_tried_again_with_longer_waits(self):
        with mock.patch.object(schedule, "RETRY_DELAYS", (0.2, 0.4)):
            m, iid = self._run(self.NETWORK, self.NETWORK)
            q = m.listen()
            m.start()
            wait_for(lambda: status_of(m, iid) == "completed")
        waits = [e["item"]["extra"]["retry"] for e in _drain(q) if e["type"] == "update" and e["item"]["status"] == "pending"]
        self.assertEqual([w["count"] for w in waits], [1, 2])
        self.assertNotIn("retry", m.item(iid)["extra"])
        self.assertIn("trying again at", "\n".join(m.get_log(iid)))

    def test_it_gives_up_in_the_end(self):
        with mock.patch.object(schedule, "RETRY_DELAYS", (0.05,)):
            m, iid = self._run(self.NETWORK, self.NETWORK)
            m.start()
            wait_for(lambda: status_of(m, iid) == "failed")
        self.assertIn("name resolution", m.item(iid)["message"])

    def test_other_errors_and_the_setting(self):
        for error, on in (("[youtube] v: Private video", True), (self.NETWORK, False),
                          ("unable to download video data: HTTP Error 403: Forbidden", True)):
            m, iid = self._run(error, auto_retry=on)
            m.start()
            wait_for(lambda: status_of(m, iid) == "failed")             # noqa: B023

    def test_waiting_items_let_others_pass_and_can_be_tried_at_once(self):
        m = make_manager()
        first, second = m.add(_videos("a", "b"), "1080p", [])
        first.extra["retry"] = {"count": 3, "at": time.time() + 500}
        m._running = True
        self.assertIs(m._next_item(), second)
        m._dispatched.clear()
        self.assertGreater(m._nap(), 0)
        self.assertTrue(m.retry(first.id))
        self.assertNotIn("retry", first.extra)                          # …and it gets all its tries again
        self.assertIs(m._next_item(), first)
        self.assertFalse(m.retry(second.id))

    def test_a_damaged_retry_time_is_ignored(self):
        for bad in ("soon", {"at": "soon"}, {"at": None}, {}):
            it = QueueItem.from_dict({"video_id": "a", "url": "https://x/a", "extra": {"retry": bad}}, "1080p")
            self.assertEqual(it.retry_at(), 0)


class ItemLogTests(unittest.TestCase):
    def setUp(self):
        self.m = make_manager()

    def test_log_survives_a_restart(self):
        self.m._open_item_log("abc")
        self.m._log_line("abc", "hello")
        self.m._log_line("abc", "world")
        self.m._close_item_log("abc")
        fresh = QueueManager(state_file=self.m.state_file, item_log_dir=self.m.item_log_dir,
                             start_dispatcher=False)
        self.assertEqual(fresh.get_log("abc"), ["hello", "world"])
        fresh._delete_log_file("abc")
        self.assertIsNone(fresh.get_log("abc"))

    def test_unsafe_ids_never_become_paths(self):
        for bad in ("../../etc/passwd", "", "a/b", "x" * 200):
            self.assertIsNone(self.m._log_path(bad))
            self.assertIsNone(self.m.get_log(bad))

    def test_removing_an_item_deletes_its_log_once_undo_is_past(self):
        (a,) = self.m.add(_videos("a"), "1080p", [])
        self.m._open_item_log(a.id)
        self.m._log_line(a.id, "x")
        path = self.m._log_path(a.id)
        self.assertTrue(path.exists())
        self.m.remove(a.id)
        self.assertTrue(path.exists())          # "Undo" may still want it
        self.m.shutdown()
        self.assertFalse(path.exists())


class LifecycleTests(unittest.TestCase):
    """Real child processes through the real dispatcher/worker threads."""

    def setUp(self):
        self.m = make_manager(start_dispatcher=True)
        self.addCleanup(self.m.shutdown)
        self.modes = {}
        out_dir = self.m.download_dir

        def build(item):
            mode = self.modes.get(item.video_id, "ok")
            return fake_command(mode, str(out_dir / f"{item.video_id}.mp4")) if mode == "ok" \
                else fake_command(mode)
        patcher = mock.patch.object(self.m, "build_command", side_effect=build)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, vid, mode="ok", until=("completed", "failed", "cancelled", "paused")):
        self.modes[vid] = mode
        (it,) = self.m.add(_videos(vid), "1080p", [])
        self.m.start()
        wait_for(lambda: status_of(self.m, it.id) in until)
        return self.m.item(it.id)

    def test_completed_download(self):
        q = self.m.listen()
        it = self._run("ok1")
        self.assertEqual((it["status"], it["message"], it["progress"]), ("completed", "Saved", 100.0))
        self.assertTrue(it["output_file"].endswith("ok1.mp4"))
        self.assertEqual(it["total_bytes"], 10000.0)
        types = [e["type"] for e in _drain(q)]
        self.assertIn("progress", types)
        log = self.m.get_log(it["id"])
        self.assertTrue(log[0].startswith("=== ") and "starting" in log[0])
        self.assertTrue(any(ln.startswith("[progress]") for ln in log))
        self.assertIn("[postprocess] Merger", log)
        self.assertFalse(any("[YTPROG]" in ln for ln in log))
        self.assertEqual(log[-1], "=== completed: Saved")

    def test_failed_download_keeps_the_error(self):
        it = self._run("bad1", "fail")
        self.assertEqual(it["status"], "failed")
        self.assertEqual(it["message"], "[youtube] v: Video unavailable")

    def test_archive_skip_is_reported(self):
        it = self._run("arc1", "archived")
        self.assertEqual((it["status"], it["message"]), ("completed", "Skipped — already in archive"))

    def test_cancel(self):
        self.modes["hang1"] = "hang"
        (it,) = self.m.add(_videos("hang1"), "1080p", [])
        self.m.start()
        wait_for(lambda: it.id in self.m._active_procs)
        self.assertTrue(self.m.cancel_item(it.id))
        wait_for(lambda: status_of(self.m, it.id) == "cancelled")
        self.assertFalse(self.m.cancel_item(it.id))

    def test_pause_running_then_resume_appends_to_log(self):
        self.modes["p1"] = "hang"
        (it,) = self.m.add(_videos("p1"), "1080p", [])
        self.m.start()
        wait_for(lambda: it.id in self.m._active_procs)
        self.assertTrue(self.m.pause_item(it.id))
        wait_for(lambda: status_of(self.m, it.id) == "paused")
        self.modes["p1"] = "ok"
        self.m.resume_item(it.id)
        wait_for(lambda: status_of(self.m, it.id) == "completed")
        log = self.m.get_log(it.id)
        self.assertEqual(sum("starting" in ln for ln in log if ln.startswith("===")), 1)
        self.assertEqual(sum("resuming" in ln for ln in log if ln.startswith("===")), 1)

    def test_concurrency_limit(self):
        self.modes.update({"c1": "hang", "c2": "hang"})
        a, b = self.m.add(_videos("c1", "c2"), "1080p", [])
        self.m.start()
        wait_for(lambda: a.id in self.m._active_procs)
        self.assertEqual(status_of(self.m, b.id), "pending")        # one slot
        self.m.update_settings({"concurrency": 2})
        wait_for(lambda: b.id in self.m._active_procs)

    def test_hold_stops_dispatching(self):
        self.m.pause()
        (it,) = self.m.add(_videos("held"), "1080p", [])
        self.m._wake.set()
        self.assertEqual(status_of(self.m, it.id), "pending")
        self.assertFalse(self.m.is_running())

    def test_low_disk_holds_the_queue(self):
        self.m.update_settings({"concurrency": 3})
        q = self.m.listen()
        self.m.start()
        with mock.patch.object(manager_mod, "disk_free", return_value=10):
            items = self.m.add(_videos(*"abcdef"), "1080p", [])
            wait_for(lambda: not self.m.is_running() and not self.m._dispatched)
        self.assertEqual({status_of(self.m, i.id) for i in items}, {"pending"})
        held = [e for e in _drain(q) if e["type"] == "disk"]
        self.assertEqual([(e["low"], e["held"]) for e in held], [(True, True)])     # said once
        self.m.start()                                       # space was freed
        wait_for(lambda: {status_of(self.m, i.id) for i in items} == {"completed"})

    def test_unexpected_error_fails_the_item_and_frees_its_slot(self):
        with mock.patch.object(self.m, "_consume_output", side_effect=RuntimeError("boom")), \
                mock.patch("traceback.print_exc"):
            it = self._run("crash", mode="hang")
        self.assertEqual((it["status"], it["message"]), ("failed", "Unexpected error: boom"))
        self.assertEqual(self.m._active_procs, {})
        self.assertEqual(self._run("next")["status"], "completed")

    def test_missing_binary(self):
        with mock.patch.object(self.m, "build_command", return_value=["/no/such/yt-dlp"]):
            it = self._run("nobin")
        self.assertEqual((it["status"], it["message"]), ("failed", "yt-dlp not found on PATH"))


class RaceTests(unittest.TestCase):
    """Clicks that land in the moment an item starts or finishes."""

    def setUp(self):
        self.m = make_manager()
        (self.it,) = self.m.add(_videos("a"), "1080p", [])
        self.out = support.tmpdir() / "v.mp4"
        self.ran = []

        def build(item):
            self.ran.append(item.id)
            return fake_command("ok", str(self.out))
        self.m.build_command = build
        self.m._running = True
        with self.m._lock:
            self.claimed = self.m._next_item()          # picked, but not started yet

    def test_removed_just_before_it_starts(self):
        self.assertTrue(self.m.remove(self.it.id))
        self.m._process(self.claimed)
        self.assertEqual((self.ran, self.m.snapshot(), self.m._dispatched), ([], [], set()))

    def test_paused_just_before_it_starts(self):
        self.assertTrue(self.m.pause_item(self.it.id))
        self.m._process(self.claimed)
        self.assertEqual((self.ran, status_of(self.m, self.it.id)), ([], "paused"))
        self.m.resume_item(self.it.id)
        with self.m._lock:
            self.assertIs(self.m._next_item(), self.it)           # its slot was given back

    def test_paused_while_launching(self):
        def build(item):
            self.assertTrue(self.m.pause_item(item.id))
            return fake_command("hang")
        self.m.build_command = build
        self.m._process(self.claimed)
        self.assertEqual(status_of(self.m, self.it.id), "paused")

    def test_paused_just_as_it_finishes(self):
        consume = self.m._consume_output

        def finish_then_pause(item, proc, cmd):
            outcome = consume(item, proc, cmd)
            proc.wait()
            self.m.pause_item(item.id)
            return outcome
        with mock.patch.object(self.m, "_consume_output", side_effect=finish_then_pause):
            self.m._process(self.claimed)
        self.assertEqual(status_of(self.m, self.it.id), "completed")
        self.assertEqual(self.m._pausing, set())


class ShutdownTests(unittest.TestCase):
    def test_shutdown_stops_downloads_and_leaves_them_resumable(self):
        m = make_manager(start_dispatcher=True)
        with mock.patch.object(m, "build_command", return_value=fake_command("hang")):
            (it,) = m.add(_videos("s1"), "1080p", [])
            m.start()
            wait_for(lambda: it.id in m._active_procs)
            proc = m._active_procs[it.id]
            m.shutdown(timeout=5)
        self.assertIsNotNone(proc.poll())
        self.assertFalse(m.is_running())
        wait_for(lambda: "shutting down" in (m.get_log(it.id) or [""])[-1])
        restored = QueueManager(state_file=m.state_file, item_log_dir=m.item_log_dir,
                                start_dispatcher=False)
        self.assertEqual(restored.snapshot()[0]["status"], "pending")
        m.shutdown()                                   # idempotent

    def test_shutdown_kills_a_process_that_ignores_sigterm(self):
        m = make_manager()
        stubborn = subprocess.Popen(
            [sys.executable, "-c",
             "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"],
            **support_kwargs())
        m._active_procs["x"] = stubborn
        m.shutdown(timeout=0.5)
        stubborn.wait(timeout=5)
        self.assertIsNotNone(stubborn.poll())


def support_kwargs():
    from chive.util import detached_popen_kwargs
    return detached_popen_kwargs()


if __name__ == "__main__":
    unittest.main()
