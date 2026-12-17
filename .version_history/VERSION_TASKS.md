# Task Version History

---

## 2026-12-16 22:25 (+05:30) — Initial Build of Instagram Media Archiver CLI
- **Summary:** Built the local-only Instagram Media Archiver & Downloader CLI with `instaloader` primary engine, `yt-dlp` fallback, SQLite resume, human-like pacing, batch cooldowns, and two-phase Top-X ranking.
- **Files Created:** `config.py`, `db.py`, `rate_limiter.py`, `downloader.py`, `main.py`, `requirements.txt`, `.gitignore`, `README.md`.
- **Key Decisions:** Anonymous-first default; centralized `AppConfig`; atomic `.part` stream downloads; merged per-profile `metadata.json`.

---

## 2026-12-16 22:27 (+05:30) — Bug Fixes & Login-Wall Hardening
- **Summary:** Fixed hostname validation (`removeprefix`), HTTP stream context-manager closure, DP dedupe/retry, `--dry-run` guard on `yt-dlp` fallback, nested Rich `LiveError` on 429 backoff, and login-wall HTML redirect detection (`Content-Type: text/html` / `/accounts/login/`).
- **Files Modified:** `downloader.py`.

---

## 2026-12-16 22:29 (+05:30) — Full-Screen Textual TUI
- **Summary:** Built interactive mouse+keyboard Terminal UI (`tui.py`) with Download, Archive & Stats, and Settings tabs; wired default launch in `main.py` with `--classic` fallback; added `headless_progress` and `cancel_event` hooks.
- **Files Created:** `tui.py`.
- **Files Modified:** `config.py`, `rate_limiter.py`, `downloader.py`, `main.py`, `requirements.txt`, `README.md`.

---

## 2026-12-16 22:45 (+05:30) — Runtime Fixes, Windows Chrome Auth & Scrollable TUI
- **Summary:**
  - Configured `.vscode/settings.json` for local Python interpreter resolution.
  - Fixed `NoneType.__format__` when Instagram omits anonymous `mediacount`/`followers`.
  - Added `Paste sessionid Cookie` mode for Chrome/Edge on Windows without Admin privileges.
  - Switched TUI tabs to `VerticalScroll` for usability in standard-height terminals.
  - Fixed `instaloader 4.16+` Reel classification (`post._node.get("product_type")`) and passed `sleep=False` so `RateLimiter` controls delays visibly.
- **Files Created:** `.vscode/settings.json`.
- **Files Modified:** `config.py`, `downloader.py`, `tui.py`.

---

## 2026-12-16 22:53 (+05:30) — Mid-Process Failure Protections
- **Summary:** Added `Content-Length`/non-empty download verification, orphaned `.part`/`.json.tmp` cleanup, SQLite + disk integrity checks, partial carousel slide resume, transient network retries (`3s -> 6s -> 12s`), per-item atomic `metadata.json` checkpointing, crashed-run DB recovery, and `SIGTERM` handling.
- **Files Modified:** `db.py`, `downloader.py`, `main.py`.

---

## 2026-12-16 22:56 (+05:30) — `.agents` Repository Standards & Path Hardening
- **Summary:** Aligned project with applicable `.agents/AGENTS.md` standards without disturbing the local Python environment: updated `.gitignore` (ignoring `.agents/` and `docs/HANDOVER.md`), added `LICENSE`, added space-safe `start.bat`, added Mermaid architecture diagram to `README.md`, hardened path resolution (`expanduser().resolve()`, POSIX relative DB paths, filename/folder sanitization), and created `docs/HANDOVER.md` + `.version_history/VERSION_TASKS.md`.
- **Files Created:** `LICENSE`, `start.bat`, `docs/HANDOVER.md`, `.version_history/VERSION_TASKS.md`.
- **Files Modified:** `.gitignore`, `config.py`, `downloader.py`, `README.md`.

---

## 2026-12-16 23:01 (+05:30) — Live Progress Bar, Sleep Timers & Complete README
- **Summary:** Added live progress bar, item counters (`Saved / Skipped / Failed`), numbered stream log entries, 1-second live countdown timers (`elapsed / total (% done, remaining)`) for pacing/batch cooldowns/backoffs, and rewrote `README.md` into a complete, production-quality project guide.
- **Files Modified:** `config.py`, `rate_limiter.py`, `downloader.py`, `tui.py`, `README.md`, `.version_history/VERSION_TASKS.md`.

---

## 2026-12-16 23:12 (+05:30) — Full Offline Data Kit, 3-Tier Fallback, Highlights/Stories, Audio, Date Filters & Batch Queue
- **Summary:** Implemented all requested upgrades while keeping the entire system 100% independent of any external AI API:
  - Created `exporter.py` for local deterministic `creator_brief.md`, Excel-friendly `metadata.csv`, Pillow `brand_palette.json`/`brand_palette.css`, `web_assets/*.webp` (originals preserved + FFmpeg Reel posters), and optional offline `faster-whisper` transcripts.
  - Added 3-tier anonymous fallback (`instaloader` → `/p/<shortcode>/embed/captioned/` → `yt-dlp`), Highlights & Stories archiving, Audio-Only MP3/M4A extraction, `--since`/`--until` date-range filtering with pinned-post early-stop safety, `--urls-file` & comma-separated batch queue, and `--post-process` offline re-export.
  - Wired all features into both `main.py` and `tui.py` (including 1-click local exports on archived profiles in the Stats tab).
- **Files Created:** `exporter.py`.
- **Files Modified:** `config.py`, `downloader.py`, `main.py`, `tui.py`, `requirements.txt`, `README.md`, `.version_history/VERSION_TASKS.md`.

---

## 2026-12-17 00:52 (+05:30) — Private Account Gate, SQLite Reconciliation, Instance Registration & `.agents` Compliance Audit
- **Summary:**
  - Added upfront Public/Private account visibility checks (`PrivateAccountError`, TUI `PrivateAccountModal`, CLI interactive prompt) to either deny service or accept a burner `sessionid` cookie.
  - Fixed SQLite deleted-file skipping by verifying all recorded files on disk, purging stale DB rows (`remove_downloaded()`), and adding `prune_missing_files()` reconciliation in TUI Stats and CLI `--stats`.
  - Registered `instadown` (#17) in `MASTER_AGENTS_USAGE_REGISTRY.md` and locked `.agents/.instance_registered.json`.
  - Completed full `.agents` compliance audit: added `database/schema.sql` & `database/seed.sql` (per `rules/database-lifecycle-standards.md`), synced `docs/HANDOVER.md`, and verified zero trailing whitespace, zero empty comments, and clean `py_compile`.
- **Files Created:** `database/schema.sql`, `database/seed.sql`.
- **Files Modified:** `db.py`, `downloader.py`, `tui.py`, `main.py`, `docs/HANDOVER.md`, `.agents/.instance_registered.json`, `.version_history/VERSION_TASKS.md`.

---

## 2026-12-17 00:57 (+05:30) — Pristine Root Directory Restructuring (`src/` + `database/`)
- **Summary:** Reorganized project to comply with `.agents/rules/file-structure.md` (Pristine Project Root Standard): moved all internal modules (`config.py`, `db.py`, `rate_limiter.py`, `downloader.py`, `exporter.py`, `tui.py`) into `src/`, anchored `BASE_DIR = Path(__file__).resolve().parent.parent`, relocated SQLite state to `database/archive_state.db`, updated all imports project-wide, and updated `README.md` and `docs/HANDOVER.md`.
- **Files Moved:** `config.py`, `db.py`, `rate_limiter.py`, `downloader.py`, `exporter.py`, `tui.py` → `src/`; `archive_state.db` → `database/archive_state.db`.
- **Files Created:** `src/__init__.py`.
- **Files Modified:** `main.py`, `src/config.py`, `src/rate_limiter.py`, `src/exporter.py`, `src/downloader.py`, `src/tui.py`, `README.md`, `docs/HANDOVER.md`, `.version_history/VERSION_TASKS.md`.

---

## 2026-12-18 01:17 (+05:30) — Rebrand to GramVault & GitHub-Ready Polish
- **Summary:** Branded the project as **GramVault**, removed stale root `archive_state.db*` files, ignored `.vscode/` in `.gitignore` to prevent leaking machine-specific interpreter paths, added `.env.example`, `.github/workflows/ci.yml`, Issue/PR templates, and polished `README.md` with badges and project structure.
- **Files Created:** `.env.example`, `.github/workflows/ci.yml`, `.github/ISSUE_TEMPLATE/bug_report.md`, `.github/ISSUE_TEMPLATE/feature_request.md`, `.github/PULL_REQUEST_TEMPLATE.md`.
- **Files Modified:** `.gitignore`, `README.md`, `main.py`, `src/tui.py`, `.version_history/VERSION_TASKS.md`.

---

## 2026-12-18 01:50 (+05:30) — Cross-Reference to GitHub-Actions-Updators
- **Summary:** Added clean cross-references to `https://github.com/HelloYug/GitHub-Actions-Updators` in `README.md` (Related Project section), `docs/HANDOVER.md` (sibling automation repository note), and `instagram-views-updater/README.md`.
- **Files Modified:** `README.md`, `docs/HANDOVER.md`, `.version_history/VERSION_TASKS.md` (and `Updators GitHub Action/instagram-views-updater/README.md`).
