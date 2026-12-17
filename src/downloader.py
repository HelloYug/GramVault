"""
Core Instagram Archiver & Downloader engine.

Combines:
- URL / username parser (strips tracking query parameters like ?igsh=...)
- Primary engine: instaloader (profiles, posts, carousels, reels, DPs, metadata)
- Fallback engine: yt-dlp (for single Reel/video URLs if instaloader hits a snag)
- Two-phase Top-X engagement ranking (Metadata Scan -> Rank -> Download)
- Latest-X early stopping & Full Profile archival
- Safe anonymous-first execution with optional burner session / browser cookie import
- SQLite resume tracking & clean metadata.json output
"""

from __future__ import annotations

import html as html_lib
import json
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import instaloader
from instaloader.exceptions import (
    BadResponseException,
    ConnectionException,
    LoginRequiredException,
    PrivateProfileNotFollowedException,
    ProfileNotExistsException,
    TooManyRequestsException,
)
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from src.config import AppConfig
from src.db import DownloadDB
from src.exporter import run_post_processing
from src.rate_limiter import RateLimiter, RateLimitExceededError


def parse_date_filter(raw: Optional[str], *, end_of_day: bool = False) -> Optional[datetime]:
    """Parse a YYYY-MM-DD date string into a UTC datetime (start or end of day)."""
    if not raw or not raw.strip():
        return None
    dt = datetime.strptime(raw.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return dt


# ---------------------------------------------------------------------------
# Input Parsing
# ---------------------------------------------------------------------------
class TargetType(str, Enum):
    PROFILE = "profile"
    MEDIA = "media"


@dataclass
class ParsedTarget:
    raw_input: str
    target_type: TargetType
    username: Optional[str] = None
    shortcode: Optional[str] = None
    media_hint: Optional[str] = None  # "reel", "post", "tv"
    clean_url: str = ""


_MEDIA_PATH_PREFIXES = {"p": "post", "reel": "reel", "reels": "reel", "tv": "tv"}
_RESERVED_PATHS = {
    "explore",
    "accounts",
    "direct",
    "stories",
    "about",
    "developer",
    "legal",
    "privacy",
    "terms",
}
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]{5,32}$")


def parse_input(raw_input: str) -> ParsedTarget:
    """
    Auto-detect whether the input is a Profile URL, raw @username, or a direct
    Post/Reel/TV URL. Strips all tracking query parameters (?igsh=..., etc.).
    """
    cleaned = raw_input.strip()
    if not cleaned:
        raise ValueError("Input cannot be empty.")

    # Raw username or @username (no slashes or instagram.com)
    if "instagram.com" not in cleaned.lower() and "/" not in cleaned:
        username = cleaned.lstrip("@").strip().lower()
        if not _USERNAME_RE.match(username):
            raise ValueError(f"Invalid Instagram username: '{raw_input}'")
        return ParsedTarget(
            raw_input=raw_input,
            target_type=TargetType.PROFILE,
            username=username,
            clean_url=f"https://www.instagram.com/{username}/",
        )

    # Ensure scheme so urlparse behaves predictably
    url_to_parse = cleaned
    if not url_to_parse.lower().startswith(("http://", "https://")):
        url_to_parse = "https://" + url_to_parse

    parsed = urlparse(url_to_parse)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host != "instagram.com" and not host.endswith(".instagram.com"):
        raise ValueError(f"Unsupported domain '{parsed.netloc}'. Expected instagram.com.")

    # Drop query params (?igsh=...) & fragment; split path segments
    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        raise ValueError(f"Could not extract a username or shortcode from '{raw_input}'.")

    # Pattern 1: /p/<shortcode>, /reel/<shortcode>, /reels/<shortcode>, /tv/<shortcode>
    first = segments[0].lower()
    if first in _MEDIA_PATH_PREFIXES and len(segments) >= 2:
        shortcode = segments[1]
        if not _SHORTCODE_RE.match(shortcode):
            raise ValueError(f"Invalid media shortcode '{shortcode}' in URL.")
        media_hint = _MEDIA_PATH_PREFIXES[first]
        canonical_prefix = "reel" if media_hint == "reel" else first
        return ParsedTarget(
            raw_input=raw_input,
            target_type=TargetType.MEDIA,
            shortcode=shortcode,
            media_hint=media_hint,
            clean_url=f"https://www.instagram.com/{canonical_prefix}/{shortcode}/",
        )

    # Pattern 2: /<username>/p/<shortcode> or /<username>/reel/<shortcode>
    if len(segments) >= 3 and segments[1].lower() in _MEDIA_PATH_PREFIXES:
        username = segments[0].lstrip("@").lower()
        media_hint = _MEDIA_PATH_PREFIXES[segments[1].lower()]
        shortcode = segments[2]
        if not _SHORTCODE_RE.match(shortcode):
            raise ValueError(f"Invalid media shortcode '{shortcode}' in URL.")
        canonical_prefix = "reel" if media_hint == "reel" else segments[1].lower()
        return ParsedTarget(
            raw_input=raw_input,
            target_type=TargetType.MEDIA,
            username=username,
            shortcode=shortcode,
            media_hint=media_hint,
            clean_url=f"https://www.instagram.com/{canonical_prefix}/{shortcode}/",
        )

    # Pattern 3: /<username>/ (or /<username>/reels/, /<username>/tagged/, etc.)
    if first in _RESERVED_PATHS:
        raise ValueError(f"Instagram path '/{first}/' is not a downloadable profile or media URL.")

    username = segments[0].lstrip("@").lower()
    if not _USERNAME_RE.match(username):
        raise ValueError(f"Invalid Instagram username '{username}' in URL.")

    return ParsedTarget(
        raw_input=raw_input,
        target_type=TargetType.PROFILE,
        username=username,
        clean_url=f"https://www.instagram.com/{username}/",
    )


# ---------------------------------------------------------------------------
# Lightweight Metadata Container (Used for Top-X Phase 1 & metadata.json)
# ---------------------------------------------------------------------------
@dataclass
class PostSummary:
    shortcode: str
    username: str
    content_category: str  # "reels", "videos", "posts"
    is_video: bool
    is_reel: bool
    is_carousel: bool
    likes: int
    views: int
    comments: int
    caption: str
    posted_at: datetime
    url: str
    post_obj: Any = field(default=None, repr=False)

    def to_metadata_dict(self, files: List[str], engine: str) -> Dict[str, Any]:
        return {
            "shortcode": self.shortcode,
            "content_type": self.content_category,
            "posted_at": self.posted_at.isoformat(timespec="seconds"),
            "likes": self.likes,
            "views": self.views,
            "comments": self.comments,
            "caption": self.caption,
            "url": self.url,
            "files": files,
            "engine": engine,
        }


@dataclass
class RunResult:
    target: str
    username: str
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    rate_limited: bool = False
    resume_message: str = ""
    metadata_path: Optional[Path] = None


class PrivateAccountError(PermissionError):
    """Raised when a target account or media owner is private and inaccessible."""

    def __init__(
        self,
        username: str,
        target_url: str,
        *,
        needs_session: bool = True,
        message: Optional[str] = None,
    ) -> None:
        self.username = username
        self.target_url = target_url
        self.needs_session = needs_session
        default_msg = (
            f"@{username} is a PRIVATE account. Provide a burner 'sessionid' cookie "
            f"(from an account that follows @{username}) or cancel."
            if needs_session
            else f"Access denied: @{username} is a PRIVATE account and your current burner session does not follow it."
        )
        super().__init__(message or default_msg)


# ---------------------------------------------------------------------------
# Error Classification Helpers
# ---------------------------------------------------------------------------
def _is_rate_limit_error(exc: Exception) -> bool:
    if isinstance(exc, TooManyRequestsException):
        return True
    if isinstance(exc, ConnectionException) and "429" in str(exc):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "429",
            "too many requests",
            "please wait a few minutes",
            "rate limit",
            "throttled",
        )
    )


def _is_login_wall_error(exc: Exception) -> bool:
    if isinstance(exc, LoginRequiredException):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "login required",
            "redirected to login",
            "/accounts/login",
            "login page",
            "401 unauthorized",
            "checkpoint_required",
            "challenge_required",
            "sign in to confirm",
            "cookies",
        )
    )


def _is_transient_network_error(exc: Exception) -> bool:
    """Return True for recoverable mid-process network/IO drops (not 429 or login walls)."""
    if _is_rate_limit_error(exc) or _is_login_wall_error(exc):
        return False
    if isinstance(exc, (ConnectionException, TimeoutError, ConnectionError, IOError)):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "timed out",
            "timeout",
            "connection reset",
            "connection aborted",
            "temporarily unavailable",
            "incomplete download",
            "chunkedencodingerror",
            "remote disconnected",
            "ssl",
            "502",
            "503",
            "504",
        )
    )


# ---------------------------------------------------------------------------
# Main Archiver Engine
# ---------------------------------------------------------------------------
class InstaArchiver:
    """Orchestrates downloading, filtering, rate-limiting, fallback, and metadata."""

    def __init__(
        self,
        config: AppConfig,
        db: DownloadDB,
        console: Optional[Console] = None,
    ) -> None:
        self.config = config
        self.db = db
        self.console = console or Console()
        self.rate_limiter = RateLimiter(config=config, console=self.console)
        self.config.ensure_directories()
        self.loader = self._build_instaloader()

    def _build_instaloader(self) -> instaloader.Instaloader:
        loader = instaloader.Instaloader(
            sleep=False,  # Let our RateLimiter handle pacing, 429 backoff, and clean exit visibly
            user_agent=self.config.user_agent,
            download_pictures=True,
            download_videos=True,
            download_video_thumbnails=False,
            download_geotags=False,
            download_comments=False,
            save_metadata=False,
            compress_json=False,
            max_connection_attempts=1,  # RateLimiter handles retries/backoff
            request_timeout=float(self.config.request_timeout),
            quiet=True,
        )

        # Optional authenticated session (burner account only)
        if self.config.session_file or self.config.session_user:
            self._load_saved_session(loader)
        elif self.config.session_id_cookie:
            self._import_session_id_cookie(loader, self.config.session_id_cookie)
        elif self.config.cookies_from_browser:
            self._import_browser_cookies(loader, self.config.cookies_from_browser)

        return loader

    def _load_saved_session(self, loader: instaloader.Instaloader) -> None:
        session_file = self.config.session_file
        session_user = self.config.session_user

        if session_file is None and session_user:
            session_file = self.config.sessions_dir / f"{session_user}.session"

        if session_file is None or not session_file.exists():
            raise FileNotFoundError(
                f"Session file not found: {session_file}. "
                "See README.md for safe burner session setup."
            )

        username = session_user or session_file.stem
        loader.load_session_from_file(username=username, filename=str(session_file))
        self.console.print(
            f"[green]Loaded burner session for[/green] [bold]@{username}[/bold] "
            f"[dim]({session_file.name})[/dim]"
        )

    def _import_session_id_cookie(
        self, loader: instaloader.Instaloader, session_id: str
    ) -> None:
        """
        Authenticate using a pasted Instagram `sessionid` cookie from browser DevTools
        (works on Chrome/Edge/Brave on Windows without Admin privileges).
        Validates the session and caches it to `sessions/<username>.session`.
        """
        from urllib.parse import unquote

        cleaned = unquote(session_id.strip().strip('"').strip("'"))
        if not cleaned:
            raise ValueError("Instagram sessionid cookie cannot be empty.")

        loader.context._session.cookies.set(
            "sessionid", cleaned, domain=".instagram.com", path="/"
        )
        logged_in_user = loader.test_login()
        if not logged_in_user:
            raise RuntimeError(
                "Instagram rejected the provided sessionid cookie. "
                "Make sure you copied the full 'sessionid' value from DevTools -> Application -> Cookies."
            )

        loader.context.username = logged_in_user
        saved_path = self.config.sessions_dir / f"{logged_in_user}.session"
        loader.save_session_to_file(filename=str(saved_path))
        self.console.print(
            f"[green]Authenticated burner account[/green] [bold]@{logged_in_user}[/bold] "
            f"[dim](cached to sessions/{saved_path.name} — next time use Saved Session File!)[/dim]"
        )

    def _import_browser_cookies(
        self, loader: instaloader.Instaloader, browser: str
    ) -> None:
        """
        Import Instagram session cookies from a local browser (Firefox/Chrome/Edge/Brave)
        into instaloader without ever touching or storing a password.
        """
        try:
            import browser_cookie3  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "Importing browser cookies requires 'browser-cookie3'. "
                "Install it with: pip install browser-cookie3"
            ) from exc

        browser_key = browser.lower()
        loader_map = {
            "firefox": browser_cookie3.firefox,
            "chrome": browser_cookie3.chrome,
            "edge": browser_cookie3.edge,
            "brave": browser_cookie3.brave,
            "chromium": browser_cookie3.chromium,
        }
        if browser_key not in loader_map:
            raise ValueError(f"Unsupported browser '{browser}'. Choose from {list(loader_map)}.")

        try:
            cj = loader_map[browser_key](domain_name=".instagram.com")
        except Exception as exc:
            err_name = type(exc).__name__
            if "Admin" in err_name or "admin" in str(exc).lower() or isinstance(exc, PermissionError):
                raise PermissionError(
                    f"Cannot read {browser.title()} cookies directly on Windows while {browser.title()} "
                    f"is open (Chrome/Edge lock their cookie DB and require Admin).\n"
                    f"Easy fix (no Admin needed): Switch Session Mode to 'Paste sessionid Cookie' "
                    f"(copy 'sessionid' from DevTools -> Application -> Cookies -> instagram.com), "
                    f"or use Firefox instead."
                ) from exc
            raise
        cookie_dict = {c.name: c.value for c in cj if "instagram.com" in c.domain}
        if "sessionid" not in cookie_dict:
            raise RuntimeError(
                f"No active Instagram 'sessionid' cookie found in {browser}. "
                "Log in with a dedicated burner account in that browser first."
            )

        loader.context._session.cookies.update(cookie_dict)
        logged_in_user = loader.test_login()
        if not logged_in_user:
            raise RuntimeError(
                f"Cookies imported from {browser}, but Instagram did not validate the session."
            )

        loader.context.username = logged_in_user
        saved_path = self.config.sessions_dir / f"{logged_in_user}.session"
        loader.save_session_to_file(filename=str(saved_path))
        self.console.print(
            f"[green]Imported {browser} cookies for burner account[/green] "
            f"[bold]@{logged_in_user}[/bold] [dim](cached to sessions/{saved_path.name})[/dim]"
        )

    # ------------------------------------------------------------------
    # Content Classification & Naming Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _classify_post(post: instaloader.Post) -> Tuple[str, bool, bool]:
        """Return (content_category, is_reel, is_carousel)."""
        node = getattr(post, "_node", None) or {}
        typename = node.get("__typename") or getattr(post, "typename", "") or ""
        is_carousel = typename == "GraphSidecar"
        product_type = (node.get("product_type") or getattr(post, "product_type", None) or "").lower()
        # In instaloader 4.16+, Post has no .product_type attribute; it lives on _node.
        # When Instagram omits product_type on grid videos, modern single videos are Reels.
        is_reel = bool(post.is_video and not is_carousel and product_type in ("clips", ""))

        if is_reel:
            return "reels", True, is_carousel
        if post.is_video and not is_carousel:
            return "videos", False, False
        return "posts", False, is_carousel

    @staticmethod
    def _matches_filter(summary: PostSummary, content_filter: str) -> bool:
        if content_filter == "all":
            return True
        if content_filter == "reels":
            return summary.is_reel
        if content_filter in ("videos", "audio"):
            return summary.is_video
        if content_filter == "posts":
            return summary.is_carousel or not summary.is_video
        return False

    def _in_date_range(self, posted_at: datetime) -> Tuple[bool, bool]:
        """Return (matches_range, is_older_than_since)."""
        since_dt = self.config.since_date
        until_dt = self.config.until_date
        if isinstance(until_dt, datetime) and posted_at > until_dt:
            return False, False
        if isinstance(since_dt, datetime) and posted_at < since_dt:
            return False, True
        return True, False

    @classmethod
    def _build_post_summary(cls, post: instaloader.Post) -> PostSummary:
        category, is_reel, is_carousel = cls._classify_post(post)
        node = getattr(post, "_node", None) or {}
        likes = int(getattr(post, "likes", 0) or 0)
        # Read view/play counts from _node first to avoid triggering extra GraphQL calls
        raw_views = (
            node.get("video_view_count")
            or node.get("video_play_count")
            or getattr(post, "video_view_count", 0)
            or 0
        )
        views = int(raw_views or 0)
        comments = int(getattr(post, "comments", 0) or 0)
        caption = getattr(post, "caption", None) or ""
        posted_at = getattr(post, "date_utc", None) or datetime.now(timezone.utc)
        if posted_at.tzinfo is None:
            posted_at = posted_at.replace(tzinfo=timezone.utc)

        prefix = "reel" if is_reel else "p"
        url = f"https://www.instagram.com/{prefix}/{post.shortcode}/"

        return PostSummary(
            shortcode=post.shortcode,
            username=(post.owner_username or "unknown").lower(),
            content_category=category,
            is_video=bool(post.is_video),
            is_reel=is_reel,
            is_carousel=is_carousel,
            likes=likes,
            views=views,
            comments=comments,
            caption=caption,
            posted_at=posted_at,
            url=url,
            post_obj=post,
        )

    @staticmethod
    def _sanitize_path_segment(value: str, fallback: str = "unknown") -> str:
        """Sanitize a path segment against traversal characters or Windows-illegal chars."""
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (value or "").strip())
        cleaned = cleaned.replace("..", "_").strip(". ")
        if not cleaned:
            return fallback
        return cleaned

    def _target_dir(self, username: str, content_type: str) -> Path:
        safe_user = self._sanitize_path_segment(username, fallback="unknown")
        safe_type = self._sanitize_path_segment(content_type, fallback="media")
        out_dir = (self.config.downloads_dir / safe_user / safe_type).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    @classmethod
    def _format_filename(
        cls,
        posted_at: datetime,
        shortcode: str,
        likes: int,
        ext: str,
        slide_index: Optional[int] = None,
    ) -> str:
        date_str = posted_at.strftime("%Y-%m-%d")
        safe_code = cls._sanitize_path_segment(shortcode, fallback="media")
        safe_likes = max(0, int(likes or 0))
        ext_clean = cls._sanitize_path_segment(ext.lstrip("."), fallback="bin")
        if slide_index is not None:
            return f"{date_str}_{safe_code}_{safe_likes}likes_{slide_index:02d}.{ext_clean}"
        return f"{date_str}_{safe_code}_{safe_likes}likes.{ext_clean}"

    def _cleanup_orphaned_temp_files(self, username: str) -> int:
        """Remove stale .part / .json.tmp files left behind by a prior hard crash."""
        profile_dir = self.config.downloads_dir / username
        if not profile_dir.exists():
            return 0
        removed = 0
        for pattern in ("*.part", "*.json.tmp"):
            for stale in profile_dir.rglob(pattern):
                try:
                    stale.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        if removed:
            self.console.print(
                f"[dim]Cleaned up {removed} orphaned temporary file(s) from a prior interrupted run.[/dim]"
            )
        return removed

    def _is_already_archived_on_disk(self, shortcode: str, *, quiet: bool = False) -> bool:
        """
        Return True ONLY if shortcode is in SQLite AND EVERY recorded media file
        still exists on disk with non-zero size. If any file was deleted locally,
        purges the stale SQLite entry so the item is cleanly re-downloaded.
        """
        rel_paths = self.db.get_downloaded_files(shortcode)
        if rel_paths is None:
            return False
        if not rel_paths:
            self.db.remove_downloaded(shortcode)
            return False

        missing = False
        for rel in rel_paths:
            candidate = self.config.downloads_dir / Path(str(rel).replace("\\", "/"))
            if not candidate.exists() or candidate.stat().st_size <= 0:
                missing = True
                break

        if not missing:
            return True

        self.db.remove_downloaded(shortcode)
        if not quiet:
            self.console.print(
                f"[yellow]  {shortcode} was deleted/missing on disk — cleared stale SQLite entry & re-downloading.[/yellow]"
            )
        return False

    # ------------------------------------------------------------------
    # Low-Level Stream Download
    # ------------------------------------------------------------------
    def _download_stream(self, url: str, dest_path: Path) -> Path:
        """
        Download a CDN media URL using instaloader's session with:
        - Atomic .part -> rename
        - Login-wall HTML redirect detection
        - Content-Length & non-empty integrity verification
        - Mid-stream cancellation support
        """
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
        session = self.loader.context._session
        with session.get(
            url,
            stream=True,
            timeout=self.config.request_timeout,
            headers={"User-Agent": self.config.user_agent},
        ) as response:
            if response.status_code == 429:
                raise TooManyRequestsException("HTTP 429 from Instagram CDN")
            final_url = (response.url or "").lower()
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "/accounts/login" in final_url or "text/html" in content_type:
                raise LoginRequiredException(
                    "Instagram redirected the media request to the login page."
                )
            response.raise_for_status()

            expected_len_hdr = response.headers.get("Content-Length")
            expected_len = int(expected_len_hdr) if expected_len_hdr and expected_len_hdr.isdigit() else 0
            bytes_written = 0

            try:
                with open(tmp_path, "wb") as fh:
                    for chunk in response.iter_content(chunk_size=65536):
                        self._check_cancelled()
                        if chunk:
                            fh.write(chunk)
                            bytes_written += len(chunk)

                if bytes_written == 0:
                    raise IOError("Incomplete download: received 0 bytes from CDN.")
                if expected_len > 0 and bytes_written < expected_len:
                    raise IOError(
                        f"Incomplete download: received {bytes_written:,} of {expected_len:,} bytes."
                    )

                tmp_path.replace(dest_path)
            except BaseException:
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                raise
        return dest_path

    # ------------------------------------------------------------------
    # Profile Picture (DP) Download
    # ------------------------------------------------------------------
    def _download_profile_pic(
        self, profile: instaloader.Profile, metadata_items: Dict[str, Any]
    ) -> Tuple[int, int]:
        """Download highest available resolution DP for a profile."""
        username = profile.username.lower()
        shortcode_key = f"dp_{username}"
        dp_url = profile.profile_pic_url

        if not dp_url:
            self.console.print("[yellow]No profile picture URL available.[/yellow]")
            return 0, 0

        if self._is_already_archived_on_disk(shortcode_key):
            self.console.print(
                f"[dim]  Skipping DP for @{username} (already archived on disk)[/dim]"
            )
            return 0, 1

        out_dir = self._target_dir(username, "dp")
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        dest_path = out_dir / f"{date_str}_{username}_dp.jpg"

        if self.config.dry_run:
            self.console.print(f"[cyan][Dry Run][/cyan] Would download DP -> {dest_path}")
            return 0, 0

        while True:
            try:
                self._download_stream(dp_url, dest_path)
                self.rate_limiter.reset_backoff()
                break
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self.rate_limiter.handle_rate_limit(str(exc))
                    continue
                raise
        rel_path = str(dest_path.relative_to(self.config.downloads_dir))
        self.db.mark_downloaded(
            shortcode=shortcode_key,
            username=username,
            content_type="dp",
            media_url=dp_url,
            file_paths=[rel_path],
            likes=0,
            views=0,
            comments=0,
            caption=f"Profile picture for @{username}",
            posted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            engine="instaloader",
        )
        metadata_items[shortcode_key] = {
            "shortcode": shortcode_key,
            "content_type": "dp",
            "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "likes": 0,
            "views": 0,
            "comments": 0,
            "caption": f"Profile picture for @{username}",
            "url": f"https://www.instagram.com/{username}/",
            "files": [rel_path],
            "engine": "instaloader",
        }
        self.console.print(f"[green]Downloaded DP:[/green] {dest_path.name}")
        return 1, 0

    # ------------------------------------------------------------------
    # Single Post Download (instaloader primary + yt-dlp fallback)
    # ------------------------------------------------------------------
    def _download_post_with_instaloader(
        self, summary: PostSummary
    ) -> List[Path]:
        """Download photo, video, reel, or carousel using instaloader's Post object."""
        post: instaloader.Post = summary.post_obj
        out_dir = self._target_dir(summary.username, summary.content_category)
        saved_files: List[Path] = []

        if summary.is_carousel:
            nodes = list(post.get_sidecar_nodes())
            for idx, node in enumerate(nodes, start=1):
                self._check_cancelled()
                if node.is_video and node.video_url:
                    fname = self._format_filename(
                        summary.posted_at, summary.shortcode, summary.likes, "mp4", slide_index=idx
                    )
                    dest = out_dir / fname
                    if dest.exists() and dest.stat().st_size > 0:
                        saved_files.append(dest)
                    else:
                        saved_files.append(self._download_stream(node.video_url, dest))
                else:
                    fname = self._format_filename(
                        summary.posted_at, summary.shortcode, summary.likes, "jpg", slide_index=idx
                    )
                    dest = out_dir / fname
                    if dest.exists() and dest.stat().st_size > 0:
                        saved_files.append(dest)
                    else:
                        saved_files.append(self._download_stream(node.display_url, dest))
        elif summary.is_video:
            video_url = post.video_url
            if not video_url:
                raise BadResponseException("Post marked as video, but video_url is empty.")
            fname = self._format_filename(
                summary.posted_at, summary.shortcode, summary.likes, "mp4"
            )
            saved_files.append(self._download_stream(video_url, out_dir / fname))
        else:
            fname = self._format_filename(
                summary.posted_at, summary.shortcode, summary.likes, "jpg"
            )
            saved_files.append(self._download_stream(post.url, out_dir / fname))

        return saved_files

    def _download_with_ytdlp(
        self,
        url: str,
        shortcode: str,
        username_hint: Optional[str] = None,
        content_category: str = "reels",
    ) -> Tuple[PostSummary, List[Path]]:
        """
        Fallback engine using yt-dlp for single Reel/video URLs when instaloader
        hits a snag (e.g., login wall or GraphQL change).
        """
        try:
            import yt_dlp  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "yt-dlp fallback requested, but 'yt-dlp' is not installed. "
                "Install it with: pip install yt-dlp"
            ) from exc

        common_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "http_headers": {"User-Agent": self.config.user_agent},
            "socket_timeout": self.config.request_timeout,
            "retries": 2,
        }
        if self.config.cookies_from_browser:
            common_opts["cookiesfrombrowser"] = (self.config.cookies_from_browser,)

        # Step 1: Extract info to build our clean naming convention
        with yt_dlp.YoutubeDL(common_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise RuntimeError(f"yt-dlp could not extract metadata for {url}")

        username = (
            info.get("uploader_id")
            or info.get("channel")
            or username_hint
            or "unknown"
        ).lstrip("@").lower()
        likes = int(info.get("like_count") or 0)
        views = int(info.get("view_count") or 0)
        comments = int(info.get("comment_count") or 0)
        caption = info.get("description") or info.get("title") or ""

        ts = info.get("timestamp")
        upload_date = info.get("upload_date")
        if ts:
            posted_at = datetime.fromtimestamp(ts, tz=timezone.utc)
        elif isinstance(upload_date, str) and len(upload_date) == 8 and upload_date.isdigit():
            posted_at = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
        else:
            posted_at = datetime.now(timezone.utc)

        is_reel = "/reel/" in url or content_category == "reels"
        category = "reels" if is_reel else "videos"
        out_dir = self._target_dir(username, category)

        date_str = posted_at.strftime("%Y-%m-%d")
        base_stem = f"{date_str}_{shortcode}_{max(0, likes)}likes"
        outtmpl = str(out_dir / f"{base_stem}.%(ext)s")

        dl_opts = {
            **common_opts,
            "outtmpl": outtmpl,
            "format": "bv*+ba/b",
            "merge_output_format": "mp4",
        }

        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            ydl.download([url])

        ignored_suffixes = {".part", ".ytdl", ".tmp"}
        matched_files = sorted(
            p for p in out_dir.glob(f"{base_stem}.*") if p.suffix.lower() not in ignored_suffixes
        )
        if not matched_files:
            raise RuntimeError(f"yt-dlp completed but no output file was found in {out_dir}")

        summary = PostSummary(
            shortcode=shortcode,
            username=username,
            content_category=category,
            is_video=True,
            is_reel=is_reel,
            is_carousel=False,
            likes=likes,
            views=views,
            comments=comments,
            caption=caption,
            posted_at=posted_at,
            url=url,
        )
        return summary, matched_files

    def _download_audio_with_ytdlp(
        self,
        url: str,
        shortcode: str,
        username_hint: Optional[str] = None,
    ) -> Tuple[PostSummary, List[Path]]:
        """Extract standalone audio (MP3 if FFmpeg is available, else native m4a) via yt-dlp."""
        try:
            import yt_dlp  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "Audio extraction requires 'yt-dlp'. Install it with: pip install yt-dlp"
            ) from exc

        common_opts: Dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "http_headers": {"User-Agent": self.config.user_agent},
            "socket_timeout": self.config.request_timeout,
            "retries": 2,
        }
        if self.config.cookies_from_browser:
            common_opts["cookiesfrombrowser"] = (self.config.cookies_from_browser,)

        with yt_dlp.YoutubeDL(common_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise RuntimeError(f"yt-dlp could not extract audio metadata for {url}")

        username = (
            info.get("uploader_id")
            or info.get("channel")
            or username_hint
            or "unknown"
        ).lstrip("@").lower()
        likes = int(info.get("like_count") or 0)
        views = int(info.get("view_count") or 0)
        comments = int(info.get("comment_count") or 0)
        caption = info.get("description") or info.get("title") or ""
        ts = info.get("timestamp")
        posted_at = (
            datetime.fromtimestamp(ts, tz=timezone.utc) if ts else datetime.now(timezone.utc)
        )

        out_dir = self._target_dir(username, "audio")
        date_str = posted_at.strftime("%Y-%m-%d")
        base_stem = f"{date_str}_{self._sanitize_path_segment(shortcode)}_{max(0, likes)}likes"
        outtmpl = str(out_dir / f"{base_stem}.%(ext)s")

        dl_opts: Dict[str, Any] = {
            **common_opts,
            "outtmpl": outtmpl,
            "format": "bestaudio/best",
        }
        if shutil.which("ffmpeg"):
            dl_opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]

        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            ydl.download([url])

        ignored_suffixes = {".part", ".ytdl", ".tmp"}
        matched_files = sorted(
            p for p in out_dir.glob(f"{base_stem}.*") if p.suffix.lower() not in ignored_suffixes
        )
        if not matched_files:
            raise RuntimeError(f"yt-dlp audio extraction produced no file in {out_dir}")

        summary = PostSummary(
            shortcode=shortcode,
            username=username,
            content_category="audio",
            is_video=True,
            is_reel="/reel/" in url,
            is_carousel=False,
            likes=likes,
            views=views,
            comments=comments,
            caption=caption,
            posted_at=posted_at,
            url=url,
        )
        return summary, matched_files

    def _download_via_embed(
        self,
        url: str,
        shortcode: str,
        username_hint: Optional[str] = None,
    ) -> Tuple[PostSummary, List[Path]]:
        """
        Tier-2 anonymous fallback: parse Instagram's public /p/<shortcode>/embed/captioned/
        page to rescue single public photos, carousels, and Reels when instaloader hits
        a GraphQL login wall.
        """
        embed_url = f"https://www.instagram.com/p/{shortcode}/embed/captioned/"
        session = self.loader.context._session
        with session.get(
            embed_url,
            timeout=self.config.request_timeout,
            headers={
                "User-Agent": self.config.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        ) as resp:
            if resp.status_code == 429:
                raise TooManyRequestsException("HTTP 429 from Instagram embed endpoint")
            if "/accounts/login" in (resp.url or "").lower():
                raise LoginRequiredException("Embed endpoint redirected to login page.")
            resp.raise_for_status()
            body = resp.text

        media_node: Optional[Dict[str, Any]] = None
        json_match = re.search(
            r'"shortcode_media"\s*:\s*(\{.+?\})\s*,\s*"extensions"', body, re.DOTALL
        )
        if json_match:
            try:
                media_node = json.loads(json_match.group(1))
            except Exception:
                media_node = None

        media_entries: List[Tuple[str, str]] = []
        username = (username_hint or "unknown").lower()
        likes = 0
        views = 0
        comments = 0
        caption = ""
        posted_at = datetime.now(timezone.utc)
        is_video = False
        is_carousel = False

        if isinstance(media_node, dict):
            owner = media_node.get("owner") or {}
            if owner.get("username"):
                username = str(owner["username"]).lower()
            likes = int(((media_node.get("edge_media_preview_like") or {}).get("count")) or 0)
            views = int(media_node.get("video_view_count") or media_node.get("video_play_count") or 0)
            comments = int(((media_node.get("edge_media_to_comment") or {}).get("count")) or 0)
            cap_edges = ((media_node.get("edge_media_to_caption") or {}).get("edges")) or []
            if cap_edges:
                caption = (cap_edges[0].get("node") or {}).get("text") or ""
            ts = media_node.get("taken_at_timestamp")
            if ts:
                posted_at = datetime.fromtimestamp(int(ts), tz=timezone.utc)

            sidecar = ((media_node.get("edge_sidecar_to_children") or {}).get("edges")) or []
            if sidecar:
                is_carousel = True
                for edge in sidecar:
                    node = edge.get("node") or {}
                    if node.get("is_video") and node.get("video_url"):
                        media_entries.append((node["video_url"], "mp4"))
                    elif node.get("display_url"):
                        media_entries.append((node["display_url"], "jpg"))
            elif media_node.get("is_video") and media_node.get("video_url"):
                is_video = True
                media_entries.append((media_node["video_url"], "mp4"))
            elif media_node.get("display_url"):
                media_entries.append((media_node["display_url"], "jpg"))

        if not media_entries:
            img_match = re.search(
                r'class="EmbeddedMediaImage"[^>]+src="([^"]+)"', body
            ) or re.search(r'src="([^"]+)"[^>]+class="EmbeddedMediaImage"', body)
            if img_match:
                media_entries.append((html_lib.unescape(img_match.group(1)), "jpg"))
            user_match = re.search(r'class="UsernameText"[^>]*>([^<]+)<', body)
            if user_match:
                username = user_match.group(1).strip().lstrip("@").lower()

        if not media_entries:
            raise BadResponseException("Could not locate media URLs in Instagram embed page.")

        category = "reels" if (is_video and "/reel/" in url) else ("videos" if is_video else "posts")
        out_dir = self._target_dir(username, category)
        saved_files: List[Path] = []
        for idx, (cdn_url, ext) in enumerate(media_entries, start=1):
            slide_idx = idx if len(media_entries) > 1 else None
            fname = self._format_filename(posted_at, shortcode, likes, ext, slide_index=slide_idx)
            saved_files.append(self._download_stream(cdn_url, out_dir / fname))

        summary = PostSummary(
            shortcode=shortcode,
            username=username,
            content_category=category,
            is_video=is_video,
            is_reel=category == "reels",
            is_carousel=is_carousel,
            likes=likes,
            views=views,
            comments=comments,
            caption=caption,
            posted_at=posted_at,
            url=url,
        )
        return summary, saved_files

    def _download_single_summary(
        self,
        summary: PostSummary,
        metadata_items: Dict[str, Any],
        is_first_item: bool,
        profile_info: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, bool]:
        """
        Download a single PostSummary with pacing, SQLite + disk dedupe, transient
        network retry, yt-dlp fallback, incremental metadata.json checkpoint,
        and batch cooldown. Returns (was_downloaded, was_skipped).
        """
        if self._is_already_archived_on_disk(summary.shortcode):
            self.console.print(
                f"[dim]  Skipping {summary.shortcode} (already archived on disk)[/dim]"
            )
            return False, True

        if self.config.dry_run:
            self.console.print(
                f"[cyan][Dry Run][/cyan] Would download {summary.content_category}/"
                f"{summary.shortcode} ({summary.likes:,} likes, {summary.views:,} views)"
            )
            return False, False

        if not is_first_item:
            self.rate_limiter.sleep_between_requests()

        transient_attempts = 0
        max_transient_retries = 3

        while True:
            self._check_cancelled()
            try:
                if self.config.audio_only:
                    summary, files = self._download_audio_with_ytdlp(
                        url=summary.url,
                        shortcode=summary.shortcode,
                        username_hint=summary.username,
                    )
                    engine_used = "yt-dlp-audio"
                else:
                    files = self._download_post_with_instaloader(summary)
                    engine_used = "instaloader"
                self.rate_limiter.reset_backoff()
                break
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self.rate_limiter.handle_rate_limit(str(exc))
                    continue

                if _is_transient_network_error(exc) and transient_attempts < max_transient_retries:
                    transient_attempts += 1
                    retry_wait = 3 * (2 ** (transient_attempts - 1))
                    self.console.print(
                        f"[yellow]  Transient network error on {summary.shortcode} ({exc}). "
                        f"Retrying in {retry_wait}s ({transient_attempts}/{max_transient_retries})...[/yellow]"
                    )
                    time.sleep(retry_wait)
                    continue

                # For video/reel failures (e.g., CDN/login snag), try yt-dlp fallback
                if summary.is_video:
                    self.console.print(
                        f"[yellow]  instaloader snag on {summary.shortcode} ({exc}). "
                        f"Trying yt-dlp fallback...[/yellow]"
                    )
                    try:
                        summary, files = self._download_with_ytdlp(
                            url=summary.url,
                            shortcode=summary.shortcode,
                            username_hint=summary.username,
                            content_category=summary.content_category,
                        )
                        engine_used = "yt-dlp"
                        self.rate_limiter.reset_backoff()
                        break
                    except Exception as ytdlp_exc:
                        self.db.record_failure(
                            target=summary.url,
                            shortcode=summary.shortcode,
                            error_type=type(ytdlp_exc).__name__,
                            error_message=f"instaloader: {exc} | yt-dlp: {ytdlp_exc}",
                        )
                        if _is_login_wall_error(exc) and _is_login_wall_error(ytdlp_exc):
                            raise RateLimitExceededError(
                                "Instagram redirected both instaloader and yt-dlp to the login page. "
                                "Re-run with a dedicated burner session (--cookies-from-browser firefox "
                                "or --session-user <burner>) to resume seamlessly."
                            ) from ytdlp_exc
                        self.console.print(
                            f"[red]  Failed {summary.shortcode}:[/red] {ytdlp_exc}"
                        )
                        return False, False
                elif _is_login_wall_error(exc):
                    self.db.record_failure(
                        target=summary.url,
                        shortcode=summary.shortcode,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                    raise RateLimitExceededError(
                        "Instagram redirected this anonymous request to the login page. "
                        "Progress is saved in SQLite — re-run later or pass a dedicated burner "
                        "session (--cookies-from-browser firefox / --session-user <burner>)."
                    ) from exc
                else:
                    self.db.record_failure(
                        target=summary.url,
                        shortcode=summary.shortcode,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                    self.console.print(f"[red]  Failed {summary.shortcode}:[/red] {exc}")
                    return False, False

        rel_paths = [
            f.resolve().relative_to(self.config.downloads_dir.resolve()).as_posix()
            for f in files
        ]
        self.db.mark_downloaded(
            shortcode=summary.shortcode,
            username=summary.username,
            content_type=summary.content_category,
            media_url=summary.url,
            file_paths=rel_paths,
            likes=summary.likes,
            views=summary.views,
            comments=summary.comments,
            caption=summary.caption,
            posted_at=summary.posted_at.isoformat(timespec="seconds"),
            engine=engine_used,
        )
        metadata_items[summary.shortcode] = summary.to_metadata_dict(rel_paths, engine_used)
        # Incremental checkpoint so even a sudden power cut / SIGKILL preserves metadata.json
        self._save_metadata(summary.username, metadata_items, profile_info)

        names = ", ".join(f.name for f in files)
        self.console.print(
            f"[green]  Saved ({engine_used}):[/green] {names} "
            f"[dim]({summary.likes:,} likes"
            + (f", {summary.views:,} views" if summary.views else "")
            + ")[/dim]"
        )

        self.rate_limiter.record_download_and_maybe_cooldown()
        return True, False

    # ------------------------------------------------------------------
    # Metadata JSON Persistence
    # ------------------------------------------------------------------
    def _load_existing_metadata(self, username: str) -> Dict[str, Any]:
        meta_path = self.config.downloads_dir / username / "metadata.json"
        if meta_path.exists():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                items = {
                    item["shortcode"]: item
                    for item in data.get("items", [])
                    if "shortcode" in item
                }
                return items
            except Exception:
                return {}
        return {}

    def _save_metadata(
        self,
        username: str,
        metadata_items: Dict[str, Any],
        profile_info: Optional[Dict[str, Any]] = None,
    ) -> Path:
        profile_dir = self.config.downloads_dir / username
        profile_dir.mkdir(parents=True, exist_ok=True)
        meta_path = profile_dir / "metadata.json"

        sorted_items = sorted(
            metadata_items.values(),
            key=lambda x: x.get("posted_at", ""),
            reverse=True,
        )
        payload = {
            "username": username,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "total_archived_items": len(sorted_items),
            "profile": profile_info or {},
            "items": sorted_items,
        }
        tmp_path = meta_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(meta_path)
        return meta_path

    # ------------------------------------------------------------------
    # Public Entrypoint: Run Archive Job
    # ------------------------------------------------------------------
    def run(
        self,
        raw_input: str,
        *,
        content_type: str = "all",
        mode: str = "latest",
        count: int = 10,
        sort_by: str = "likes",
    ) -> RunResult:
        target = parse_input(raw_input)
        self.console.print(
            Panel.fit(
                f"[bold cyan]Target:[/bold cyan] {target.clean_url}\n"
                f"[bold cyan]Detected:[/bold cyan] {target.target_type.value.upper()} | "
                f"[bold cyan]Auth Mode:[/bold cyan] "
                f"{'Authenticated (Burner)' if self.config.is_authenticated else 'Anonymous (Safe)'}",
                title="Instagram Media Archiver",
                border_style="cyan",
            )
        )

        if target.target_type == TargetType.MEDIA:
            return self._run_direct_media(target)

        return self._run_profile(
            target=target,
            content_type=content_type,
            mode=mode,
            count=count,
            sort_by=sort_by,
        )

    # ------------------------------------------------------------------
    # Direct Post / Reel / TV URL Flow
    # ------------------------------------------------------------------
    def _run_direct_media(self, target: ParsedTarget) -> RunResult:
        shortcode = target.shortcode or ""
        username = target.username or "direct_media"
        run_id = self.db.start_run(
            target=target.clean_url,
            username=username,
            content_type=target.media_hint or "media",
            mode="direct",
        )
        result = RunResult(target=target.clean_url, username=username)

        if self._is_already_archived_on_disk(shortcode):
            self.console.print(
                f"[yellow]Shortcode {shortcode} is already archived on disk. Skipping.[/yellow]"
            )
            result.skipped = 1
            self.db.finish_run(run_id, status="completed", items_downloaded=0, items_skipped=1)
            return result

        metadata_items: Dict[str, Any] = {}
        try:
            # If the URL includes a username (e.g., /<username>/reel/<shortcode>/),
            # verify account visibility upfront before attempting download.
            if target.username:
                try:
                    owner_prof = self._fetch_profile(target.username)
                    if owner_prof.is_private:
                        if not self.loader.context.is_logged_in:
                            raise PrivateAccountError(
                                owner_prof.username, target.clean_url, needs_session=True
                            )
                        if not owner_prof.followed_by_viewer:
                            raise PrivateAccountError(
                                owner_prof.username, target.clean_url, needs_session=False
                            )
                        self.console.print(
                            f"[yellow]Visibility:[/yellow] PRIVATE (@{owner_prof.username} — access via burner session)"
                        )
                    else:
                        self.console.print(f"[green]Visibility:[/green] PUBLIC (@{owner_prof.username})")
                except PrivateAccountError:
                    raise
                except Exception:
                    # If profile pre-check hits a non-privacy snag, fall through to post lookup
                    pass

            # Primary: instaloader
            post = None
            while True:
                try:
                    post = instaloader.Post.from_shortcode(self.loader.context, shortcode)
                    self.rate_limiter.reset_backoff()
                    break
                except PrivateProfileNotFollowedException as exc:
                    raise PrivateAccountError(
                        target.username or "this account",
                        target.clean_url,
                        needs_session=not self.loader.context.is_logged_in,
                    ) from exc
                except Exception as exc:
                    if _is_rate_limit_error(exc):
                        self.rate_limiter.handle_rate_limit(str(exc))
                        continue
                    self.console.print(
                        f"[yellow]instaloader could not fetch {shortcode} ({exc}). "
                        f"Falling back to embed / yt-dlp...[/yellow]"
                    )
                    break

            if post is not None:
                # Verify owner account visibility from fetched Post metadata
                try:
                    owner_profile = post.owner_profile
                    if owner_profile and owner_profile.is_private:
                        if not self.loader.context.is_logged_in:
                            raise PrivateAccountError(
                                owner_profile.username, target.clean_url, needs_session=True
                            )
                        if not owner_profile.followed_by_viewer:
                            raise PrivateAccountError(
                                owner_profile.username, target.clean_url, needs_session=False
                            )
                        self.console.print(
                            f"[yellow]Visibility:[/yellow] PRIVATE (@{owner_profile.username} — access via burner session)"
                        )
                    elif owner_profile:
                        self.console.print(f"[green]Visibility:[/green] PUBLIC (@{owner_profile.username})")
                except PrivateAccountError:
                    raise
                except Exception:
                    pass

                summary = self._build_post_summary(post)
                result.username = summary.username
                metadata_items = self._load_existing_metadata(summary.username)
                downloaded, skipped = self._download_single_summary(
                    summary, metadata_items, is_first_item=True
                )
                result.downloaded += int(downloaded)
                result.skipped += int(skipped)
                if not downloaded and not skipped and not self.config.dry_run:
                    result.failed += 1
            else:
                if self.config.dry_run:
                    self.console.print(
                        f"[cyan][Dry Run][/cyan] Would download {target.clean_url} via embed / yt-dlp fallback"
                    )
                    self.db.finish_run(
                        run_id,
                        status="completed",
                        items_downloaded=0,
                        items_skipped=0,
                        username=result.username,
                    )
                    return result

                engine_used = "yt-dlp"
                if self.config.audio_only:
                    summary, files = self._download_audio_with_ytdlp(
                        url=target.clean_url,
                        shortcode=shortcode,
                        username_hint=target.username,
                    )
                    engine_used = "yt-dlp-audio"
                else:
                    # Tier-2 fallback: public /embed/captioned/ (rescues photos, carousels & reels)
                    try:
                        self.console.print(
                            f"[cyan]  Trying Tier-2 public embed parser for {shortcode}...[/cyan]"
                        )
                        summary, files = self._download_via_embed(
                            url=target.clean_url,
                            shortcode=shortcode,
                            username_hint=target.username,
                        )
                        engine_used = "embed"
                    except Exception as embed_exc:
                        self.console.print(
                            f"[yellow]  Embed parser snag ({embed_exc}). Trying Tier-3 yt-dlp...[/yellow]"
                        )
                        try:
                            summary, files = self._download_with_ytdlp(
                                url=target.clean_url,
                                shortcode=shortcode,
                                username_hint=target.username,
                                content_category="reels" if target.media_hint == "reel" else "videos",
                            )
                            engine_used = "yt-dlp"
                        except Exception as ytdlp_exc:
                            if _is_login_wall_error(ytdlp_exc):
                                raise PermissionError(
                                    "Instagram blocked anonymous access with a login wall across "
                                    "instaloader, embed, and yt-dlp. Retry with a dedicated burner "
                                    "account via Paste sessionid Cookie or --cookies-from-browser firefox."
                                ) from ytdlp_exc
                            raise

                result.username = summary.username
                metadata_items = self._load_existing_metadata(summary.username)
                rel_paths = [
                    f.resolve().relative_to(self.config.downloads_dir.resolve()).as_posix()
                    for f in files
                ]
                self.db.mark_downloaded(
                    shortcode=summary.shortcode,
                    username=summary.username,
                    content_type=summary.content_category,
                    media_url=summary.url,
                    file_paths=rel_paths,
                    likes=summary.likes,
                    views=summary.views,
                    comments=summary.comments,
                    caption=summary.caption,
                    posted_at=summary.posted_at.isoformat(timespec="seconds"),
                    engine=engine_used,
                )
                metadata_items[summary.shortcode] = summary.to_metadata_dict(rel_paths, engine_used)
                result.downloaded = 1
                self.console.print(
                    f"[green]Saved via {engine_used}:[/green] {', '.join(f.name for f in files)}"
                )

            if metadata_items and not self.config.dry_run:
                result.metadata_path = self._save_metadata(result.username, metadata_items)
                run_post_processing(result.username, self.config, console=self.console)

            self.db.finish_run(
                run_id,
                status="completed",
                items_downloaded=result.downloaded,
                items_skipped=result.skipped,
                username=result.username,
            )
            return result

        except RateLimitExceededError as exc:
            result.rate_limited = True
            result.resume_message = (
                f"{exc} Suggested resume time: "
                f"{exc.suggested_resume_at.strftime('%Y-%m-%d %H:%M:%S')}."
            )
            if metadata_items and not self.config.dry_run:
                result.metadata_path = self._save_metadata(result.username, metadata_items)
            self.db.finish_run(
                run_id,
                status="rate_limited",
                items_downloaded=result.downloaded,
                items_skipped=result.skipped,
                username=result.username,
            )
            return result

        except Exception as exc:
            self.db.record_failure(
                target=target.clean_url,
                shortcode=shortcode,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            result.failed += 1
            self.db.finish_run(
                run_id,
                status="failed",
                items_downloaded=result.downloaded,
                items_skipped=result.skipped,
                username=result.username,
            )
            raise

    # ------------------------------------------------------------------
    # Profile URL Flow (DP, Full, Latest X, Top X Two-Phase)
    # ------------------------------------------------------------------
    def _fetch_profile(self, username: str) -> instaloader.Profile:
        while True:
            try:
                profile = instaloader.Profile.from_username(self.loader.context, username)
                self.rate_limiter.reset_backoff()
                return profile
            except ProfileNotExistsException as exc:
                raise ValueError(f"Profile '@{username}' does not exist.") from exc
            except PrivateProfileNotFollowedException as exc:
                raise PrivateAccountError(
                    username,
                    f"https://www.instagram.com/{username}/",
                    needs_session=not self.loader.context.is_logged_in,
                ) from exc
            except LoginRequiredException as exc:
                raise PermissionError(
                    f"Profile '@{username}' requires an authenticated session. "
                    "Use a dedicated burner session if needed."
                ) from exc
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self.rate_limiter.handle_rate_limit(str(exc))
                    continue
                if _is_login_wall_error(exc):
                    raise PermissionError(
                        f"Instagram presented a login wall for '@{username}'. "
                        "Wait a bit or import a dedicated burner session (see README.md)."
                    ) from exc
                raise

    def _run_profile(
        self,
        *,
        target: ParsedTarget,
        content_type: str,
        mode: str,
        count: int,
        sort_by: str,
    ) -> RunResult:
        username = target.username or ""
        run_id = self.db.start_run(
            target=target.clean_url,
            username=username,
            content_type=content_type,
            mode=mode,
        )
        result = RunResult(target=target.clean_url, username=username)
        self._cleanup_orphaned_temp_files(username)
        metadata_items = self._load_existing_metadata(username)
        profile_info: Dict[str, Any] = {}

        try:
            self._emit_progress(
                phase="Fetching Profile",
                current=0,
                total=None,
                downloaded=0,
                skipped=0,
                failed=0,
                detail=f"Loading @{username}...",
            )
            self.console.print(f"[cyan]Fetching profile @{username}...[/cyan]")
            profile = self._fetch_profile(username)

            profile_info = {
                "username": profile.username,
                "full_name": profile.full_name,
                "followers": profile.followers,
                "following": profile.followees,
                "mediacount": profile.mediacount,
                "is_private": profile.is_private,
                "biography": profile.biography,
            }

            mediacount_str = (
                f"{profile.mediacount:,}" if isinstance(profile.mediacount, int) else "?"
            )
            followers_str = (
                f"{profile.followers:,}" if isinstance(profile.followers, int) else "?"
            )
            self.console.print(
                f"[bold]@{profile.username}[/bold] ({profile.full_name or 'No Name'}) — "
                f"[cyan]{mediacount_str}[/cyan] posts | "
                f"[cyan]{followers_str}[/cyan] followers"
            )

            if profile.is_private:
                if not self.loader.context.is_logged_in:
                    raise PrivateAccountError(
                        profile.username, target.clean_url, needs_session=True
                    )
                if not profile.followed_by_viewer:
                    raise PrivateAccountError(
                        profile.username, target.clean_url, needs_session=False
                    )
                self.console.print(
                    f"[yellow]Visibility:[/yellow] PRIVATE (@{profile.username} — access granted via burner session)"
                )
            else:
                self.console.print(f"[green]Visibility:[/green] PUBLIC (@{profile.username})")

            # Download DP when requested explicitly or as part of 'all'
            if content_type in ("dp", "all"):
                dl_dp, sk_dp = self._download_profile_pic(profile, metadata_items)
                result.downloaded += dl_dp
                result.skipped += sk_dp
                if content_type == "dp":
                    if not self.config.dry_run:
                        result.metadata_path = self._save_metadata(
                            username, metadata_items, profile_info
                        )
                    self.db.finish_run(
                        run_id,
                        status="completed",
                        items_downloaded=result.downloaded,
                        items_skipped=result.skipped,
                    )
                    return result

            # Highlights or Stories (requires authenticated burner session)
            if content_type in ("highlights", "stories"):
                if not self.loader.context.is_logged_in:
                    raise PermissionError(
                        f"Downloading '{content_type}' requires an authenticated burner session. "
                        "Use 'Paste sessionid Cookie', '--cookies-from-browser firefox', or '--session-user <burner>'."
                    )
                if content_type == "highlights":
                    self._download_highlights(profile, metadata_items, profile_info, result)
                else:
                    self._download_stories(profile, metadata_items, profile_info, result)
                if not self.config.dry_run:
                    result.metadata_path = self._save_metadata(username, metadata_items, profile_info)
                    run_post_processing(username, self.config, console=self.console)
                self.db.finish_run(
                    run_id,
                    status="completed",
                    items_downloaded=result.downloaded,
                    items_skipped=result.skipped,
                )
                return result

            if content_type == "audio":
                self.config.audio_only = True

            # Dispatch selection mode
            if mode == "top":
                self._execute_top_x(
                    profile=profile,
                    content_type=content_type,
                    count=count,
                    sort_by=sort_by,
                    metadata_items=metadata_items,
                    result=result,
                )
            elif mode == "latest":
                self._execute_stream_mode(
                    profile=profile,
                    content_type=content_type,
                    max_matches=count,
                    metadata_items=metadata_items,
                    result=result,
                )
            else:
                self._execute_stream_mode(
                    profile=profile,
                    content_type=content_type,
                    max_matches=None,
                    metadata_items=metadata_items,
                    result=result,
                )

            if not self.config.dry_run:
                result.metadata_path = self._save_metadata(username, metadata_items, profile_info)
                run_post_processing(username, self.config, console=self.console)
            self.db.finish_run(
                run_id,
                status="completed",
                items_downloaded=result.downloaded,
                items_skipped=result.skipped,
            )
            return result

        except RateLimitExceededError as exc:
            result.rate_limited = True
            result.resume_message = (
                f"{exc}\nSuggested resume time: "
                f"{exc.suggested_resume_at.strftime('%Y-%m-%d %H:%M:%S')}.\n"
                "All completed shortcodes are saved in SQLite — re-run the same command to resume."
            )
            if not self.config.dry_run:
                result.metadata_path = self._save_metadata(username, metadata_items, profile_info)
            self.db.finish_run(
                run_id,
                status="rate_limited",
                items_downloaded=result.downloaded,
                items_skipped=result.skipped,
            )
            return result

        except KeyboardInterrupt:
            if not self.config.dry_run:
                result.metadata_path = self._save_metadata(username, metadata_items, profile_info)
            self.db.finish_run(
                run_id,
                status="interrupted",
                items_downloaded=result.downloaded,
                items_skipped=result.skipped,
            )
            raise

        except Exception:
            if not self.config.dry_run and metadata_items:
                result.metadata_path = self._save_metadata(username, metadata_items, profile_info)
            self.db.finish_run(
                run_id,
                status="failed",
                items_downloaded=result.downloaded,
                items_skipped=result.skipped,
            )
            raise

    def _download_story_items(
        self,
        *,
        items: List[Any],
        username: str,
        category: str,
        subdir_name: Optional[str],
        metadata_items: Dict[str, Any],
        profile_info: Dict[str, Any],
        result: RunResult,
    ) -> None:
        base_dir = self._target_dir(username, category)
        out_dir = (
            (base_dir / self._sanitize_path_segment(subdir_name, fallback="highlight")).resolve()
            if subdir_name
            else base_dir
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        first = True

        for idx, item in enumerate(items, start=1):
            self._check_cancelled()
            media_id = str(getattr(item, "mediaid", idx))
            key = f"{category}_{media_id}"
            if self._is_already_archived_on_disk(key):
                result.skipped += 1
                continue

            is_vid = bool(getattr(item, "is_video", False))
            media_url = getattr(item, "video_url", None) if is_vid else getattr(item, "url", None)
            if not media_url:
                continue

            posted_at = getattr(item, "date_utc", None) or datetime.now(timezone.utc)
            if posted_at.tzinfo is None:
                posted_at = posted_at.replace(tzinfo=timezone.utc)
            ext = "mp4" if is_vid else "jpg"
            fname = f"{posted_at.strftime('%Y-%m-%d')}_{media_id}.{ext}"
            dest = out_dir / fname

            if self.config.dry_run:
                self.console.print(f"[cyan][Dry Run][/cyan] Would download {category}: {fname}")
                continue

            if not first:
                self.rate_limiter.sleep_between_requests()
            first = False

            try:
                saved = self._download_stream(media_url, dest)
                rel = saved.resolve().relative_to(self.config.downloads_dir.resolve()).as_posix()
                self.db.mark_downloaded(
                    shortcode=key,
                    username=username,
                    content_type=category,
                    media_url=media_url,
                    file_paths=[rel],
                    caption=subdir_name or "",
                    posted_at=posted_at.isoformat(timespec="seconds"),
                    engine="instaloader",
                )
                metadata_items[key] = {
                    "shortcode": key,
                    "content_type": category,
                    "posted_at": posted_at.isoformat(timespec="seconds"),
                    "likes": 0,
                    "views": 0,
                    "comments": 0,
                    "caption": subdir_name or "",
                    "url": f"https://www.instagram.com/{username}/",
                    "files": [rel],
                    "engine": "instaloader",
                }
                self._save_metadata(username, metadata_items, profile_info)
                result.downloaded += 1
                self.console.print(f"[green]  Saved ({category}):[/green] {fname}")
                self.rate_limiter.record_download_and_maybe_cooldown()
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self.rate_limiter.handle_rate_limit(str(exc))
                    continue
                self.db.record_failure(
                    target=media_url,
                    shortcode=key,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
                result.failed += 1
                self.console.print(f"[red]  Failed {key}:[/red] {exc}")

    def _download_highlights(
        self,
        profile: instaloader.Profile,
        metadata_items: Dict[str, Any],
        profile_info: Dict[str, Any],
        result: RunResult,
    ) -> None:
        username = profile.username.lower()
        self.console.print(f"\n[bold cyan]Fetching Story Highlights for @{username}...[/bold cyan]")
        highlights = list(self.loader.get_highlights(profile))
        if not highlights:
            self.console.print("[yellow]No public highlights found on this profile.[/yellow]")
            return
        for h_idx, hl in enumerate(highlights, start=1):
            title = getattr(hl, "title", None) or f"highlight_{h_idx}"
            items = list(hl.get_items())
            self.console.print(
                f"[cyan]Highlight [{h_idx}/{len(highlights)}]:[/cyan] '{title}' ({len(items)} items)"
            )
            self._emit_progress(
                phase="Downloading Highlights",
                current=h_idx - 1,
                total=len(highlights),
                downloaded=result.downloaded,
                skipped=result.skipped,
                failed=result.failed,
                detail=f"Highlight '{title}' ({len(items)} items)",
            )
            self._download_story_items(
                items=items,
                username=username,
                category="highlights",
                subdir_name=title,
                metadata_items=metadata_items,
                profile_info=profile_info,
                result=result,
            )

    def _download_stories(
        self,
        profile: instaloader.Profile,
        metadata_items: Dict[str, Any],
        profile_info: Dict[str, Any],
        result: RunResult,
    ) -> None:
        username = profile.username.lower()
        self.console.print(f"\n[bold cyan]Fetching active Stories for @{username}...[/bold cyan]")
        stories = list(self.loader.get_stories(userids=[profile.userid]))
        all_items: List[Any] = []
        for story in stories:
            all_items.extend(list(story.get_items()))
        if not all_items:
            self.console.print("[yellow]No active stories currently available.[/yellow]")
            return
        self._emit_progress(
            phase="Downloading Stories",
            current=0,
            total=len(all_items),
            downloaded=result.downloaded,
            skipped=result.skipped,
            failed=result.failed,
            detail=f"{len(all_items)} active story item(s)",
        )
        self._download_story_items(
            items=all_items,
            username=username,
            category="stories",
            subdir_name=None,
            metadata_items=metadata_items,
            profile_info=profile_info,
            result=result,
        )

    def _emit_progress(self, **fields: Any) -> None:
        """Push a live status snapshot to the TUI progress bar/status strip if configured."""
        cb = self.config.progress_callback
        if callable(cb):
            try:
                cb(fields)
            except Exception:
                pass

    def _check_cancelled(self) -> None:
        ev = self.config.cancel_event
        if ev is not None and getattr(ev, "is_set", lambda: False)():
            raise KeyboardInterrupt("Cancelled by user")

    def _execute_stream_mode(
        self,
        *,
        profile: instaloader.Profile,
        content_type: str,
        max_matches: Optional[int],
        metadata_items: Dict[str, Any],
        result: RunResult,
    ) -> None:
        """Full Profile or Latest-X mode (stops immediately once `max_matches` are hit)."""
        matched = 0
        scanned = 0
        transient_errors = 0
        first_download = True
        posts_iter = profile.get_posts()

        label = (
            f"Fetching latest {max_matches} '{content_type}' items..."
            if max_matches is not None
            else f"Archiving all '{content_type}' items..."
        )
        self.console.print(f"\n[bold cyan]{label}[/bold cyan]")

        target_total = max_matches if max_matches is not None else (
            profile.mediacount if isinstance(profile.mediacount, int) and profile.mediacount > 0 else None
        )
        self._emit_progress(
            phase="Downloading",
            current=0,
            total=target_total,
            downloaded=result.downloaded,
            skipped=result.skipped,
            failed=result.failed,
            detail=label,
        )

        while True:
            self._check_cancelled()
            try:
                post = next(posts_iter)
                self.rate_limiter.reset_backoff()
                transient_errors = 0
            except StopIteration:
                break
            except Exception as exc:
                if _is_rate_limit_error(exc):
                    self.rate_limiter.handle_rate_limit(str(exc))
                    continue
                if _is_login_wall_error(exc):
                    raise RateLimitExceededError(
                        "Instagram redirected anonymous pagination to the login page. "
                        "All completed items are saved in SQLite — resume later or pass a "
                        "burner session (--cookies-from-browser firefox / --session-user <burner>)."
                    ) from exc
                if _is_transient_network_error(exc) and transient_errors < 3:
                    transient_errors += 1
                    wait_s = 3 * (2 ** (transient_errors - 1))
                    self.console.print(
                        f"[yellow]  Network hiccup while paginating ({exc}). Retrying in {wait_s}s...[/yellow]"
                    )
                    time.sleep(wait_s)
                    continue
                raise

            scanned += 1
            summary = self._build_post_summary(post)
            in_range, is_older = self._in_date_range(summary.posted_at)
            if is_older and scanned > 3:
                self.console.print(
                    f"[cyan]Reached posts older than --since date ({summary.posted_at.strftime('%Y-%m-%d')}). Stopping scan.[/cyan]"
                )
                break
            if not in_range or not self._matches_filter(summary, content_type):
                if scanned % 5 == 0:
                    self.console.print(
                        f"[dim]  Scanned {scanned} posts ({matched} matching '{content_type}')...[/dim]"
                    )
                    self._emit_progress(
                        phase="Scanning",
                        current=matched,
                        total=target_total,
                        downloaded=result.downloaded,
                        skipped=result.skipped,
                        failed=result.failed,
                        detail=f"Scanned {scanned} posts ({matched} matching '{content_type}')",
                    )
                continue

            matched += 1
            progress_tag = f"[{matched}/{max_matches}]" if max_matches is not None else f"[#{matched}]"
            self.console.print(
                f"[bold]{progress_tag}[/bold] Processing {summary.shortcode}..."
            )
            self._emit_progress(
                phase="Downloading",
                current=matched - 1,
                total=target_total,
                downloaded=result.downloaded,
                skipped=result.skipped,
                failed=result.failed,
                detail=f"{progress_tag} Downloading {summary.shortcode}...",
            )
            downloaded, skipped = self._download_single_summary(
                summary, metadata_items, is_first_item=first_download
            )
            if downloaded:
                result.downloaded += 1
                first_download = False
            elif skipped:
                result.skipped += 1
            elif not self.config.dry_run:
                result.failed += 1

            self._emit_progress(
                phase="Downloading",
                current=matched,
                total=target_total,
                downloaded=result.downloaded,
                skipped=result.skipped,
                failed=result.failed,
                detail=f"Processed {progress_tag} ({summary.shortcode})",
            )

            if max_matches is not None and matched >= max_matches:
                self.console.print(
                    f"[cyan]Reached Latest-{max_matches} target. Stopping scan immediately.[/cyan]"
                )
                break

    def _execute_top_x(
        self,
        *,
        profile: instaloader.Profile,
        content_type: str,
        count: int,
        sort_by: str,
        metadata_items: Dict[str, Any],
        result: RunResult,
    ) -> None:
        """
        Two-phase Top-X mode:
        - Phase 1 (Metadata Scan): Inspect up to `config.max_scan_limit` posts without
          downloading media files.
        - Phase 2 (Rank & Download): Sort matching posts by `likes` or `views` and
          download media ONLY for the top `count` items.
        """
        if profile.mediacount == 0:
            self.console.print(f"[yellow]@{profile.username} has 0 posts to scan.[/yellow]")
            return

        scan_limit = min(self.config.max_scan_limit, profile.mediacount or self.config.max_scan_limit)
        candidates: List[PostSummary] = []
        scanned = 0
        posts_iter = profile.get_posts()

        self.console.print(
            f"\n[bold cyan]Phase 1/2 — Metadata Scan:[/bold cyan] "
            f"Scanning up to {scan_limit} posts (no media downloaded yet)..."
        )
        self._emit_progress(
            phase="Phase 1/2: Metadata Scan",
            current=0,
            total=scan_limit,
            downloaded=result.downloaded,
            skipped=result.skipped,
            failed=result.failed,
            detail=f"Scanning up to {scan_limit} posts...",
        )

        if self.config.headless_progress:
            while scanned < scan_limit:
                self._check_cancelled()
                try:
                    post = next(posts_iter)
                    self.rate_limiter.reset_backoff()
                except StopIteration:
                    break
                except Exception as exc:
                    if _is_rate_limit_error(exc):
                        self.rate_limiter.handle_rate_limit(str(exc))
                        continue
                    if _is_login_wall_error(exc):
                        self.console.print(
                            "[yellow]Login wall reached during scan; ranking posts collected so far.[/yellow]"
                        )
                        break
                    raise

                scanned += 1
                summary = self._build_post_summary(post)
                in_range, is_older = self._in_date_range(summary.posted_at)
                if is_older and scanned > 3:
                    self.console.print(
                        f"[cyan]Reached posts older than --since date during Phase 1 scan.[/cyan]"
                    )
                    break
                if in_range and self._matches_filter(summary, content_type):
                    candidates.append(summary)
                self._emit_progress(
                    phase="Phase 1/2: Metadata Scan",
                    current=scanned,
                    total=scan_limit,
                    downloaded=result.downloaded,
                    skipped=result.skipped,
                    failed=result.failed,
                    detail=f"Scanned {scanned}/{scan_limit} ({len(candidates)} matching '{content_type}')",
                )
                if scanned % 10 == 0 or scanned == scan_limit:
                    self.console.print(
                        f"[dim]  Scanned {scanned}/{scan_limit} posts "
                        f"({len(candidates)} matching '{content_type}')...[/dim]"
                    )
                self.rate_limiter.sleep_during_scan(scanned)
        else:
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(bar_width=30),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=self.console,
            ) as progress:
                scan_task = progress.add_task("Scanning metadata", total=scan_limit)

                while scanned < scan_limit:
                    self._check_cancelled()
                    try:
                        post = next(posts_iter)
                        self.rate_limiter.reset_backoff()
                    except StopIteration:
                        break
                    except Exception as exc:
                        if _is_rate_limit_error(exc):
                            # Stop outer Progress before RateLimiter opens a backoff Progress bar
                            progress.stop()
                            try:
                                self.rate_limiter.handle_rate_limit(str(exc))
                            finally:
                                progress.start()
                            continue
                        if _is_login_wall_error(exc):
                            self.console.print(
                                "[yellow]Login wall reached during scan; ranking posts collected so far.[/yellow]"
                            )
                            break
                        raise

                    scanned += 1
                    progress.advance(scan_task, 1)
                    summary = self._build_post_summary(post)
                    if self._matches_filter(summary, content_type):
                        candidates.append(summary)

                    self.rate_limiter.sleep_during_scan(scanned)

        if not candidates:
            self.console.print(
                f"[yellow]No items matching filter '{content_type}' found in the latest "
                f"{scanned} posts.[/yellow]"
            )
            return

        # Phase 2: Rank & Download
        sort_key = (
            (lambda s: (s.views, s.likes))
            if sort_by == "views"
            else (lambda s: (s.likes, s.views))
        )
        candidates.sort(key=sort_key, reverse=True)
        top_items = candidates[:count]

        table = Table(
            title=f"Phase 2/2 — Top {len(top_items)} '{content_type}' by {sort_by.upper()} "
            f"(from {len(candidates)} matching / {scanned} scanned)",
            show_lines=False,
        )
        table.add_column("#", justify="right", style="cyan", no_wrap=True)
        table.add_column("Date", style="dim", no_wrap=True)
        table.add_column("Shortcode", style="magenta", no_wrap=True)
        table.add_column("Type", style="green", no_wrap=True)
        table.add_column("Likes", justify="right", style="bold")
        table.add_column("Views", justify="right")
        table.add_column("Status", no_wrap=True)

        for rank, item in enumerate(top_items, start=1):
            status = (
                "[dim]Archived[/dim]"
                if self._is_already_archived_on_disk(item.shortcode, quiet=True)
                else "[yellow]Queued[/yellow]"
            )
            table.add_row(
                str(rank),
                item.posted_at.strftime("%Y-%m-%d"),
                item.shortcode,
                item.content_category,
                f"{item.likes:,}",
                f"{item.views:,}" if item.views else "-",
                status,
            )
        self.console.print(table)

        first_download = True
        self._emit_progress(
            phase="Phase 2/2: Downloading Top X",
            current=0,
            total=len(top_items),
            downloaded=result.downloaded,
            skipped=result.skipped,
            failed=result.failed,
            detail=f"Downloading Top {len(top_items)} items...",
        )
        for idx, summary in enumerate(top_items, start=1):
            self._check_cancelled()
            self.console.print(
                f"[bold][{idx}/{len(top_items)}][/bold] Processing {summary.shortcode}..."
            )
            self._emit_progress(
                phase="Phase 2/2: Downloading Top X",
                current=idx - 1,
                total=len(top_items),
                downloaded=result.downloaded,
                skipped=result.skipped,
                failed=result.failed,
                detail=f"[{idx}/{len(top_items)}] Downloading {summary.shortcode}...",
            )
            downloaded, skipped = self._download_single_summary(
                summary, metadata_items, is_first_item=first_download
            )
            if downloaded:
                result.downloaded += 1
                first_download = False
            elif skipped:
                result.skipped += 1
            elif not self.config.dry_run:
                result.failed += 1
            self._emit_progress(
                phase="Phase 2/2: Downloading Top X",
                current=idx,
                total=len(top_items),
                downloaded=result.downloaded,
                skipped=result.skipped,
                failed=result.failed,
                detail=f"Finished [{idx}/{len(top_items)}] ({summary.shortcode})",
            )
