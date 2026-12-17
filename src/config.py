"""
Centralized configuration for the Instagram Media Archiver & Downloader CLI.

All tunable parameters—rate limits, jitter ranges, batch cooldowns, scan limits,
directory paths, and default CLI behavior—live here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Tuple

# ---------------------------------------------------------------------------
# Project Paths (Anchored to Project Root — parent of src/)
# ---------------------------------------------------------------------------
BASE_DIR: Path = Path(__file__).resolve().parent.parent
DOWNLOADS_DIR: Path = BASE_DIR / "downloads"
SESSIONS_DIR: Path = BASE_DIR / "sessions"
DB_PATH: Path = BASE_DIR / "database" / "archive_state.db"

# ---------------------------------------------------------------------------
# Supported Options & Defaults
# ---------------------------------------------------------------------------
CONTENT_TYPES: Tuple[str, ...] = (
    "dp",
    "reels",
    "videos",
    "posts",
    "highlights",
    "stories",
    "audio",
    "all",
)
SELECTION_MODES: Tuple[str, ...] = ("full", "latest", "top")
SORT_METRICS: Tuple[str, ...] = ("likes", "views")
RATE_LIMIT_STRATEGIES: Tuple[str, ...] = ("exit", "backoff")
SUPPORTED_BROWSERS: Tuple[str, ...] = ("firefox", "chrome", "edge", "brave", "chromium")

DEFAULT_CONTENT_TYPE: str = "all"
DEFAULT_MODE: str = "latest"
DEFAULT_COUNT: int = 10
DEFAULT_SORT_BY: str = "likes"
DEFAULT_RATE_LIMIT_STRATEGY: str = "exit"

# ---------------------------------------------------------------------------
# Scanning & Safety Limits
# ---------------------------------------------------------------------------
# Maximum number of posts to inspect during Phase 1 (Metadata Scan) of Top-X mode.
# Keeps large accounts from triggering Instagram GraphQL rate limits.
MAX_SCAN_LIMIT: int = 150

# ---------------------------------------------------------------------------
# Anti-Ban, Pacing & Backoff Parameters (seconds)
# ---------------------------------------------------------------------------
# Randomized sleep jitter between media downloads / requests
ANON_DELAY_RANGE: Tuple[float, float] = (4.0, 8.0)
AUTH_DELAY_RANGE: Tuple[float, float] = (15.0, 30.0)

# Lighter pacing used during Phase 1 metadata pagination (every page / batch)
SCAN_PAGE_DELAY_RANGE: Tuple[float, float] = (1.5, 3.5)
SCAN_ITEMS_PER_PAUSE: int = 12

# Batch cooldown: pause after every N downloaded items
BATCH_SIZE: int = 20
BATCH_COOLDOWN_RANGE: Tuple[float, float] = (60.0, 120.0)

# Exponential backoff schedule on HTTP 429 / rate-limit when strategy == "backoff"
# 5 minutes -> 15 minutes -> 30 minutes
BACKOFF_SCHEDULE_SECONDS: Tuple[int, ...] = (300, 900, 1800)

# Suggested wait time shown to the user when strategy == "exit"
DEFAULT_EXIT_COOLDOWN_MINUTES: int = 15

# ---------------------------------------------------------------------------
# Network & Client Identity
# ---------------------------------------------------------------------------
USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT_SECONDS: int = 30


@dataclass
class AppConfig:
    """Runtime configuration object built from defaults and CLI overrides."""

    downloads_dir: Path = DOWNLOADS_DIR
    sessions_dir: Path = SESSIONS_DIR
    db_path: Path = DB_PATH

    max_scan_limit: int = MAX_SCAN_LIMIT
    anon_delay_range: Tuple[float, float] = ANON_DELAY_RANGE
    auth_delay_range: Tuple[float, float] = AUTH_DELAY_RANGE
    scan_page_delay_range: Tuple[float, float] = SCAN_PAGE_DELAY_RANGE
    scan_items_per_pause: int = SCAN_ITEMS_PER_PAUSE

    batch_size: int = BATCH_SIZE
    batch_cooldown_range: Tuple[float, float] = BATCH_COOLDOWN_RANGE
    backoff_schedule: Tuple[int, ...] = BACKOFF_SCHEDULE_SECONDS
    rate_limit_strategy: str = DEFAULT_RATE_LIMIT_STRATEGY

    user_agent: str = USER_AGENT
    request_timeout: int = REQUEST_TIMEOUT_SECONDS

    # Optional authenticated burner session settings (Anonymous by default)
    session_user: str | None = None
    session_file: Path | None = None
    cookies_from_browser: str | None = None
    session_id_cookie: str | None = None

    # Optional date-range filters (UTC dates, inclusive)
    since_date: object | None = None  # datetime | None
    until_date: object | None = None  # datetime | None

    # Optional audio-only extraction (MP3 via yt-dlp + FFmpeg, or native m4a)
    audio_only: bool = False

    # Local deterministic post-processing outputs (100% offline, zero AI APIs)
    generate_brief: bool = True
    export_csv: bool = True
    extract_palette: bool = False
    optimize_web: bool = False
    transcribe_reels: bool = False
    transcribe_limit: int = 10
    whisper_model: str = "base"

    # Runtime flags
    dry_run: bool = False
    headless_progress: bool = False  # True when driven by Textual TUI (avoids raw Rich Live clashes)
    cancel_event: object | None = None  # Optional threading.Event for clean TUI cancellation
    progress_callback: object | None = None  # Optional callable(dict) for live TUI status/progress updates
    extra_options: dict = field(default_factory=dict)

    @property
    def is_authenticated(self) -> bool:
        return bool(
            self.session_user
            or self.session_file
            or self.cookies_from_browser
            or self.session_id_cookie
        )

    def ensure_directories(self) -> None:
        self.downloads_dir = Path(self.downloads_dir).expanduser().resolve()
        self.sessions_dir = Path(self.sessions_dir).expanduser().resolve()
        self.db_path = Path(self.db_path).expanduser().resolve()
        if self.session_file is not None:
            self.session_file = Path(self.session_file).expanduser().resolve()
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
