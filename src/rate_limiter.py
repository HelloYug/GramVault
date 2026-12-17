"""
Human-like pacing, batch cooldowns, and exponential backoff rate-limit handler.
"""

from __future__ import annotations

import random
import time
from datetime import datetime, timedelta
from typing import Optional, Tuple

from rich.console import Console
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeRemainingColumn

from src.config import AppConfig, DEFAULT_EXIT_COOLDOWN_MINUTES


class RateLimitExceededError(Exception):
    """Raised when rate-limit strategy is 'exit' or backoff retries are exhausted."""

    def __init__(self, message: str, retry_after_minutes: int = DEFAULT_EXIT_COOLDOWN_MINUTES) -> None:
        super().__init__(message)
        self.retry_after_minutes = retry_after_minutes
        self.suggested_resume_at = datetime.now() + timedelta(minutes=retry_after_minutes)


class RateLimiter:
    """Controls request jitter, batch cooldowns, and HTTP 429 exponential backoff."""

    def __init__(self, config: AppConfig, console: Optional[Console] = None) -> None:
        self.config = config
        self.console = console or Console()
        self.items_since_cooldown: int = 0
        self.consecutive_rate_limits: int = 0
        self.total_sleeps_seconds: float = 0.0

    @property
    def active_delay_range(self) -> Tuple[float, float]:
        if self.config.is_authenticated:
            return self.config.auth_delay_range
        return self.config.anon_delay_range

    def _is_cancelled(self) -> bool:
        ev = self.config.cancel_event
        return bool(ev is not None and getattr(ev, "is_set", lambda: False)())

    def _emit_status(
        self,
        phase: str,
        detail: str,
        *,
        sleep_elapsed: int | None = None,
        sleep_total: int | None = None,
    ) -> None:
        cb = self.config.progress_callback
        if callable(cb):
            payload = {"phase": phase, "detail": detail}
            if sleep_total is not None and sleep_elapsed is not None:
                payload["sleep_elapsed"] = sleep_elapsed
                payload["sleep_total"] = sleep_total
            else:
                payload["sleep_elapsed"] = None
                payload["sleep_total"] = None
            try:
                cb(payload)
            except Exception:
                pass

    def _sleep_with_countdown(self, seconds: float, label: str, show_bar: bool = False) -> None:
        """Sleep for `seconds`, optionally displaying a rich countdown bar."""
        if seconds <= 0:
            return

        self.total_sleeps_seconds += seconds
        total_int = max(1, int(round(seconds)))

        if self.config.headless_progress or not show_bar or seconds < 10:
            remaining = seconds
            last_reported = -1
            while remaining > 0:
                if self._is_cancelled():
                    raise KeyboardInterrupt("Cancelled by user")
                rem_int = max(0, int(remaining + 0.99))
                elapsed_int = max(0, min(total_int, total_int - rem_int))
                if rem_int != last_reported:
                    last_reported = rem_int
                    self._emit_status(
                        label,
                        f"{elapsed_int}s / {total_int}s elapsed ({rem_int}s left)",
                        sleep_elapsed=elapsed_int,
                        sleep_total=total_int,
                    )
                chunk = min(0.5, remaining)
                time.sleep(chunk)
                remaining -= chunk
            self._emit_status("Downloading", "Resuming...", sleep_elapsed=None, sleep_total=None)
            if seconds >= 15:
                self.console.print(f"[dim]  {label} complete — resuming...[/dim]")
            return

        steps = max(1, int(seconds))
        with Progress(
            SpinnerColumn(),
            TextColumn(f"[yellow]{label}[/yellow]"),
            BarColumn(bar_width=28),
            TimeRemainingColumn(),
            console=self.console,
            transient=True,
        ) as progress:
            task_id = progress.add_task(label, total=steps)
            remaining = seconds
            while remaining > 0:
                if self._is_cancelled():
                    raise KeyboardInterrupt("Cancelled by user")
                chunk = min(1.0, remaining)
                time.sleep(chunk)
                remaining -= chunk
                progress.advance(task_id, chunk)

    def sleep_between_requests(self) -> float:
        """Apply randomized human-like jitter between media requests."""
        low, high = self.active_delay_range
        delay = random.uniform(low, high)
        mode_tag = "auth" if self.config.is_authenticated else "anon"
        self.console.print(
            f"[dim]  Pacing ({mode_tag}): sleeping {delay:.1f}s before next request...[/dim]"
        )
        self._sleep_with_countdown(delay, label="Pacing delay", show_bar=delay >= 15)
        return delay

    def sleep_during_scan(self, scanned_count: int) -> None:
        """Insert a gentle pause every N scanned posts during Phase 1 metadata scan."""
        if scanned_count > 0 and scanned_count % self.config.scan_items_per_pause == 0:
            low, high = self.config.scan_page_delay_range
            delay = random.uniform(low, high)
            self._sleep_with_countdown(delay, label="Scan pacing", show_bar=False)

    def record_download_and_maybe_cooldown(self) -> bool:
        """
        Increment the batch counter. After every `BATCH_SIZE` downloads,
        trigger a randomized batch cooldown (default 60-120s).
        Returns True if a batch cooldown occurred.
        """
        self.items_since_cooldown += 1
        if self.items_since_cooldown >= self.config.batch_size:
            self.items_since_cooldown = 0
            low, high = self.config.batch_cooldown_range
            cooldown = random.uniform(low, high)
            self.console.print(
                f"\n[bold yellow]Batch Cooldown:[/bold yellow] Downloaded "
                f"{self.config.batch_size} items. Pausing for [bold]{cooldown:.0f}s[/bold] "
                f"to stay under Instagram's radar..."
            )
            self._sleep_with_countdown(
                cooldown,
                label=f"Batch cooldown ({cooldown:.0f}s)",
                show_bar=True,
            )
            return True
        return False

    def reset_backoff(self) -> None:
        """Reset consecutive rate-limit counter after a successful request."""
        self.consecutive_rate_limits = 0

    def handle_rate_limit(self, reason: str) -> bool:
        """
        Handle HTTP 429 / TooManyRequests / rate-limit responses.

        - If `rate_limit_strategy == 'exit'`, immediately raises `RateLimitExceededError`
          so the caller saves progress to SQLite & metadata.json and exits cleanly.
        - If `rate_limit_strategy == 'backoff'`, sleeps according to
          `BACKOFF_SCHEDULE_SECONDS` (5m -> 15m -> 30m) and returns True to retry.
          If the schedule is exhausted, raises `RateLimitExceededError`.
        """
        if self.config.rate_limit_strategy == "exit":
            raise RateLimitExceededError(
                f"Rate limit encountered ({reason}). Saving state and exiting cleanly.",
                retry_after_minutes=DEFAULT_EXIT_COOLDOWN_MINUTES,
            )

        schedule = self.config.backoff_schedule
        if self.consecutive_rate_limits >= len(schedule):
            raise RateLimitExceededError(
                f"Rate limit persisted after {len(schedule)} backoff attempts ({reason}).",
                retry_after_minutes=30,
            )

        wait_seconds = schedule[self.consecutive_rate_limits]
        self.consecutive_rate_limits += 1
        attempt = self.consecutive_rate_limits
        wait_minutes = wait_seconds // 60

        self.console.print(
            f"\n[bold red]Rate Limit Hit (Attempt {attempt}/{len(schedule)}):[/bold red] {reason}\n"
            f"[yellow]Backing off for {wait_minutes} minute(s) before retrying...[/yellow]"
        )
        self._sleep_with_countdown(
            float(wait_seconds),
            label=f"Exponential backoff ({wait_minutes}m)",
            show_bar=True,
        )
        return True
