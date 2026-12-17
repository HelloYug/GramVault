-- ============================================================================
-- Instagram Media Archiver (instadown) - SQLite Schema Baseline (DDL ONLY)
-- ============================================================================
-- Idempotent wipe-and-recreate DDL matching db.py (archive_state.db).
-- Contains ZERO data rows (see database/seed.sql for sample fixtures).
-- ============================================================================

PRAGMA foreign_keys = OFF;

DROP INDEX IF EXISTS idx_failed_shortcode;
DROP INDEX IF EXISTS idx_downloads_username;

DROP TABLE IF EXISTS profile_runs;
DROP TABLE IF EXISTS failed_downloads;
DROP TABLE IF EXISTS downloads;

PRAGMA foreign_keys = ON;

CREATE TABLE downloads (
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

CREATE INDEX idx_downloads_username
    ON downloads(username);

CREATE TABLE failed_downloads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    target        TEXT NOT NULL,
    shortcode     TEXT DEFAULT '',
    error_type    TEXT NOT NULL,
    error_message TEXT NOT NULL,
    retry_count   INTEGER DEFAULT 1,
    failed_at     TEXT NOT NULL
);

CREATE INDEX idx_failed_shortcode
    ON failed_downloads(shortcode);

CREATE TABLE profile_runs (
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
