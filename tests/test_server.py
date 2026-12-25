"""The real server process: stopping it must stop its downloads."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import unittest
import urllib.request
from pathlib import Path

import support

from chive import __version__, ytdlp

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipIf(os.name == "nt", "POSIX signals")
class SignalTests(unittest.TestCase):
    def setUp(self):
        self.media = support.MediaServer()
        self.addCleanup(self.media.close)
        self.media.delay = 0.2
        self.url = self.media.add("slow.mp3", 8 * 1024 * 1024)

    def _post(self, path, body):
        req = urllib.request.Request(self.base + path, json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp)

    def _up(self):
        try:
            with urllib.request.urlopen(self.base + "/api/queue", timeout=2):
                return True
        except OSError:
            return False

    def _downloads(self, group_of):
        """Pids of runner processes started by the server."""
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True).stdout
        return [int(pid) for pid, ppid in (ln.split() for ln in out.splitlines()) if int(ppid) == group_of]

    def _stop_with(self, *signals):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        d = support.tmpdir()
        server = subprocess.Popen(
            [sys.executable, "server.py"], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "CHIVE_PORT": str(port), "CHIVE_STATE_DIR": str(d / "state"),
                 "CHIVE_DOWNLOAD_DIR": str(d / "dl")})
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        support.wait_for(self._up, timeout=30)
        self._post("/api/queue/add", {"source": "podcast", "videos": [
            {"video_id": "s", "url": self.url, "title": "Slow", "collection": "Show"}]})
        self._post("/api/queue/start", {})
        (child,) = support.wait_for(lambda: self._downloads(server.pid), timeout=30)
        support.wait_for(lambda: list((d / "dl").rglob("*.part")), timeout=30)
        for sig in signals:
            server.send_signal(sig)
            time.sleep(0.05)
        server.wait(timeout=20)
        with self.assertRaises(ProcessLookupError):       # no orphan left behind
            os.kill(child, 0)

    def test_closing_the_terminal_stops_downloads(self):
        self._stop_with(signal.SIGHUP, signal.SIGHUP)     # a terminal may send it twice

    def test_sigterm_stops_downloads(self):
        self._stop_with(signal.SIGTERM)


class StartTests(unittest.TestCase):
    def test_a_port_in_use_is_explained_and_nothing_is_touched(self):
        d = support.tmpdir()
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = busy.getsockname()[1]
            r = subprocess.run([sys.executable, "server.py"], cwd=ROOT, capture_output=True, text=True, timeout=60,
                               env={**os.environ, "CHIVE_PORT": str(port), "CHIVE_STATE_DIR": str(d / "state"),
                                    "CHIVE_DOWNLOAD_DIR": str(d / "dl")})
        self.assertEqual(r.returncode, 1)
        self.assertIn("CHIVE_PORT", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertFalse((d / "state").exists())      # it could belong to the Chive that is running

    def test_options(self):
        run = lambda *args, **env: subprocess.run(
            [sys.executable, "server.py", *args], cwd=ROOT, capture_output=True, text=True, timeout=60,
            env={**os.environ, "CHIVE_STATE_DIR": str(support.tmpdir()), **env})
        self.assertIn(__version__, run("--version").stdout)
        self.assertIn("must be a number", run("--port", "x").stderr)
        self.assertIn("--port", run("--help").stdout)
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            port = str(busy.getsockname()[1])
            self.assertIn(port, run("--port", port, CHIVE_PORT="1").stderr)       # it wins over the variable

    def test_an_installed_copy_can_update_yt_dlp(self):
        """pipx and uv make environments without pip."""
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('\n    "pip",\n', text.split("dependencies = [")[1].split("\n]")[0] + "\n")
        self.assertIn("pipx reinstall", ytdlp.explain_update_failure("/x/python: No module named pip"))

    def test_every_static_folder_is_packaged(self):
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        for path in (ROOT / "static").rglob("*"):
            if path.is_dir():
                self.assertIn('"chive.' + ".".join(path.relative_to(ROOT).parts) + '"', text)
            else:
                self.assertIn(f'"*{path.suffix}"', text)


if __name__ == "__main__":
    unittest.main()
