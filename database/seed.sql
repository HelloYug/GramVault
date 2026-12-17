-- ============================================================================
-- Instagram Media Archiver (instadown) - Idempotent Development Seed (DML ONLY)
-- ============================================================================
-- Safe to run repeatedly against a scratch/test SQLite database.
-- Do NOT run against a live personal archive_state.db unless testing.
-- ============================================================================

INSERT OR IGNORE INTO downloads (
    shortcode,
    username,
    content_type,
    media_url,
    file_paths,
    likes,
    views,
    comments,
    caption,
    posted_at,
    engine,
    downloaded_at
) VALUES (
    'SAMPLE001',
    'sample_creator',
    'reels',
    'https://www.instagram.com/reel/SAMPLE001/',
    '["sample_creator/reels/2026-12-01_SAMPLE001_12500likes.mp4"]',
    12500,
    240000,
    185,
    'Sample archived reel caption #design #webdev',
    '2026-12-01T10:00:00+00:00',
    'instaloader',
    '2026-12-16T18:00:00+00:00'
);

INSERT OR IGNORE INTO profile_runs (
    id,
    target,
    username,
    content_type,
    mode,
    status,
    items_downloaded,
    items_skipped,
    started_at,
    finished_at
) VALUES (
    1,
    'https://www.instagram.com/sample_creator/',
    'sample_creator',
    'reels',
    'top',
    'completed',
    1,
    0,
    '2026-12-16T17:59:00+00:00',
    '2026-12-16T18:00:00+00:00'
);
