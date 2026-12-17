"""
SQLite state manager for tracking downloaded shortcodes, failed URLs, and runs.

Enables seamless resume after interruptions, rate-limit cooldowns, or Ctrl+C.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DownloadDB:
    """Lightweight SQLite wrapper for archive state persistence."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()
        self._recover_interrupted_runs()

    def _recover_interrupted_runs(self) -> None:
        """Mark any leftover 'running' jobs from prior hard crashes as 'interrupted'."""
        with self._conn:
            self._conn.execute(
                """
                UPDATE profile_runs
                SET status = 'interrupted', finished_at = ?
                WHERE status = 'running'
                """,
                (_utc_now_iso(),),
            )

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS downloads (
                    shortcode     TEXT PRIMARY KEY,
                    username      TEXT NOT NULL,
                    content_type  TEXT NOT NULL,
                    media_url     TEXT NOT NULL,
                    file_paths    TEXT NOT NULL,
                    likes         INTEGER DEFAULT 0,
                    views         INTEGER DEFAULT 0,
                    comments      INTEGER DEFAULT 0,
                    caption       TEXT DEFAULT '',
                    posted_at     TEXT DEFAULT '',
                    engine        TEXT DEFAULT 'instaloader',
                    downloaded_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_downloads_username
                    ON downloads(username);

                CREATE TABLE IF NOT EXISTS failed_downloads (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    target        TEXT NOT NULL,
                    shortcode     TEXT DEFAULT '',
                    error_type    TEXT NOT NULL,
                    error_message TEXT NOT NULL,
                    retry_count   INTEGER DEFAULT 1,
                    failed_at     TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_failed_shortcode
                    ON failed_downloads(shortcode);

                CREATE TABLE IF NOT EXISTS profile_runs (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    target           TEXT NOT NULL,
                    username         TEXT DEFAULT '',
                    content_type     TEXT NOT NULL,
                    mode             TEXT NOT NULL,
                    status           TEXT NOT NULL,
                    items_downloaded INTEGER DEFAULT 0,
                    items_skipped    INTEGER DEFAULT 0,
                    started_at       TEXT NOT NULL,
                    finished_at      TEXT DEFAULT ''
                );
                """
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "DownloadDB":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Download Tracking
    # ------------------------------------------------------------------
    def is_downloaded(self, shortcode: str) -> bool:
        """Return True if the shortcode has already been recorded as downloaded."""
        cur = self._conn.execute(
            "SELECT 1 FROM downloads WHERE shortcode = ? LIMIT 1",
            (shortcode,),
        )
        return cur.fetchone() is not None

    def get_downloaded_files(self, shortcode: str) -> Optional[List[str]]:
        """Return stored relative file paths for a shortcode, or None if not archived."""
        cur = self._conn.execute(
            "SELECT file_paths FROM downloads WHERE shortcode = ? LIMIT 1",
            (shortcode,),
        )
        row = cur.fetchone()
        if not row:
            return None
        try:
            paths = json.loads(row["file_paths"])
            return paths if isinstance(paths, list) else []
        except Exception:
            return []

    def remove_downloaded(self, shortcode: str) -> None:
        """Delete a stale shortcode record (e.g., when its local file was deleted)."""
        with self._conn:
            self._conn.execute("DELETE FROM downloads WHERE shortcode = ?", (shortcode,))

    def prune_missing_files(self, downloads_dir: Path) -> int:
        """
        Reconcile SQLite registry against disk: remove any shortcode whose recorded
        file(s) no longer exist or are empty, so deleted items can be re-downloaded
        and stats stay accurate. Returns number of pruned entries.
        """
        root = Path(downloads_dir).resolve()
        cur = self._conn.execute("SELECT shortcode, file_paths FROM downloads")
        stale: List[str] = []
        for row in cur.fetchall():
            try:
                paths = json.loads(row["file_paths"])
            except Exception:
                paths = []
            if not paths or not isinstance(paths, list):
                stale.append(row["shortcode"])
                continue
            all_present = True
            for rel in paths:
                # Handle both POSIX and Windows-style stored relative paths
                candidate = root / Path(str(rel).replace("\\", "/"))
                if not candidate.exists() or candidate.stat().st_size <= 0:
                    all_present = False
                    break
            if not all_present:
                stale.append(row["shortcode"])

        if stale:
            with self._conn:
                self._conn.executemany(
                    "DELETE FROM downloads WHERE shortcode = ?",
                    [(code,) for code in stale],
                )
        return len(stale)

    def mark_downloaded(
        self,
        *,
        shortcode: str,
        username: str,
        content_type: str,
        media_url: str,
        file_paths: List[str],
        likes: int = 0,
        views: int = 0,
        comments: int = 0,
        caption: str = "",
        posted_at: str = "",
        engine: str = "instaloader",
    ) -> None:
        """Record a successfully downloaded media item and clear prior failures."""
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO downloads (
                    shortcode, username, content_type, media_url, file_paths,
                    likes, views, comments, caption, posted_at, engine, downloaded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shortcode) DO UPDATE SET
                    file_paths    = excluded.file_paths,
                    likes         = excluded.likes,
                    views         = excluded.views,
                    comments      = excluded.comments,
                    caption       = excluded.caption,
                    engine        = excluded.engine,
                    downloaded_at = excluded.downloaded_at
                """,
                (
                    shortcode,
                    username,
                    content_type,
                    media_url,
                    json.dumps(file_paths),
                    int(likes or 0),
                    int(views or 0),
                    int(comments or 0),
                    caption or "",
                    posted_at or "",
                    engine,
                    _utc_now_iso(),
                ),
            )
            self._conn.execute(
                "DELETE FROM failed_downloads WHERE shortcode = ?",
                (shortcode,),
            )

    def get_downloaded_count(self, username: Optional[str] = None) -> int:
        if username:
            cur = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM downloads WHERE username = ?",
                (username,),
            )
        else:
            cur = self._conn.execute("SELECT COUNT(*) AS cnt FROM downloads")
        row = cur.fetchone()
        return int(row["cnt"]) if row else 0

    def get_summary_by_profile(self) -> List[Dict[str, Any]]:
        cur = self._conn.execute(
            """
            SELECT
                username,
                COUNT(*) AS total_items,
                MAX(downloaded_at) AS last_downloaded_at
            FROM downloads
            GROUP BY username
            ORDER BY last_downloaded_at DESC
            """
        )
        return [dict(row) for row in cur.fetchall()]

    # ------------------------------------------------------------------
    # Failure Tracking
    # ------------------------------------------------------------------
    def record_failure(
        self,
        *,
        target: str,
        shortcode: str,
        error_type: str,
        error_message: str,
    ) -> None:
        """Log a failed download attempt (increments retry_count if shortcode exists)."""
        now = _utc_now_iso()
        with self._conn:
            if shortcode:
                existing = self._conn.execute(
                    "SELECT id, retry_count FROM failed_downloads WHERE shortcode = ? LIMIT 1",
                    (shortcode,),
                ).fetchone()
                if existing:
                    self._conn.execute(
                        """
                        UPDATE failed_downloads
                        SET error_type = ?, error_message = ?,
                            retry_count = ?, failed_at = ?
                        WHERE id = ?
                        """,
                        (
                            error_type,
                            error_message[:1000],
                            int(existing["retry_count"]) + 1,
                            now,
                            existing["id"],
                        ),
                    )
                    return

            self._conn.execute(
                """
                INSERT INTO failed_downloads (
                    target, shortcode, error_type, error_message, retry_count, failed_at
                )
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (target, shortcode or "", error_type, error_message[:1000], now),
            )

    def get_recent_failures(self, limit: int = 20) -> List[Dict[str, Any]]:
        cur = self._conn.execute(
            """
            SELECT target, shortcode, error_type, error_message, retry_count, failed_at
            FROM failed_downloads
            ORDER BY failed_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(row) for row in cur.fetchall()]

    # ------------------------------------------------------------------
    # Run Audit History
    # ------------------------------------------------------------------
    def start_run(
        self,
        *,
        target: str,
        username: str,
        content_type: str,
        mode: str,
    ) -> int:
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO profile_runs (
                    target, username, content_type, mode, status, started_at
                )
                VALUES (?, ?, ?, ?, 'running', ?)
                """,
                (target, username, content_type, mode, _utc_now_iso()),
            )
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        items_downloaded: int,
        items_skipped: int,
        username: Optional[str] = None,
    ) -> None:
        with self._conn:
            if username:
                self._conn.execute(
                    """
                    UPDATE profile_runs
                    SET status = ?, items_downloaded = ?, items_skipped = ?,
                        username = ?, finished_at = ?
                    WHERE id = ?
                    """,
                    (
                        status,
                        items_downloaded,
                        items_skipped,
                        username,
                        _utc_now_iso(),
                        run_id,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE profile_runs
                    SET status = ?, items_downloaded = ?, items_skipped = ?,
                        finished_at = ?
                    WHERE id = ?
                    """,
                    (status, items_downloaded, items_skipped, _utc_now_iso(), run_id),
                )
