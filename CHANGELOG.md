# Changelog

All notable changes to Chive are documented here. This project adheres to
[Semantic Versioning](https://semver.org/).

## [1.6.1] — 2026-12-25

### Fixed
- The log window works with an ad blocker. Its address looked like a tracker's
  to EasyPrivacy, a list that uBlock Origin and others use.
- When Chive doesn't answer, the page says what to check, instead of the
  browser's "NetworkError when attempting to fetch resource".

## [1.6.0] — 2026-12-25

### Changed
- A new look, light and dark: one pair of typefaces, one set of shapes, and
  colours that each mean one thing. Green is go and growing, purple is saved,
  amber needs you, red failed.
- The queue bar has a chive patch: every download is a stem that grows as it
  downloads and flowers once it is saved.
- What Chive saves, its quality and *Fetch* are in one place at the top, and
  the page uses more of a wide window.

## [1.5.0] — 2026-12-25

### Added
- Follow YouTube channels and playlists: videos added from then on are queued,
  by the same check that looks for new podcast episodes.
- Quality, subtitles and SponsorBlock for one item in the queue, or for the
  ones you tick.
- Change the order of the queue: drag a row, use the arrow keys on its handle,
  or press *Download next*.
- Download hours: only start downloads between two times of day, with *Download
  now* for an exception. And a speed limit.
- A download that fails on a network error is tried again after 1, 5, 20 and 60
  minutes. The rest of the queue goes on meanwhile.
- The Library by album, show and channel. The player goes on where you stopped,
  and then to the next one.
- A Docker image and a compose file. `chive` has `--host`, `--port`, `--open`
  and `--version`.

### Fixed
- *Update yt-dlp* works when Chive is installed with pipx or uv.
- The CI badge in the README points to this repository.

## [1.4.0] — 2026-12-25

### Added
- A queue bar at the bottom of the window, in every view: what the queue is
  doing, its progress, and the button it needs (Start, Hold, Resume all or
  Retry failed).
- *Save as* beside Fetch sets the quality (or music format) of what you queue
  next, and a link shows what SponsorBlock will do.
- Queue actions on many items: Retry failed, Pause all, Resume all, and tick
  rows to remove them together.
- Undo for items removed or cleared from the queue, instead of a question
  before it. They return to their places, with their logs.
- Length filters are in minutes, with presets such as *Under 10 min*.
- Page controls below the videos as well as above.

### Changed
- Settings is split into sections with a side menu. The download folder and
  quality come first; cookies are under *Sign-in*.
- Retry and Resume say so when the queue is stopped, and offer Start.
- Messages stack instead of replacing each other, and show above an open
  window.
- The page says "queued", not "Selected", for what is in the queue.

### Fixed
- *Unqueue all* sends one request and saves once, not once for each item.
- Checkboxes and buttons show where the keyboard focus is.
- Queue rows and the download folder field fit on a phone.

## [1.3.3] — 2026-12-25

### Fixed
- ffmpeg starts when Chive is run from the terminal of a Flatpak app, such as
  a code editor. The app's own libraries used to stop it.
- YouTube's "confirm you're not a bot" points to the cookie setting.

## [1.3.2] — 2026-12-25

### Fixed
- "ffmpeg not found" although it is installed: Chive now checks that ffmpeg
  really starts. It skips a broken one that comes first on the PATH, and
  ignores library settings (such as `LD_LIBRARY_PATH`) that keep it from
  starting. If none works, the main page and the item say why.
- A download refused with HTTP 403 says what to do about it.

## [1.3.1] — 2026-12-25

### Fixed
- Videos with SponsorBlock segments no longer fail with "ffprobe not found".
  Chive measures them with ffmpeg when ffprobe is missing, so only ffmpeg is
  needed. (The standalone yt-dlp program still needs both.)
- Pressing Enter on another channel works while a lookup is still running.

## [1.3.0] — 2026-12-24

### Added
- Filters in use are shown as tags you can remove, and the Filters button
  counts them.
- **List more** in Music and Any site, for lists of more than 300 items. They
  used to stop there without saying so.
- `pip install .` works and adds a `chive` command.

### Changed
- Fetching a channel starts without the last one's sorting and filters.
- "Oldest" goes by date across a channel's videos, livestreams and Shorts.
- Albums are no longer tagged with the upload year. If the site doesn't give
  the release year, the tag is left out.
- The MP3 preset really is 192 kbps.
- An automatic podcast check no longer restarts a queue you put on hold.
- Text has enough contrast in both themes, and every field has a label.

### Fixed
- Switching mode or typing quickly no longer shows results from an earlier
  lookup, or queues them as the wrong type.
- Cards follow the queue: a finished video says "In library", and an unqueued
  one no longer says "queued". A file deleted in the Library can be queued
  again right away.
- Keyboard focus stays put when you queue, pause, remove or delete something.
- Deleting in the Library keeps your place, and the tab's count is right.
- If the next page fails to load, the page number no longer moves on.
- Pausing just as a download finishes no longer marks it paused, and removing
  an item just as it starts really removes it.
- Starting Chive when the port is in use explains what to do, and no longer
  risks overwriting the running one's queue.
- Chive checks for ffprobe as well as ffmpeg and says so on the main page when
  either is missing. Without ffprobe, videos with SponsorBlock segments
  downloaded and then failed.

## [1.2.0] — 2026-12-24

Run `pip install -r requirements.txt` again when updating: YouTube now needs
yt-dlp's optional libraries and Deno, a JavaScript runtime (about 40 MB).

### Added
- Upload dates (approximate, marked ≈) for YouTube, so the date filter works.
- *Engine & storage* shows the JavaScript runtime and says when something
  YouTube needs is missing; **Update yt-dlp** installs it.
- Cookies are also used for lookups, so private lists can be browsed.

### Changed
- Resolution decides before container: 4K no longer falls back to 1080p when
  the 4K version is WebM only.
- Items are identified by source as well as id. A video saved from YouTube can
  also be fetched as music, and shows that number their episodes 1, 2, 3 no
  longer block each other.

### Fixed
- Direct links to media files, vertical videos and videos without a small
  enough version no longer fail with "Requested format is not available".
- Long titles in Japanese, Chinese and similar scripts can be saved.
- WebM downloads are no longer marked failed because of their thumbnail.
- Non-Latin file names are read correctly on Windows.

## [1.1.1] — 2026-12-24

### Security
- Links from podcast feeds, sites and saved state are checked before they
  reach yt-dlp. Updating is recommended for everyone.

### Added
- **Download again** on anything marked "In library".

### Fixed
- Following a podcast no longer brings back episodes you deleted or removed.
- One broken feed no longer stops the other followed shows from being checked.
- "In library" only counts files that are really in the current download
  folder (or, when it is in use, listed in the download archive).
- When disk space runs out the queue goes on hold instead of failing every
  waiting item.
- A damaged `state.json` or library index is set aside and the last backup is
  restored, with a message, instead of being silently replaced.
- Closing the terminal stops running downloads (macOS, Linux).
- An unexpected error fails the item instead of leaving it "downloading" and
  blocking the queue.

## [1.1.0] — 2026-10-22

### Added
- **Library view** — browse everything archived (indexed metadata merged with
  a scan of the download folder), search, filter by source, sort, play in the
  browser with seeking, save a copy, and delete (with subtitles/thumbnails and
  the download-archive entry).
- **Music** — album/playlist URLs (YouTube Music, Bandcamp, SoundCloud…) or
  album search. Full-album uploads are split by chapter into `NN - Title`
  tracks, each tagged (title, track n/N, album, artist, album artist, year)
  with square cover art; MP3 or M4A; optional "keep the full album".
- **Any site** — generic URL mode for anything yt-dlp supports, saved under
  `Web/<site>/<uploader>/`.
- **Podcast extras** — real episode tags and artwork from the feed; follow
  shows and check for new episodes on demand or every 1–24 hours; OPML import
  and export; local RSS feeds of archived shows for podcast apps.
- **Desktop notifications** (opt-in) for finished/failed downloads, a drained
  queue and new podcast episodes; download progress in the tab title.
- Self-hosted fonts — the page makes no third-party font requests.
- `/` focuses search; Archive/Library tabs (with `#library` links); reduced
  motion respected throughout.

### Security
- **Request guard**: the API now only obeys its own page. Requests must be
  addressed to a loopback host (blocks DNS rebinding), and state-changing
  requests must be JSON without a foreign `Origin` (blocks other websites from
  queueing downloads, changing settings or running the yt-dlp updater).
  `CHIVE_ALLOWED_HOSTS` adds hostnames for LAN setups.
- Library file access and deletion are confined to the download folder
  (paths re-validated on every request, symlinks out of it refused); request
  bodies are capped at 8 MB; OPML with DOCTYPE/ENTITY declarations is refused.

### Changed
- **Whole-item progress**: a video+audio download now reports one progress
  figure instead of running the bar 0→100% once per stream.
- **Default download folder** is `~/Downloads/Chive` (or `CHIVE_DOWNLOAD_DIR`),
  outside the app folder. An existing non-empty `downloads/` keeps being used.
- Health checks no longer spawn processes every 30 s — tool versions are
  cached (and refreshed after an update).
- Podcast feeds are cached, so paging and filtering a show no longer
  re-downloads the whole feed; the scrape cache is now bounded.
- Podcast episodes no longer carry a meaningless video-quality preset.
- Failed yt-dlp updates explain common causes (e.g. a system-managed Python).
- Dialogs are accessible: focus moves in, Tab stays in, Escape closes only
  the top dialog, and focus returns to what opened it.
- Completed rows show *how* they completed ("Skipped — already in archive").

### Internal
- `server.py` (2,400 lines) split into the `chive` package: config, settings,
  models, manager, commands, progress, ytdlp, youtube, podcasts, library, api.
  Settings are one validated dataclass instead of three hand-synced copies.
- Frontend split into ES modules (`static/js/`); the quality and SponsorBlock
  lists now come from the server instead of being duplicated in JS.
- Removed dead code: unused stats/cancel-all paths, a pass-through helper,
  unused CSS rules and the retired amber colour tokens.
- Tests: Python unit, API, real-process lifecycle and offline real-download
  tests (including real ffmpeg album splitting and tagging), JS unit tests,
  and a browser end-to-end test covering download → library → play → delete;
  ruff lint. CI runs all of it on Linux and Windows.

### Fixed
- **Live updates under waitress**: the event stream sent a hop-by-hop
  `Connection` header, which waitress rejects — the stream died before it
  opened, so the queue never populated or updated.
- **Log viewer**: logs are now written to disk (`<state dir>/item-logs`) and
  survive restarts; the viewer follows a running download live; progress is
  summarised every 10% instead of flooding the log; retries and resumes append
  below a separator so the earlier failure stays visible.
- **Archive skips reported as "Saved"**: `--print` silently implied `--quiet`,
  hiding yt-dlp's status lines. Skips now show "Skipped — already in archive"
  (or "Already on disk").
- **Same-titled podcast episodes** ("Trailer", "Bonus") overwrote/skipped each
  other. Files are now `<title> [<tag>].<ext>`, with the tag from the episode
  guid; older files still count as downloaded.
- **Downloads outliving the server**: quitting now stops running downloads;
  they resume from their `.part` file on the next launch.
- Queueing a whole feed sends one event instead of one per episode (the UI
  froze and long batches could drop items); unqueueing no longer rebuilds the
  whole queue per item.
- Malformed `page` values returned an HTML 500; API errors are now always
  JSON. Podcast feed URLs must be `http(s)` (no `file://`).
- Each download leaked its stdout pipe; concurrent state writes could land out
  of order; podcast guids with quotes broke card selection; "Download .log"
  after a yt-dlp update saved the wrong log; subtitle settings didn't sync
  across tabs.
- Docs/UI text: accurate privacy note, `CHIVE_DEBUG` description, and the
  cookies hint now points at Settings → Access & throughput.

## [1.0.0] — 2026-06-22

First public release. Chive (ar·chive) is a local web app for archiving
YouTube channels and podcasts — snip the fluff, keep the good stuff.

### YouTube
- Scrape a channel or playlist, or **search by name / `@handle`**, and browse
  it in pages of 50.
- **Click a thumbnail to queue it instantly**; queue or unqueue a whole page.
- **Filter and sort across the entire channel** — title search, duration,
  views, upload date, and six sort orders.
- **SponsorBlock**: remove segments (default) or mark them as chapters.
- **Subtitles**: download and embed captions, kept in sync across cuts.
- Quality presets (4K/1080p/720p, M4A/MP3), library embedding (metadata,
  thumbnail, chapters), cookies for age-restricted videos, and a download
  archive.
- Already-downloaded videos are detected and grayed out.

### Podcasts
- **Search podcasts** (Apple/iTunes directory) and browse a show's episodes.
- **Queue single episodes or the whole feed**; episodes download as-is into
  `<Podcast>/<Episode>`.
- Already-downloaded episodes are grayed out.

### Queue & engine
- Parallel downloads with live per-item progress (percent, speed, ETA) over
  Server-Sent Events, plus aggregate stats (remaining, speed, archived size).
- Pause / resume / cancel / retry, per-item log viewer, reveal-in-folder.
- Progress is driven through yt-dlp's Python API with a flushing hook, so the
  bar streams reliably — including on Windows, where the standalone binary
  buffers its output.
- Served by waitress for robust concurrent requests alongside the live stream.
- Disk-space guard, SSE reconnection indicator, persistent queue and settings.

### Design
- Editorial "Dusk / Dawn" theme with a chive-green + lavender palette, a sprig
  motif, and a few small easter eggs. Fully keyboard-accessible.

### Under the hood
- Three tiers: a Flask/waitress bridge (`server.py`), a no-build SPA
  (`static/`), and local `yt-dlp` + `ffmpeg`.
- Everything runs locally and binds to `127.0.0.1`; no telemetry.
- Offline unit-test suite (`tests/`).
