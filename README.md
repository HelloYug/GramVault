# GramVault

> **Local-first Instagram Media Archiver, TUI & Offline Creator Data Kit**

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Terminal UI](https://img.shields.io/badge/TUI-Textual%20%2B%20Rich-5C2D91)
![Storage](https://img.shields.io/badge/Resume-SQLite%20WAL-003B57?logo=sqlite&logoColor=white)
![Offline Exports](https://img.shields.io/badge/AI%20APIs-Zero%20(100%25%20Local)-2EA043)

A local-only, personal and freelance Python **Terminal UI (TUI)** and **CLI** tool for archiving public Instagram profiles, Reels, videos, carousels, static posts, Highlights, Stories, audio tracks, and high-resolution profile pictures (DPs) — engineered with **anti-ban human-like pacing**, **two-phase Top-X engagement ranking**, **3-tier anonymous fallback (`instaloader` → `/embed/` → `yt-dlp`)**, **SQLite resume**, **mid-process failure protections**, and **100% offline creator data exports** (`creator_brief.md`, `metadata.csv`, `brand_palette.css`, `web_assets/*.webp`, and optional local Whisper transcripts).

---

## Table of Contents

- [Why This Exists & Use Cases](#why-this-exists--use-cases)
- [Key Features](#key-features)
- [System Architecture](#system-architecture)
- [Project Structure](#project-structure)
- [Setup & Installation](#setup--installation)
- [Using the Terminal UI (TUI)](#using-the-terminal-ui-tui)
- [CLI Usage & Examples](#cli-usage--examples)
- [Safe Burner Session Setup (Optional)](#safe-burner-session-setup-optional)
- [Output Layout & `metadata.json`](#output-layout--metadatajson)
- [Mid-Process Failure Protections](#mid-process-failure-protections)
- [Configuration Reference (`config.py`)](#configuration-reference-configpy)
- [Troubleshooting](#troubleshooting)
- [Related Project](#related-project)
- [Disclaimer & License](#disclaimer--license)

---

## Why This Exists & Use Cases

`instadown` was built out of a real freelance workflow: when building a portfolio or brand website for a content creator, you often need their actual visual assets, captions, tone, and top-performing content locally—both as design reference and to give an AI coding/copywriting agent accurate context about the creator's style.

### Common Personal & Freelance Use Cases
- **Client Website & Portfolio Building:** Pull a creator's top-performing Reels, posts, bio, and high-res DP locally so you can design around their real brand aesthetic instead of placeholder stock media.
- **AI Agent Context & Brand Voice Grounding:** Feed `metadata.json` (captions, engagement stats, posting cadence) and top media samples into a local AI agent so it learns a creator's tone, themes, and storytelling style before generating website copy or layouts.
- **Content & Engagement Research (Top-X Mode):** Use two-phase Top-X ranking to quickly isolate which Reels or posts actually drove the most views/likes on a public account without downloading hundreds of low-signal posts.
- **Personal / Client Media Backups:** Maintain an organized, resumable local archive of your own (or a consenting client's) public Instagram content with structured dates, engagement stats, and metadata.
- **Moodboards & Visual Reference:** Collect specific photos, carousels, or video styles cleanly sorted by account and content type for offline design reference.

---

## Key Features

- **Full-Screen Scrollable Terminal UI (Textual):** Mouse and keyboard navigation with **Download**, **Archive & Stats**, and **Settings** tabs, live URL auto-detection, live progress bar (`current/total`), item counters (`Saved / Skipped / Failed`), live sleep/cooldown countdown (`44s / 110s (40% done, 66s left)`), and a **Stop** button.
- **Auto-Detect URL & Username Parsing:** Accepts profile URLs (`instagram.com/username/?igsh=...`), raw usernames (`@username`), or direct Post / Reel / TV URLs. Automatically strips tracking query parameters (`?igsh=...`, `?utm_source=...`).
- **Content Type Filters:** `all`, `reels`, `videos`, `posts` (static photos & carousels), `dp` (highest-resolution profile picture), `audio` (MP3/M4A extraction), plus `highlights` and `stories` (with burner session).
- **Date-Range Filtering & Multi-Target Queue:** Filter profiles by `--since YYYY-MM-DD` / `--until YYYY-MM-DD` (with automatic early stop) and queue multiple comma-separated targets or a `--urls-file` batch list.
- **3-Tier Anonymous Fallback:** Direct links try `instaloader` → public `/p/<shortcode>/embed/captioned/` parser (rescues photos, carousels & Reels) → `yt-dlp`.
- **100% Offline Local Data Kit Exports (Zero AI APIs):** Automatically generates `creator_brief.md` (bio, hashtags, cadence, top captions, file map), `metadata.csv`, optional `brand_palette.json` + `brand_palette.css` (Pillow), `web_assets/*.webp` (originals preserved), and optional local offline Reel transcripts via `faster-whisper` — ready to feed into any downstream AI agent or web project.
- **Three Profile Selection Modes:**
  - `latest`: Stops immediately once the latest `X` matching items are processed.
  - `top` *(Two-Phase)*: **Phase 1** scans metadata only (capped by `MAX_SCAN_LIMIT`, default `150`) without downloading media; **Phase 2** ranks by `likes` or `views` and downloads *only* the top `X`.
  - `full`: Archives every matching item on the profile.
- **Anti-Ban Pacing & Session Safety:**
  - **Anonymous-first** by default so no personal account is risked.
  - Randomized human-like jitter (`4–8s` anonymous, `15–30s` authenticated).
  - Automatic **batch cooldown** (`60–120s` after every `20` downloaded items).
  - Configurable HTTP 429 handling: **Save & Exit Cleanly** with a suggested resume timestamp, or **Exponential Backoff** (`5m → 15m → 30m`).
  - Automatic **`yt-dlp` fallback** for single Reel/video URLs if `instaloader` hits a snag.
- **SQLite Resume & Disk Integrity:** Tracks downloaded shortcodes, failures, and run audits in `archive_state.db` (WAL mode). Re-runs skip already-archived items automatically—and re-download if a local file was deleted or corrupted.

---

## System Architecture

```mermaid
flowchart TD
    A["User Input (TUI / CLI)"] --> B["parse_input() — Strip ?igsh & Auto-Detect"]
    B -->|Profile URL / @user| C["InstaArchiver._run_profile()"]
    B -->|Direct Post / Reel / TV| D["InstaArchiver._run_direct_media()"]

    C --> E{"Selection Mode"}
    E -->|dp| F["Download Highest-Res DP"]
    E -->|latest / full| G["Stream Posts with Live Heartbeats"]
    E -->|top| H["Phase 1: Metadata Scan (<= MAX_SCAN_LIMIT)"]
    H --> I["Phase 2: Rank by Likes/Views & Download Top X"]

    G --> J["Download Pipeline"]
    I --> J
    D --> J

    J --> K{"SQLite + Disk Integrity Check"}
    K -->|Valid File on Disk| L["Skip (Already Archived)"]
    K -->|New or Missing| M["Primary: instaloader (.part + Content-Length check)"]
    M -->|Transient Net Error| N["Auto-Retry (3s -> 6s -> 12s)"]
    M -->|HTTP 429 / Login Wall| O["RateLimiter (Exit & Resume OR Backoff 5m->15m->30m)"]
    M -->|Video Snag| P["Fallback: yt-dlp"]
    M -->|Success| Q["Atomic Rename + SQLite + metadata.json Checkpoint + Batch Cooldown"]
    P -->|Success| Q
```

---

## Project Structure

```text
gramvault/
├── .github/                 # GitHub Actions CI, Issue & PR templates
├── main.py                  # Root entry point (launches TUI by default, or executes CLI flags)
├── start.bat                # Space-safe Windows one-click launcher (auto-provisions .venv)
├── requirements.txt         # Python dependencies
├── .env.example             # Sanitized optional env template (zero secrets)
├── README.md                # Documentation
├── LICENSE                  # Project license
├── .gitignore               # Git exclusions
├── src/                     # Core Python package
│   ├── __init__.py
│   ├── config.py            # Centralized tunable configuration (anchored to project root)
│   ├── db.py                # SQLite WAL state manager (downloads, failed_downloads, profile_runs)
│   ├── rate_limiter.py      # Randomized jitter, batch cooldowns, 429 backoff/exit, live countdowns
│   ├── downloader.py        # URL parser, 3-tier fallback, Highlights/Stories, date filters, private checks
│   ├── exporter.py          # 100% offline local data kit: creator_brief.md, CSV, palette, WebP, Whisper
│   └── tui.py               # Full-screen Textual TUI (Download, Archive & Stats, Settings)
├── database/
│   ├── schema.sql           # Idempotent SQLite DDL baseline
│   ├── seed.sql             # Idempotent local test seed fixtures
│   └── archive_state.db     # Local SQLite state database (gitignored)
├── downloads/               # Archived media & local data kits (gitignored)
└── sessions/                # Optional burner account session files (gitignored)
```

---

## Setup & Installation

**Requirements:** Python **3.10+** (tested on Python 3.10.11).

### Option 1: One-Click Windows Launcher (Recommended)
Double-click **`start.bat`** or run it from PowerShell/CMD:
```powershell
.\start.bat
```
`start.bat` checks for Python, automatically creates `.venv` if missing, installs `requirements.txt`, and launches the Terminal UI. You can also pass CLI flags directly to it (e.g., `.\start.bat --stats`).

### Option 2: Manual Setup (Windows / macOS / Linux)
```bash
# 1. Create and activate a virtual environment
python -m venv .venv

# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1

# macOS / Linux
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Launch the Terminal UI
python main.py
```

> **Optional (`yt-dlp` fallback merging):** Install [FFmpeg](https://ffmpeg.org/) and add it to your `PATH` so `yt-dlp` can merge separate video and audio streams into `.mp4` whenever the fallback engine is triggered.

---

## Using the Terminal UI (TUI)

Run `python main.py` (or `python tui.py`) with no arguments to open the full-screen TUI:

- **Download Tab:**
  1. Paste any Profile URL, `@username`, or direct Post/Reel/TV URL — the live badge immediately confirms what was detected and strips tracking parameters.
  2. Choose **Content Type**, **Selection Mode** (`Latest X`, `Top X`, `Full Profile`), **Count**, **Sort Metric** (`Likes` / `Views`), **Max Scan Limit**, **Session Mode**, and **On HTTP 429** behavior.
  3. Click **Start Download**. Track real-time progress with the **Progress Bar**, **`Saved / Skipped / Failed` counters**, live **cooldown countdown timer** (`⏳ Batch cooldown (110s) — 44s / 110s (40% done, 66s left)`), and scrollable **Activity Log**.
  4. Click **Stop** at any time to interrupt cleanly and save all progress to SQLite and `metadata.json`.
- **Archive & Stats Tab:** Browse archived profiles and recent failures directly from SQLite, refresh stats, or open your `downloads/` folder in Explorer/Finder.
- **Settings Tab:** Override output directory, anonymous/auth jitter ranges, batch size, and batch cooldown durations at runtime.

**Keyboard Shortcuts:** `Tab` / `Shift+Tab` to move between controls • `Ctrl+R` Refresh Stats • `Ctrl+L` Clear Log • `q` Quit.

*(Prefer simple linear text prompts instead of the TUI? Run `python main.py --classic`.)*

---

## CLI Usage & Examples

For scripting or quick one-off runs, pass `--url` and flags directly to `main.py`:

```bash
# Top 10 Reels by views (Two-Phase Metadata Scan -> Rank -> Download)
python main.py --url "https://www.instagram.com/natgeo/?igsh=abc123" --type reels --mode top --count 10 --sort views

# Latest 15 static posts & carousels
python main.py --url @natgeo --type posts --mode latest --count 15

# Highest-resolution profile picture (DP)
python main.py --url natgeo --type dp

# Direct Reel or Post URL (instaloader primary + automatic yt-dlp fallback)
python main.py --url "https://www.instagram.com/reel/C8xYz123/?igsh=xyz"

# Full profile archive with exponential backoff on HTTP 429
python main.py --url @natgeo --type all --mode full --on-rate-limit backoff

# Dry-run preview (scans and prints plan without writing media files)
python main.py --url @natgeo --type reels --mode top --count 5 --sort likes --dry-run

# Date-filtered Top 10 Reels + Brand Palette + WebP Assets (100% offline exports)
python main.py --url @natgeo --type reels --mode top --count 10 --sort views --since 2026-01-01 --palette --web-assets

# Extract standalone MP3/M4A audio from a Reel
python main.py --url "https://www.instagram.com/reel/C8xYz123/" --audio-only

# Batch queue multiple accounts sequentially
python main.py --url "@natgeo, @nasa" --type reels --mode latest --count 5

# Run local offline exports (brief, CSV, palette, WebP, transcripts) on an existing archive without touching Instagram
python main.py --post-process @natgeo --palette --web-assets --transcribe

# Show local SQLite archive summary & recent failures
python main.py --stats
```

### CLI Flags Reference

| Flag | Short | Default | Description |
| :--- | :--- | :--- | :--- |
| `--url` | `-u` | *(opens TUI)* | Profile URL, `@username`, or direct Post/Reel/TV URL |
| `--type` | `-t` | `all` | Content filter: `dp`, `reels`, `videos`, `posts`, `all` |
| `--mode` | `-m` | `latest` | Selection mode: `full`, `latest`, `top` |
| `--count` | `-c` | `10` | Item limit for `latest` or `top` mode |
| `--sort` | `-s` | `likes` | Ranking metric for `top` mode: `likes`, `views` |
| `--scan-limit` | — | `150` | Max posts scanned in Phase 1 of `top` mode |
| `--on-rate-limit` | — | `exit` | HTTP 429 strategy: `exit` (save & exit) or `backoff` (`5m→15m→30m`) |
| `--session-user` | — | `None` | Burner username matching `sessions/<user>.session` |
| `--session-file` | — | `None` | Explicit path to a saved `instaloader` session file |
| `--cookies-from-browser` | — | `None` | Import burner cookies from `firefox`, `chrome`, `edge`, `brave`, `chromium` |
| `--output-dir` | — | `./downloads` | Custom root download directory |
| `--dry-run` | — | `False` | Preview matching items without downloading media |
| `--stats` | — | `False` | Print SQLite archive summary and recent failures |
| `--classic` | — | `False` | Use linear Rich text prompts instead of the TUI |

---

## Safe Burner Session Setup (Optional)

`instadown` defaults to **Anonymous (logged-out)** mode. Only authenticate if Instagram enforces a login wall on deeper profile pagination. **Never use your personal Instagram account**—always use a dedicated burner account. Passwords are never hardcoded or stored, and `sessions/` + `*.session` are excluded in `.gitignore`.

### Option A: Paste `sessionid` Cookie (Best for Chrome/Edge on Windows — No Admin Needed)
1. Log into your **burner** account in Chrome/Edge.
2. Open DevTools (`F12`) → **Application** → **Cookies** → `https://www.instagram.com`.
3. Copy the **Value** of the `sessionid` cookie.
4. In the TUI, set **Session Mode** to **`Paste sessionid Cookie (Chrome/Edge Easy)`**, paste it into the masked field, and click **Start Download**.
5. Once validated, `instadown` automatically caches `sessions/<burner_username>.session` so future runs can simply select **Saved Session File**.

### Option B: Browser Cookie Auto-Import (Works Out of the Box on Firefox)
```bash
python main.py --url @natgeo --type reels --mode latest --count 10 --cookies-from-browser firefox
```

### Option C: Create a Session File via `instaloader` CLI
```bash
instaloader --login <burner_username> --sessionfile sessions/<burner_username>.session
python main.py --url @natgeo --type reels --mode top --count 10 --sort views --session-user <burner_username>
```

---

## Output Layout & `metadata.json`

Downloads are organized cleanly by username and content type with filenames formatted as `YYYY-MM-DD_<shortcode>_<likes>likes.<ext>` (carousel slides append `_01`, `_02`, etc.):

```text
downloads/
└── natgeo/
    ├── metadata.json
    ├── dp/
    │   └── 2026-12-16_natgeo_dp.jpg
    ├── reels/
    │   └── 2026-12-10_C8xYz123_45210likes.mp4
    ├── videos/
    │   └── 2026-12-08_C8aBc456_18900likes.mp4
    └── posts/
        ├── 2026-12-05_C8dEf789_31200likes_01.jpg
        └── 2026-12-05_C8dEf789_31200likes_02.jpg
```

Each profile folder contains a merged `metadata.json` checkpointed after every downloaded item:

```json
{
  "username": "natgeo",
  "updated_at": "2026-12-16T17:30:00+00:00",
  "total_archived_items": 1,
  "profile": {
    "username": "natgeo",
    "full_name": "National Geographic",
    "followers": 280000000,
    "mediacount": 30000
  },
  "items": [
    {
      "shortcode": "C8xYz123",
      "content_type": "reels",
      "posted_at": "2026-12-10T14:22:11+00:00",
      "likes": 45210,
      "views": 812400,
      "comments": 640,
      "caption": "...",
      "url": "https://www.instagram.com/reel/C8xYz123/",
      "files": ["natgeo/reels/2026-12-10_C8xYz123_45210likes.mp4"],
      "engine": "instaloader"
    }
  ]
}
```

---

## Mid-Process Failure Protections

- **Atomic `.part` + `Content-Length` Integrity:** Media streams write to `.part`, verify `bytes_written > 0` and `Content-Length` before renaming, and delete `.part` immediately if truncated or cancelled.
- **Login-Page HTML Guard:** Rejects HTTP 200 HTML redirects to `/accounts/login/` so HTML login pages are never saved as corrupt `.mp4`/`.jpg` files.
- **Transient Network Auto-Retry:** Automatically retries timeouts, Wi-Fi drops, connection resets, and HTTP 502/503/504 errors up to 3 times (`3s → 6s → 12s`) before failing or falling back to `yt-dlp`.
- **Partial Carousel Resume:** If a multi-slide carousel fails partway through, retrying skips already-saved non-empty slides.
- **SQLite + Disk Verification:** Before skipping an archived shortcode, confirms the recorded file still exists on disk and is non-empty; missing/deleted files are re-downloaded automatically.
- **Per-Item `metadata.json` Checkpointing & Crash Cleanup:** Atomically updates `metadata.json` after every saved item, cleans up orphaned `.part`/`.json.tmp` files on startup, recovers leftover `running` DB audit rows, and handles `Ctrl+C` / `SIGTERM` gracefully.

---

## Configuration Reference (`config.py`)

All tunable defaults live in [src/config.py](src/config.py):

| Setting | Default | Purpose |
| :--- | :--- | :--- |
| `ANON_DELAY_RANGE` | `(4.0, 8.0)` s | Randomized jitter between anonymous downloads |
| `AUTH_DELAY_RANGE` | `(15.0, 30.0)` s | Randomized jitter between authenticated downloads |
| `BATCH_SIZE` | `20` items | Trigger a batch cooldown after every N downloads |
| `BATCH_COOLDOWN_RANGE` | `(60.0, 120.0)` s | Randomized batch cooldown duration |
| `MAX_SCAN_LIMIT` | `150` posts | Phase 1 metadata scan cap for Top-X mode |
| `BACKOFF_SCHEDULE_SECONDS` | `(300, 900, 1800)` s | Exponential backoff (`5m → 15m → 30m`) on HTTP 429 |
| `REQUEST_TIMEOUT_SECONDS` | `30` s | HTTP request socket timeout |

---

## Troubleshooting

- **`RequiresAdminError` when using Chrome Browser Cookies on Windows:** Chrome/Edge lock their cookie DB while open and use App-Bound Encryption. Use **`Paste sessionid Cookie`** in the TUI (no Admin required) or use **Firefox**.
- **Instagram redirects to login page during deep anonymous profile scans:** Instagram caps anonymous scrolling after a few pages. Progress is saved in SQLite—re-run later or resume with a dedicated burner session.
- **Audio missing or unmerged on `yt-dlp` fallback:** Install FFmpeg and ensure `ffmpeg` is available on your system `PATH`.
- **UI updates not visible after editing code:** Press `q` to exit the running TUI and restart `python main.py` (all already-downloaded items are skipped automatically via SQLite).

---

## Related Project

Need **scheduled, metadata-only Instagram profile views tracking** (running automatically every few days in GitHub Actions without downloading media files)?

Check out the standalone **`instagram-views-updater`** module in [**GitHub-Actions-Updators**](https://github.com/HelloYug/GitHub-Actions-Updators) — it uses a 3-tier SQLite caching architecture (cold baseline seed, 30-day smart delta refreshes, and periodic top-viral updates) to track total views and growth over time with minimal requests.

---

## Disclaimer & License

This tool is built strictly for **local, personal archiving of publicly accessible content**. Respect creators' copyrights and Instagram's Terms of Service.

See [LICENSE](LICENSE) for full licensing terms.
