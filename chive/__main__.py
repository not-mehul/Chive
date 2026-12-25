"""Start the local bridge server.

    python server.py            → http://127.0.0.1:8765
    chive                       the same, once installed with pip or pipx
    chive --port 9000 --open    on another port, and open it in the browser

Configuration is via environment variables (CHIVE_HOST, CHIVE_PORT,
CHIVE_STATE_DIR, CHIVE_DOWNLOAD_DIR, CHIVE_ALLOWED_HOSTS, CHIVE_DEBUG); see
the README.
"""

from __future__ import annotations

import argparse
import atexit
import signal
import socket
import sys
import threading
import webbrowser

from . import __version__, config, ytdlp
from .api import allowed_hosts_for, create_app
from .manager import QueueManager
from .subscriptions import AutoSync


def _options(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="chive", description="Archive YouTube, podcasts and music on this computer.")
    parser.add_argument("--host", default=config.env("HOST") or "127.0.0.1",
                        help="address to listen on (default: %(default)s, this computer only)")
    parser.add_argument("--port", default=config.env("PORT") or "8765",
                        help="port to listen on (default: %(default)s)")
    parser.add_argument("--open", action="store_true", help="open Chive in the browser")
    parser.add_argument("--version", action="version", version=f"Chive {__version__}")
    return parser.parse_args(argv)


def _address(host: str, port: int) -> str:
    """Where a browser on this computer finds it."""
    return f"http://{'localhost' if host in ('0.0.0.0', '::') else host}:{port}"


def _banner(host: str, port: int) -> None:
    print(f"\nChive {__version__} 🌱  →  {_address(host, port)}")
    print(f"State file:       {config.STATE_FILE}")
    if ytdlp.runner_cmd() is not None:
        print(f"yt-dlp:           API runner ({ytdlp.version() or '?'}) — progress streams")
    elif ytdlp.available():
        print(f"yt-dlp:           standalone binary ({ytdlp.version() or '?'}) — progress may "
              "buffer on Windows. `pip install yt-dlp` for live progress.")
    else:
        print("yt-dlp:           NOT FOUND — install it (pip install yt-dlp)")
    if config.DEBUG:
        print(f"Debug logs:       {config.DEBUG_LOG_DIR}  (raw yt-dlp output, timestamped)")
    print()


def _exit_on_signals() -> None:
    """Shut down cleanly when asked to stop or when the terminal closes. Closing
    one can send SIGHUP twice, so later signals must not interrupt the first."""
    if config.IS_WINDOWS:
        return
    signals = [signal.SIGTERM]
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:     # respect nohup
        signals.append(signal.SIGHUP)

    def stop(*_):
        for sig in signals:
            signal.signal(sig, signal.SIG_IGN)
        sys.exit(0)

    for sig in signals:
        signal.signal(sig, stop)


def _require_free_port(host: str, port: int) -> None:
    """Exit with a plain explanation if we can't listen there. Checked before
    anything else: a second Chive that got further would, on exiting, write its
    own copy of the queue over the running one's."""
    try:
        for family, kind, proto, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            with socket.socket(family, kind, proto) as s:
                if config.IS_WINDOWS:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                else:       # a port that was closed a moment ago is fine
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(address)
    except (OSError, OverflowError) as exc:
        reason = getattr(exc, "strerror", None) or exc
        sys.exit(f"Chive can't listen on {host}:{port} ({reason}).\n"
                 f"Is it already running? Try http://{host}:{port} — or choose another port "
                 f"by setting CHIVE_PORT, for example CHIVE_PORT={8766 if port == 8765 else 8765}.")


def main(argv: list[str] | None = None) -> None:
    options = _options(argv)
    host = options.host
    try:
        port = int(options.port)
    except ValueError:
        sys.exit("The port (CHIVE_PORT or --port) must be a number")
    _require_free_port(host, port)

    manager = QueueManager()
    app = create_app(manager, allowed_hosts_for(host, config.env("ALLOWED_HOSTS")))
    _banner(host, port)
    AutoSync(manager).start()     # checks followed podcasts when enabled in Settings

    # Stop running downloads on every exit path. They run in their own process
    # group, so they don't receive the console's Ctrl+C and would otherwise
    # outlive the server.
    atexit.register(manager.shutdown)
    _exit_on_signals()
    if options.open:        # once it answers
        opener = threading.Timer(1.0, webbrowser.open, [_address(host, port)])
        opener.daemon = True
        opener.start()

    try:
        try:
            from waitress import serve
        except ImportError:
            print("(waitress not installed — using the Flask dev server; "
                  "`pip install -r requirements.txt` for more robust serving)\n")
            app.run(host=host, port=port, threaded=True, debug=False)
            return
        # Prefer waitress: it serves concurrent requests reliably while the
        # long-lived SSE stream is open. Each open stream holds a thread for
        # its lifetime, so allow headroom for several tabs plus requests.
        serve(app, host=host, port=port, threads=16, channel_timeout=300, ident="Chive")
    except KeyboardInterrupt:
        print("\nStopping downloads…")
    finally:
        manager.shutdown()


if __name__ == "__main__":
    main()
