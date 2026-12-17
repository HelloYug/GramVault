"""
Entry point for the Instagram Media Archiver & Downloader CLI.

Supports:
1. Direct CLI execution with flags (e.g., `python main.py --url <url> --type reels --mode top --count 10 --sort views`)
2. Interactive Rich menu when invoked with no arguments (`python main.py`)
"""

from __future__ import annotations

import argparse
import signal
import sys
from pathlib import Path
from typing import List, Optional

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table

from src.config import (
    AppConfig,
    CONTENT_TYPES,
    DEFAULT_CONTENT_TYPE,
    DEFAULT_COUNT,
    DEFAULT_MODE,
    DEFAULT_RATE_LIMIT_STRATEGY,
    DEFAULT_SORT_BY,
    MAX_SCAN_LIMIT,
    RATE_LIMIT_STRATEGIES,
    SELECTION_MODES,
    SORT_METRICS,
    SUPPORTED_BROWSERS,
)
from src.db import DownloadDB
from src.downloader import (
    InstaArchiver,
    PrivateAccountError,
    RunResult,
    TargetType,
    parse_date_filter,
    parse_input,
)
from src.exporter import run_post_processing

console = Console()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gramvault",
        description="GramVault — Local-only Instagram Media Archiver & Offline Creator Data Kit.",
    )
    parser.add_argument(
        "--url",
        "-u",
        type=str,
        help="Instagram Profile URL, @username, or direct Post/Reel/TV URL (comma-separated for batch).",
    )
    parser.add_argument(
        "--urls-file",
        type=Path,
        default=None,
        help="Optional text file with one URL/@username per line for sequential batch archiving.",
    )
    parser.add_argument(
        "--type",
        "-t",
        dest="content_type",
        choices=CONTENT_TYPES,
        default=DEFAULT_CONTENT_TYPE,
        help=f"Content type filter (default: {DEFAULT_CONTENT_TYPE}).",
    )
    parser.add_argument(
        "--mode",
        "-m",
        choices=SELECTION_MODES,
        default=DEFAULT_MODE,
        help=f"Selection mode for profile URLs (default: {DEFAULT_MODE}).",
    )
    parser.add_argument(
        "--count",
        "-c",
        type=int,
        default=DEFAULT_COUNT,
        help=f"Number of items for 'latest' or 'top' mode (default: {DEFAULT_COUNT}).",
    )
    parser.add_argument(
        "--sort",
        "-s",
        dest="sort_by",
        choices=SORT_METRICS,
        default=DEFAULT_SORT_BY,
        help=f"Engagement metric for 'top' mode (default: {DEFAULT_SORT_BY}).",
    )
    parser.add_argument(
        "--scan-limit",
        type=int,
        default=MAX_SCAN_LIMIT,
        help=f"Max posts to scan in Phase 1 of 'top' mode (default: {MAX_SCAN_LIMIT}).",
    )
    parser.add_argument(
        "--on-rate-limit",
        choices=RATE_LIMIT_STRATEGIES,
        default=DEFAULT_RATE_LIMIT_STRATEGY,
        help="Behavior on HTTP 429: 'exit' cleanly with resume info, or 'backoff' (5m->15m->30m).",
    )
    parser.add_argument(
        "--session-user",
        type=str,
        default=None,
        help="Optional burner username whose saved session file exists in ./sessions/.",
    )
    parser.add_argument(
        "--session-file",
        type=Path,
        default=None,
        help="Optional explicit path to a saved instaloader session file.",
    )
    parser.add_argument(
        "--cookies-from-browser",
        choices=SUPPORTED_BROWSERS,
        default=None,
        help="Optional browser to import burner Instagram cookies from (e.g., firefox, chrome).",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Only archive posts on or after YYYY-MM-DD (UTC).",
    )
    parser.add_argument(
        "--until",
        type=str,
        default=None,
        help="Only archive posts on or before YYYY-MM-DD (UTC).",
    )
    parser.add_argument(
        "--audio-only",
        action="store_true",
        help="Extract standalone audio (MP3 via FFmpeg or native m4a) instead of video.",
    )
    parser.add_argument(
        "--no-brief",
        action="store_true",
        help="Skip generating creator_brief.md after download.",
    )
    parser.add_argument(
        "--no-csv",
        action="store_true",
        help="Skip exporting metadata.csv after download.",
    )
    parser.add_argument(
        "--palette",
        action="store_true",
        help="Extract local brand_palette.json & brand_palette.css using Pillow.",
    )
    parser.add_argument(
        "--web-assets",
        action="store_true",
        help="Export optimized WebP images & Reel poster frames to web_assets/.",
    )
    parser.add_argument(
        "--transcribe",
        action="store_true",
        help="Transcribe top Reels locally offline using faster-whisper (if installed).",
    )
    parser.add_argument(
        "--transcribe-limit",
        type=int,
        default=10,
        help="Max number of Reels/videos to transcribe locally (default: 10).",
    )
    parser.add_argument(
        "--whisper-model",
        type=str,
        default="base",
        help="Local faster-whisper model size: tiny, base, small, medium (default: base).",
    )
    parser.add_argument(
        "--post-process",
        type=str,
        default=None,
        help="Run local offline exports (brief/CSV/palette/WebP/transcripts) on an already-archived @username.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Custom output root directory (default: ./downloads).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and display what would be downloaded without writing media files.",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Show local SQLite archive statistics and recent failures, then exit.",
    )
    parser.add_argument(
        "--classic",
        action="store_true",
        help="Use the classic text prompt wizard instead of the full-screen Terminal UI.",
    )
    return parser


def print_archive_stats(db: DownloadDB) -> None:
    profiles = db.get_summary_by_profile()
    total = db.get_downloaded_count()

    table = Table(title=f"Local Archive Summary ({total} total items)")
    table.add_column("Username", style="cyan")
    table.add_column("Archived Items", justify="right", style="green")
    table.add_column("Last Updated (UTC)", style="dim")

    if not profiles:
        console.print("[yellow]No items have been archived yet.[/yellow]")
    else:
        for row in profiles:
            table.add_row(
                f"@{row['username']}",
                str(row["total_items"]),
                str(row["last_downloaded_at"]),
            )
        console.print(table)

    failures = db.get_recent_failures(limit=10)
    if failures:
        fail_table = Table(title="Recent Failures (Last 10)")
        fail_table.add_column("Shortcode", style="magenta")
        fail_table.add_column("Error Type", style="red")
        fail_table.add_column("Retries", justify="right")
        fail_table.add_column("Message", max_width=60)
        for f in failures:
            fail_table.add_row(
                f["shortcode"] or "-",
                f["error_type"],
                str(f["retry_count"]),
                f["error_message"][:120],
            )
        console.print(fail_table)


def print_run_summary(result: RunResult) -> None:
    status_style = "yellow" if result.rate_limited else "green"
    status_text = "PAUSED (RATE LIMITED)" if result.rate_limited else "COMPLETED"

    lines = [
        f"[bold]Status:[/bold] [{status_style}]{status_text}[/{status_style}]",
        f"[bold]Profile / Bucket:[/bold] @{result.username}",
        f"[bold]Downloaded:[/bold] [green]{result.downloaded}[/green] | "
        f"[bold]Skipped (Cached):[/bold] [dim]{result.skipped}[/dim] | "
        f"[bold]Failed:[/bold] [red]{result.failed}[/red]",
    ]
    if result.metadata_path:
        lines.append(f"[bold]Metadata:[/bold] {result.metadata_path}")
    if result.resume_message:
        lines.append(f"\n[bold yellow]{result.resume_message}[/bold yellow]")

    console.print()
    console.print(Panel("\n".join(lines), title="Run Summary", border_style=status_style))


def run_interactive_wizard(db: DownloadDB) -> int:
    """Interactive Rich prompt menu when `main.py` is run with no arguments."""
    console.print(
        Panel.fit(
            "[bold cyan]Instagram Media Archiver & Downloader[/bold cyan]\n"
            "[dim]Local-only • Anonymous-first • SQLite Resume • Human-like Pacing[/dim]",
            border_style="cyan",
        )
    )

    action = Prompt.ask(
        "\nChoose an action",
        choices=["download", "stats", "quit"],
        default="download",
    )
    if action == "quit":
        return 0
    if action == "stats":
        print_archive_stats(db)
        return 0

    raw_url = Prompt.ask("\nEnter Instagram Profile URL, @username, or Post/Reel URL").strip()
    try:
        parsed = parse_input(raw_url)
    except ValueError as exc:
        console.print(f"[bold red]Invalid input:[/bold red] {exc}")
        return 1

    content_type = DEFAULT_CONTENT_TYPE
    mode = DEFAULT_MODE
    count = DEFAULT_COUNT
    sort_by = DEFAULT_SORT_BY
    scan_limit = MAX_SCAN_LIMIT

    if parsed.target_type == TargetType.PROFILE:
        content_type = Prompt.ask(
            "Content type to download",
            choices=list(CONTENT_TYPES),
            default="all",
        )
        if content_type != "dp":
            mode = Prompt.ask(
                "Selection mode",
                choices=list(SELECTION_MODES),
                default="latest",
            )
            if mode in ("latest", "top"):
                count = IntPrompt.ask(
                    f"How many items to download ({mode})",
                    default=10,
                )
            if mode == "top":
                sort_by = Prompt.ask(
                    "Rank Top items by",
                    choices=list(SORT_METRICS),
                    default="views" if content_type in ("reels", "videos") else "likes",
                )
                scan_limit = IntPrompt.ask(
                    "Max posts to scan in Phase 1 (protects against rate limits)",
                    default=MAX_SCAN_LIMIT,
                )

    auth_choice = Prompt.ask(
        "Session mode",
        choices=["anonymous", "session-file", "browser-cookies"],
        default="anonymous",
    )

    config = AppConfig(max_scan_limit=scan_limit)
    if auth_choice == "session-file":
        config.session_user = Prompt.ask("Burner account username (matching sessions/<user>.session)")
    elif auth_choice == "browser-cookies":
        config.cookies_from_browser = Prompt.ask(
            "Browser to import cookies from",
            choices=list(SUPPORTED_BROWSERS),
            default="firefox",
        )

    config.rate_limit_strategy = Prompt.ask(
        "On HTTP 429 rate limit",
        choices=list(RATE_LIMIT_STRATEGIES),
        default=DEFAULT_RATE_LIMIT_STRATEGY,
    )
    config.dry_run = Confirm.ask("Dry run (preview without downloading)?", default=False)

    archiver = InstaArchiver(config=config, db=db, console=console)
    result = archiver.run(
        raw_url,
        content_type=content_type,
        mode=mode,
        count=count,
        sort_by=sort_by,
    )
    print_run_summary(result)
    return 0


def _handle_sigterm(signum: int, frame: object) -> None:
    raise KeyboardInterrupt("Received SIGTERM")


def main(argv: Optional[List[str]] = None) -> int:
    if hasattr(signal, "SIGTERM"):
        try:
            signal.signal(signal.SIGTERM, _handle_sigterm)
        except (ValueError, OSError):
            pass

    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        since_dt = parse_date_filter(args.since, end_of_day=False)
        until_dt = parse_date_filter(args.until, end_of_day=True)
    except ValueError as exc:
        console.print(f"[bold red]Invalid date format (expected YYYY-MM-DD):[/bold red] {exc}")
        return 1

    config = AppConfig(
        max_scan_limit=args.scan_limit,
        rate_limit_strategy=args.on_rate_limit,
        session_user=args.session_user,
        session_file=args.session_file,
        cookies_from_browser=args.cookies_from_browser,
        since_date=since_dt,
        until_date=until_dt,
        audio_only=args.audio_only or args.content_type == "audio",
        generate_brief=not args.no_brief,
        export_csv=not args.no_csv,
        extract_palette=args.palette,
        optimize_web=args.web_assets,
        transcribe_reels=args.transcribe,
        transcribe_limit=max(1, args.transcribe_limit),
        whisper_model=args.whisper_model,
        dry_run=args.dry_run,
    )
    if args.output_dir:
        config.downloads_dir = args.output_dir
    config.ensure_directories()

    with DownloadDB(config.db_path) as db:
        try:
            if args.stats:
                pruned = db.prune_missing_files(config.downloads_dir)
                if pruned:
                    console.print(
                        f"[yellow]Reconciled SQLite registry: removed {pruned} deleted file record(s).[/yellow]"
                    )
                print_archive_stats(db)
                return 0

            if args.post_process:
                target_user = args.post_process.strip().lstrip("@").lower()
                console.print(f"[bold cyan]Running local offline exports for @{target_user}...[/bold cyan]")
                outputs = run_post_processing(target_user, config, console=console)
                generated = [k for k, v in outputs.items() if v is not None]
                console.print(
                    f"[bold green]Done.[/bold green] Generated: {', '.join(generated) or 'none'}"
                )
                return 0

            # Build target queue from --url and/or --urls-file
            targets: List[str] = []
            if args.url:
                targets.extend([t.strip() for t in args.url.split(",") if t.strip()])
            if args.urls_file:
                if not args.urls_file.exists():
                    console.print(f"[bold red]URLs file not found:[/bold red] {args.urls_file}")
                    return 1
                for line in args.urls_file.read_text(encoding="utf-8").splitlines():
                    cleaned = line.strip()
                    if cleaned and not cleaned.startswith("#"):
                        targets.append(cleaned)

            # Launch full-screen Terminal UI (TUI) when no targets are passed
            if not targets:
                if not args.classic:
                    try:
                        from src.tui import launch_tui

                        return launch_tui()
                    except ImportError:
                        console.print(
                            "[yellow]Textual is not installed — falling back to classic prompt wizard. "
                            "Install with 'pip install textual' for the full Terminal UI.[/yellow]\n"
                        )
                return run_interactive_wizard(db)

            if args.count < 1:
                console.print("[bold red]--count must be >= 1.[/bold red]")
                return 1

            archiver = InstaArchiver(config=config, db=db, console=console)
            exit_code = 0
            for idx, raw_target in enumerate(targets, start=1):
                if len(targets) > 1:
                    console.print(
                        f"\n[bold magenta]=== Batch Queue [{idx}/{len(targets)}]: {raw_target} ===[/bold magenta]"
                    )
                try:
                    result = archiver.run(
                        raw_target,
                        content_type=args.content_type,
                        mode=args.mode,
                        count=args.count,
                        sort_by=args.sort_by,
                    )
                except PrivateAccountError as exc:
                    if exc.needs_session and sys.stdin.isatty():
                        console.print(
                            Panel(
                                f"[bold yellow]@{exc.username} is a PRIVATE account.[/bold yellow]\n"
                                "Anonymous access is not allowed.",
                                title="Private Account Detected",
                                border_style="yellow",
                            )
                        )
                        if Confirm.ask(
                            "Provide a burner 'sessionid' cookie to continue? (No = deny & skip)",
                            default=False,
                        ):
                            cookie_val = Prompt.ask(
                                "Paste burner sessionid cookie", password=True
                            ).strip()
                            if cookie_val:
                                config.session_id_cookie = cookie_val
                                config.session_user = None
                                config.session_file = None
                                config.cookies_from_browser = None
                                archiver = InstaArchiver(config=config, db=db, console=console)
                                result = archiver.run(
                                    raw_target,
                                    content_type=args.content_type,
                                    mode=args.mode,
                                    count=args.count,
                                    sort_by=args.sort_by,
                                )
                            else:
                                console.print(
                                    f"[bold red]Service Denied:[/bold red] No session cookie provided for @{exc.username}."
                                )
                                exit_code = 1
                                continue
                        else:
                            console.print(
                                f"[bold red]Service Denied:[/bold red] Skipping private account @{exc.username}."
                            )
                            exit_code = 1
                            continue
                    else:
                        console.print(f"\n[bold red]Service Denied:[/bold red] {exc}")
                        exit_code = 1
                        continue
                print_run_summary(result)
                if result.rate_limited:
                    exit_code = 2
                    break
            return exit_code

        except KeyboardInterrupt:
            console.print(
                "\n[bold yellow]Interrupted by user (Ctrl+C).[/bold yellow] "
                "Progress is saved in SQLite — re-run the same command to resume seamlessly."
            )
            return 130
        except (ValueError, PermissionError, FileNotFoundError, RuntimeError) as exc:
            console.print(f"\n[bold red]Error:[/bold red] {exc}")
            return 1


if __name__ == "__main__":
    sys.exit(main())
