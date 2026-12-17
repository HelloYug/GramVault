"""
Interactive Terminal User Interface (TUI) for Instagram Media Archiver.

Built with Textual — full mouse & keyboard navigation, live URL auto-detection,
background worker downloads with real-time Rich logs, SQLite stats browser,
and runtime pacing controls.

Launch directly:
    python tui.py
or simply:
    python main.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from rich.panel import Panel
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    ProgressBar,
    RichLog,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
)

if __name__ == "__main__":
    _project_root = str(Path(__file__).resolve().parent.parent)
    if _project_root not in sys.path:
        sys.path.insert(0, _project_root)

from src.config import (
    ANON_DELAY_RANGE,
    AUTH_DELAY_RANGE,
    AppConfig,
    BATCH_COOLDOWN_RANGE,
    BATCH_SIZE,
    DB_PATH,
    DEFAULT_COUNT,
    DOWNLOADS_DIR,
    MAX_SCAN_LIMIT,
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


class PrivateAccountModal(ModalScreen[Optional[str]]):
    """Modal prompting the user to either deny or supply a burner sessionid cookie for a private account."""

    CSS = """
    PrivateAccountModal {
        align: center middle;
    }

    #private-dialog {
        width: 72;
        height: auto;
        border: round $warning;
        background: $surface;
        padding: 1 2;
    }

    #private-title {
        text-style: bold;
        color: $warning;
        margin-bottom: 1;
    }

    #private-desc {
        margin-bottom: 1;
    }

    #private-cookie-input {
        margin-bottom: 1;
    }

    #private-actions {
        height: auto;
        align: right middle;
    }

    #private-actions Button {
        margin-left: 1;
    }
    """

    def __init__(self, username: str) -> None:
        super().__init__()
        self._username = username

    def compose(self) -> ComposeResult:
        with Vertical(id="private-dialog"):
            yield Static(f"Private Account Detected: @{self._username}", id="private-title")
            yield Static(
                f"[bold]@{self._username}[/bold] is a [yellow]PRIVATE[/yellow] Instagram account.\n"
                "Anonymous access is not allowed.\n\n"
                "Choose [bold red]Deny / Cancel[/bold red] to stop, or paste a burner account's "
                "[bold]sessionid[/bold] cookie (from Chrome DevTools -> Application -> Cookies) "
                "that follows this account to authenticate and retry:",
                id="private-desc",
            )
            yield Input(
                placeholder="Paste burner sessionid cookie here...",
                password=True,
                id="private-cookie-input",
            )
            with Horizontal(id="private-actions"):
                yield Button("Deny / Cancel", variant="error", id="private-deny-btn")
                yield Button("Authenticate & Retry", variant="success", id="private-auth-btn")

    @on(Button.Pressed, "#private-deny-btn")
    def on_deny(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#private-auth-btn")
    def on_auth(self) -> None:
        val = self.query_one("#private-cookie-input", Input).value.strip()
        if not val:
            self.notify("Paste a sessionid cookie first, or click Deny / Cancel.", severity="error")
            return
        self.dismiss(val)


class TUIConsole:
    """Thread-safe Rich-compatible console proxy that streams into Textual's RichLog."""

    def __init__(self, app: "InstaArchiverTUI", log_widget: RichLog) -> None:
        self._app = app
        self._log = log_widget

    def print(self, *objects: Any, **kwargs: Any) -> None:
        if not objects:
            self._app.call_from_thread(self._log.write, "")
            return
        if len(objects) == 1:
            obj = objects[0]
            if isinstance(obj, str):
                self._app.call_from_thread(self._log.write, Text.from_markup(obj))
            else:
                self._app.call_from_thread(self._log.write, obj)
        else:
            joined = " ".join(str(o) for o in objects)
            self._app.call_from_thread(self._log.write, Text.from_markup(joined))


class InstaArchiverTUI(App):
    """Full-featured Terminal UI for the Instagram Media Archiver."""

    TITLE = "GramVault — Instagram Media Archiver"
    SUB_TITLE = "Local-Only • Anonymous-First • SQLite Resume • Offline Data Kit"

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+r", "refresh_stats", "Refresh Stats"),
        Binding("ctrl+l", "clear_log", "Clear Log"),
    ]

    CSS = """
    Screen {
        background: $surface;
    }

    #download-layout {
        height: 1fr;
        padding: 0 2 1 2;
    }

    .section-box {
        border: round $primary-darken-2;
        padding: 0 2 1 2;
        margin-bottom: 1;
        height: auto;
    }

    .section-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 0;
    }

    .form-row {
        height: auto;
        margin-bottom: 0;
        align: left middle;
    }

    .field {
        width: 1fr;
        margin-right: 2;
        height: auto;
    }

    .field-narrow {
        width: 22;
        margin-right: 2;
        height: auto;
    }

    .field-label {
        color: $text-muted;
        margin-bottom: 0;
    }

    #detect-badge {
        margin-top: 0;
        padding: 0 1;
        color: $text-muted;
    }

    #action-bar {
        height: auto;
        margin-bottom: 1;
        align: left middle;
    }

    #action-bar Button {
        margin-right: 2;
    }

    #status-indicator {
        margin-left: 1;
        padding: 1 1;
        color: $text;
    }

    #progress-strip {
        height: auto;
        margin-bottom: 1;
        padding: 0 1;
        align: left middle;
    }

    #job-progress {
        width: 1fr;
    }

    #progress-counts {
        width: auto;
        margin-left: 2;
        color: $text;
    }

    #activity-log {
        height: 16;
        min-height: 10;
        border: round $secondary;
        padding: 0 1;
        background: $panel;
    }

    #stats-layout, #settings-layout {
        padding: 1 2;
        height: 1fr;
    }

    #stats-banner {
        border: round $accent;
        padding: 1 2;
        margin-bottom: 1;
        height: auto;
    }

    .stats-table {
        height: 12;
        min-height: 8;
        margin-bottom: 1;
        border: round $primary-darken-2;
    }

    .switch-row {
        height: auto;
        align: left middle;
        padding-top: 1;
    }

    .switch-row Label {
        margin-left: 1;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self._cancel_event: Optional[threading.Event] = None
        self._is_running: bool = False
        self._progress_state: dict[str, Any] = {
            "phase": "Idle",
            "current": 0,
            "total": None,
            "downloaded": 0,
            "skipped": 0,
            "failed": 0,
            "detail": "",
        }

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)

        with TabbedContent(initial="tab-download"):
            # ----------------------------------------------------------
            # TAB 1: DOWNLOAD
            # ----------------------------------------------------------
            with TabPane("Download", id="tab-download"):
                with VerticalScroll(id="download-layout"):
                    # Target URL / Username (supports comma-separated batch queue)
                    with Container(classes="section-box"):
                        yield Static("1. Target Profile(s) or Media URL(s) — Comma-Separate for Batch Queue", classes="section-title")
                        yield Input(
                            placeholder="e.g. @natgeo  OR  @creator1, @creator2  OR  instagram.com/reel/C8xYz123/",
                            id="url-input",
                        )
                        yield Static(
                            "[dim]Enter 1 or more profile URLs, @usernames, or Post/Reel URLs separated by commas.[/dim]",
                            id="detect-badge",
                        )

                    # Profile Filters & Selection Mode
                    with Container(classes="section-box", id="profile-options-box"):
                        yield Static("2. Content Filter, Selection Mode & Date Range", classes="section-title")
                        with Horizontal(classes="form-row"):
                            with Vertical(classes="field"):
                                yield Label("Content Type", classes="field-label")
                                yield Select(
                                    [
                                        ("All (Everything)", "all"),
                                        ("Reels Only", "reels"),
                                        ("Videos (All Videos + Reels)", "videos"),
                                        ("Posts (Photos & Carousels)", "posts"),
                                        ("Profile Picture (DP)", "dp"),
                                        ("Audio Only (MP3 / M4A)", "audio"),
                                        ("Highlights (Burner Session)", "highlights"),
                                        ("Stories (Burner Session)", "stories"),
                                    ],
                                    value="all",
                                    allow_blank=False,
                                    id="content-type-select",
                                )
                            with Vertical(classes="field"):
                                yield Label("Selection Mode", classes="field-label")
                                yield Select(
                                    [
                                        ("Latest X (Early Stop)", "latest"),
                                        ("Top X (2-Phase Engagement)", "top"),
                                        ("Full Profile", "full"),
                                    ],
                                    value="latest",
                                    allow_blank=False,
                                    id="mode-select",
                                )
                            with Vertical(classes="field-narrow"):
                                yield Label("Count (X)", classes="field-label")
                                yield Input(value=str(DEFAULT_COUNT), id="count-input")

                        with Horizontal(classes="form-row"):
                            with Vertical(classes="field"):
                                yield Label("Top-X Sort Metric", classes="field-label")
                                yield Select(
                                    [("Likes", "likes"), ("Video Views", "views")],
                                    value="likes",
                                    allow_blank=False,
                                    id="sort-select",
                                )
                            with Vertical(classes="field-narrow"):
                                yield Label("Max Scan Limit", classes="field-label")
                                yield Input(value=str(MAX_SCAN_LIMIT), id="scan-limit-input")
                            with Vertical(classes="field-narrow"):
                                yield Label("Since (YYYY-MM-DD)", classes="field-label")
                                yield Input(placeholder="Optional", id="since-input")
                            with Vertical(classes="field-narrow"):
                                yield Label("Until (YYYY-MM-DD)", classes="field-label")
                                yield Input(placeholder="Optional", id="until-input")
                            with Vertical(classes="field"):
                                yield Label("On HTTP 429 Rate Limit", classes="field-label")
                                yield Select(
                                    [
                                        ("Save & Exit Cleanly (Recommended)", "exit"),
                                        ("Exponential Backoff (5m→15m→30m)", "backoff"),
                                    ],
                                    value="exit",
                                    allow_blank=False,
                                    id="ratelimit-select",
                                )

                    # Session & Safety
                    with Container(classes="section-box"):
                        yield Static("3. Session & Safety (Anonymous by Default)", classes="section-title")
                        with Horizontal(classes="form-row"):
                            with Vertical(classes="field"):
                                yield Label("Session Mode", classes="field-label")
                                yield Select(
                                    [
                                        ("Anonymous (Logged-Out / Safe)", "anonymous"),
                                        ("Paste sessionid Cookie (Chrome/Edge Easy)", "sessionid"),
                                        ("Browser Cookies (Firefox Recommended)", "browser"),
                                        ("Saved Session File (./sessions/)", "session"),
                                    ],
                                    value="anonymous",
                                    allow_blank=False,
                                    id="auth-select",
                                )
                            with Vertical(classes="field"):
                                yield Label("Browser (for Cookie Import)", classes="field-label")
                                yield Select(
                                    [(b.title(), b) for b in SUPPORTED_BROWSERS],
                                    value="firefox",
                                    allow_blank=False,
                                    id="browser-select",
                                )
                            with Vertical(classes="field"):
                                yield Label("Burner Username / sessionid Cookie", classes="field-label")
                                yield Input(
                                    placeholder="Burner username OR paste sessionid cookie",
                                    id="session-user-input",
                                )
                            with Horizontal(classes="switch-row"):
                                yield Switch(value=False, id="dry-run-switch")
                                yield Label("Dry Run")

                    # Local Offline Exports (Zero AI APIs)
                    with Container(classes="section-box"):
                        yield Static(
                            "4. Local Data Kit Exports (100% Offline • Ready to Feed Any AI Agent)",
                            classes="section-title",
                        )
                        with Horizontal(classes="form-row"):
                            with Horizontal(classes="switch-row"):
                                yield Switch(value=True, id="exp-brief-switch")
                                yield Label("Creator Brief (.md)")
                            with Horizontal(classes="switch-row"):
                                yield Switch(value=True, id="exp-csv-switch")
                                yield Label("CSV Table")
                            with Horizontal(classes="switch-row"):
                                yield Switch(value=False, id="exp-palette-switch")
                                yield Label("Brand Palette (.css)")
                            with Horizontal(classes="switch-row"):
                                yield Switch(value=False, id="exp-web-switch")
                                yield Label("WebP Assets")
                            with Horizontal(classes="switch-row"):
                                yield Switch(value=False, id="exp-whisper-switch")
                                yield Label("Whisper Transcripts")

                    # Action Buttons
                    with Horizontal(id="action-bar"):
                        yield Button("Start Download", variant="success", id="start-btn")
                        yield Button("Stop", variant="error", id="stop-btn", disabled=True)
                        yield Button("Clear Log", variant="default", id="clear-btn")
                        yield Static("Idle", id="status-indicator")

                    # Live Progress Bar & Counters
                    with Horizontal(id="progress-strip"):
                        yield ProgressBar(total=100, show_eta=False, id="job-progress")
                        yield Static(
                            "[dim]0/0  |  Saved: 0  •  Skipped: 0  •  Failed: 0[/dim]",
                            id="progress-counts",
                        )

                    # Live Activity Log
                    yield RichLog(id="activity-log", highlight=True, markup=True, wrap=True)

            # ----------------------------------------------------------
            # TAB 2: ARCHIVE & STATS
            # ----------------------------------------------------------
            with TabPane("Archive & Stats", id="tab-stats"):
                with VerticalScroll(id="stats-layout"):
                    yield Static("Loading archive stats...", id="stats-banner")
                    with Horizontal(classes="form-row"):
                        yield Button("Refresh Stats", variant="primary", id="refresh-stats-btn")
                        yield Button("Open Downloads Folder", variant="default", id="open-folder-btn")
                        yield Button(
                            "Run Local Exports on Selected Profile",
                            variant="success",
                            id="run-exports-btn",
                        )
                    yield Static("Archived Profiles", classes="section-title")
                    yield DataTable(id="profiles-table", classes="stats-table")
                    yield Static("Recent Failures (Last 20)", classes="section-title")
                    yield DataTable(id="failures-table", classes="stats-table")

            # ----------------------------------------------------------
            # TAB 3: SETTINGS
            # ----------------------------------------------------------
            with TabPane("Settings", id="tab-settings"):
                with VerticalScroll(id="settings-layout"):
                    with Container(classes="section-box"):
                        yield Static("Output & Anti-Ban Pacing Overrides", classes="section-title")
                        with Horizontal(classes="form-row"):
                            with Vertical(classes="field"):
                                yield Label("Downloads Directory", classes="field-label")
                                yield Input(value=str(DOWNLOADS_DIR), id="cfg-downloads-dir")
                        with Horizontal(classes="form-row"):
                            with Vertical(classes="field"):
                                yield Label("Anon Delay Min (s)", classes="field-label")
                                yield Input(value=str(ANON_DELAY_RANGE[0]), id="cfg-anon-min")
                            with Vertical(classes="field"):
                                yield Label("Anon Delay Max (s)", classes="field-label")
                                yield Input(value=str(ANON_DELAY_RANGE[1]), id="cfg-anon-max")
                            with Vertical(classes="field"):
                                yield Label("Auth Delay Min (s)", classes="field-label")
                                yield Input(value=str(AUTH_DELAY_RANGE[0]), id="cfg-auth-min")
                            with Vertical(classes="field"):
                                yield Label("Auth Delay Max (s)", classes="field-label")
                                yield Input(value=str(AUTH_DELAY_RANGE[1]), id="cfg-auth-max")
                        with Horizontal(classes="form-row"):
                            with Vertical(classes="field"):
                                yield Label("Batch Size (items)", classes="field-label")
                                yield Input(value=str(BATCH_SIZE), id="cfg-batch-size")
                            with Vertical(classes="field"):
                                yield Label("Batch Cooldown Min (s)", classes="field-label")
                                yield Input(value=str(BATCH_COOLDOWN_RANGE[0]), id="cfg-cd-min")
                            with Vertical(classes="field"):
                                yield Label("Batch Cooldown Max (s)", classes="field-label")
                                yield Input(value=str(BATCH_COOLDOWN_RANGE[1]), id="cfg-cd-max")
                        yield Button("Reset Defaults", variant="warning", id="reset-settings-btn")

        yield Footer()

    # ------------------------------------------------------------------
    # Lifecycle & Reactive UI Controls
    # ------------------------------------------------------------------
    def on_mount(self) -> None:
        profiles_table = self.query_one("#profiles-table", DataTable)
        profiles_table.add_columns("Username", "Archived Items", "Last Updated (UTC)")

        failures_table = self.query_one("#failures-table", DataTable)
        failures_table.add_columns("Shortcode", "Error Type", "Retries", "Message")

        self._sync_form_states()
        self.action_refresh_stats()

        log = self.query_one("#activity-log", RichLog)
        log.write(
            Panel.fit(
                "[bold cyan]Welcome to Instagram Media Archiver TUI[/bold cyan]\n"
                "Paste a Profile URL, @username, or Post/Reel URL above and click "
                "[bold green]Start Download[/bold green].\n"
                "[dim]Tip: Use Tab / Shift+Tab or your mouse to navigate. Press 'q' to quit.[/dim]",
                border_style="cyan",
            )
        )

    @staticmethod
    def _split_targets(raw_value: str) -> list[str]:
        return [part.strip() for part in raw_value.split(",") if part.strip()]

    def _sync_form_states(self) -> None:
        """Enable/disable dependent inputs based on URL type, mode, and auth choice."""
        raw_url = self.query_one("#url-input", Input).value.strip()
        targets = self._split_targets(raw_url)
        is_direct_media = False
        if len(targets) == 1:
            try:
                parsed = parse_input(targets[0])
                is_direct_media = parsed.target_type == TargetType.MEDIA
            except ValueError:
                pass

        content_type = str(self.query_one("#content-type-select", Select).value)
        mode = str(self.query_one("#mode-select", Select).value)
        auth_mode = str(self.query_one("#auth-select", Select).value)
        no_mode_types = ("dp", "highlights", "stories")

        self.query_one("#content-type-select", Select).disabled = is_direct_media
        self.query_one("#mode-select", Select).disabled = is_direct_media or content_type in no_mode_types
        self.query_one("#count-input", Input).disabled = (
            is_direct_media or content_type in no_mode_types or mode == "full"
        )
        self.query_one("#sort-select", Select).disabled = (
            is_direct_media or content_type in no_mode_types or mode != "top"
        )
        self.query_one("#scan-limit-input", Input).disabled = (
            is_direct_media or content_type in no_mode_types or mode != "top"
        )
        self.query_one("#since-input", Input).disabled = is_direct_media or content_type in no_mode_types
        self.query_one("#until-input", Input).disabled = is_direct_media or content_type in no_mode_types
        self.query_one("#browser-select", Select).disabled = auth_mode != "browser"
        session_input = self.query_one("#session-user-input", Input)
        session_input.disabled = auth_mode not in ("session", "sessionid")
        session_input.password = auth_mode == "sessionid"

    @on(Input.Changed, "#url-input")
    def handle_url_changed(self, event: Input.Changed) -> None:
        badge = self.query_one("#detect-badge", Static)
        targets = self._split_targets(event.value)
        if not targets:
            badge.update(
                "[dim]Enter 1 or more profile URLs, @usernames, or Post/Reel URLs separated by commas.[/dim]"
            )
        elif len(targets) == 1:
            try:
                parsed = parse_input(targets[0])
                if parsed.target_type == TargetType.PROFILE:
                    badge.update(
                        f"[bold green]Detected PROFILE:[/bold green] @{parsed.username}  "
                        f"[dim]({parsed.clean_url})[/dim]"
                    )
                else:
                    hint = (parsed.media_hint or "media").upper()
                    badge.update(
                        f"[bold cyan]Detected DIRECT {hint}:[/bold cyan] {parsed.shortcode}  "
                        f"[dim]({parsed.clean_url})[/dim]"
                    )
            except ValueError as exc:
                badge.update(f"[bold red]Invalid input:[/bold red] {exc}")
        else:
            valid = 0
            bad = []
            for t in targets:
                try:
                    parse_input(t)
                    valid += 1
                except ValueError:
                    bad.append(t)
            if bad:
                badge.update(
                    f"[bold yellow]Batch Queue:[/bold yellow] {valid} valid, "
                    f"[red]{len(bad)} invalid ({bad[0]})[/red]"
                )
            else:
                badge.update(
                    f"[bold green]Batch Queue Ready:[/bold green] {valid} targets will run sequentially."
                )
        self._sync_form_states()

    @on(Select.Changed, "#content-type-select, #mode-select, #auth-select")
    def handle_select_changed(self, _: Select.Changed) -> None:
        self._sync_form_states()

    # ------------------------------------------------------------------
    # Actions & Button Handlers
    # ------------------------------------------------------------------
    def action_clear_log(self) -> None:
        self.query_one("#activity-log", RichLog).clear()

    def action_refresh_stats(self) -> None:
        profiles_table = self.query_one("#profiles-table", DataTable)
        failures_table = self.query_one("#failures-table", DataTable)
        banner = self.query_one("#stats-banner", Static)

        profiles_table.clear()
        failures_table.clear()

        downloads_dir = Path(
            self.query_one("#cfg-downloads-dir", Input).value.strip() or DOWNLOADS_DIR
        )
        with DownloadDB(DB_PATH) as db:
            pruned = db.prune_missing_files(downloads_dir)
            total = db.get_downloaded_count()
            profiles = db.get_summary_by_profile()
            failures = db.get_recent_failures(limit=20)

        prune_note = f"  |  [yellow]Pruned {pruned} deleted file(s)[/yellow]" if pruned else ""
        banner.update(
            f"[bold cyan]SQLite Archive:[/bold cyan] [bold green]{total:,}[/bold green] total items across "
            f"[bold]{len(profiles)}[/bold] profile(s)   |   "
            f"[bold]Recent Failures:[/bold] [red]{len(failures)}[/red]{prune_note}   |   "
            f"[dim]DB: {DB_PATH.name}[/dim]"
        )

        for row in profiles:
            profiles_table.add_row(
                f"@{row['username']}",
                str(row["total_items"]),
                str(row["last_downloaded_at"]),
            )

        for f in failures:
            failures_table.add_row(
                f["shortcode"] or "-",
                f["error_type"],
                str(f["retry_count"]),
                (f["error_message"] or "")[:100],
            )

    @on(Button.Pressed, "#clear-btn")
    def on_clear_pressed(self) -> None:
        self.action_clear_log()

    @on(Button.Pressed, "#refresh-stats-btn")
    def on_refresh_stats_pressed(self) -> None:
        self.action_refresh_stats()

    @on(Button.Pressed, "#open-folder-btn")
    def on_open_folder_pressed(self) -> None:
        folder = Path(self.query_one("#cfg-downloads-dir", Input).value.strip() or DOWNLOADS_DIR)
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except Exception as exc:
            self.notify(f"Could not open folder: {exc}", severity="error")

    @on(Button.Pressed, "#reset-settings-btn")
    def on_reset_settings_pressed(self) -> None:
        self.query_one("#cfg-downloads-dir", Input).value = str(DOWNLOADS_DIR)
        self.query_one("#cfg-anon-min", Input).value = str(ANON_DELAY_RANGE[0])
        self.query_one("#cfg-anon-max", Input).value = str(ANON_DELAY_RANGE[1])
        self.query_one("#cfg-auth-min", Input).value = str(AUTH_DELAY_RANGE[0])
        self.query_one("#cfg-auth-max", Input).value = str(AUTH_DELAY_RANGE[1])
        self.query_one("#cfg-batch-size", Input).value = str(BATCH_SIZE)
        self.query_one("#cfg-cd-min", Input).value = str(BATCH_COOLDOWN_RANGE[0])
        self.query_one("#cfg-cd-max", Input).value = str(BATCH_COOLDOWN_RANGE[1])
        self.notify("Settings reset to defaults.")

    @on(Button.Pressed, "#stop-btn")
    def on_stop_pressed(self) -> None:
        if self._cancel_event and not self._cancel_event.is_set():
            self._cancel_event.set()
            self.query_one("#status-indicator", Static).update("[bold yellow]Stopping...[/bold yellow]")
            self.query_one("#activity-log", RichLog).write(
                Text.from_markup("[bold yellow]Stop requested — finishing current step and saving state...[/bold yellow]")
            )

    @on(Button.Pressed, "#run-exports-btn")
    def on_run_exports_pressed(self) -> None:
        table = self.query_one("#profiles-table", DataTable)
        if table.row_count == 0:
            self.notify("No archived profiles found yet.", severity="warning")
            return
        row_idx = table.cursor_row
        row_values = table.get_row_at(row_idx)
        username = str(row_values[0]).lstrip("@").strip().lower()
        downloads_dir = Path(self.query_one("#cfg-downloads-dir", Input).value.strip() or DOWNLOADS_DIR)
        cfg = AppConfig(
            downloads_dir=downloads_dir,
            generate_brief=self.query_one("#exp-brief-switch", Switch).value,
            export_csv=self.query_one("#exp-csv-switch", Switch).value,
            extract_palette=self.query_one("#exp-palette-switch", Switch).value,
            optimize_web=self.query_one("#exp-web-switch", Switch).value,
            transcribe_reels=self.query_one("#exp-whisper-switch", Switch).value,
        )
        cfg.ensure_directories()
        self.notify(f"Running local offline exports for @{username}...")
        self._run_exports_worker(username, cfg)

    @work(thread=True)
    def _run_exports_worker(self, username: str, cfg: AppConfig) -> None:
        log_widget = self.query_one("#activity-log", RichLog)
        tui_console = TUIConsole(self, log_widget)
        outputs = run_post_processing(username, cfg, console=tui_console)  # type: ignore[arg-type]
        done = [k for k, v in outputs.items() if v is not None]
        self.call_from_thread(
            self.notify,
            f"Local exports finished for @{username}: {', '.join(done) or 'none'}",
        )

    @on(Button.Pressed, "#start-btn")
    def on_start_pressed(self) -> None:
        if self._is_running:
            self.notify("A download job is already running.", severity="warning")
            return

        raw_url = self.query_one("#url-input", Input).value.strip()
        targets = self._split_targets(raw_url)
        if not targets:
            self.notify("Please enter at least one Instagram Profile URL, @username, or Post/Reel URL.", severity="error")
            return

        for t in targets:
            try:
                parse_input(t)
            except ValueError as exc:
                self.notify(f"Invalid target '{t}': {exc}", severity="error")
                return

        try:
            since_dt = parse_date_filter(self.query_one("#since-input", Input).value, end_of_day=False)
            until_dt = parse_date_filter(self.query_one("#until-input", Input).value, end_of_day=True)
        except ValueError:
            self.notify("Dates must be formatted as YYYY-MM-DD (or left blank).", severity="error")
            return

        try:
            count = max(1, int(self.query_one("#count-input", Input).value.strip() or DEFAULT_COUNT))
            scan_limit = max(1, int(self.query_one("#scan-limit-input", Input).value.strip() or MAX_SCAN_LIMIT))
            anon_min = float(self.query_one("#cfg-anon-min", Input).value.strip())
            anon_max = float(self.query_one("#cfg-anon-max", Input).value.strip())
            auth_min = float(self.query_one("#cfg-auth-min", Input).value.strip())
            auth_max = float(self.query_one("#cfg-auth-max", Input).value.strip())
            batch_size = max(1, int(self.query_one("#cfg-batch-size", Input).value.strip()))
            cd_min = float(self.query_one("#cfg-cd-min", Input).value.strip())
            cd_max = float(self.query_one("#cfg-cd-max", Input).value.strip())
        except ValueError:
            self.notify("Please enter valid numeric values for count, scan limit, and pacing settings.", severity="error")
            return

        downloads_dir = Path(self.query_one("#cfg-downloads-dir", Input).value.strip() or DOWNLOADS_DIR)
        content_type = str(self.query_one("#content-type-select", Select).value)
        mode = str(self.query_one("#mode-select", Select).value)
        sort_by = str(self.query_one("#sort-select", Select).value)
        rate_limit_strategy = str(self.query_one("#ratelimit-select", Select).value)
        auth_mode = str(self.query_one("#auth-select", Select).value)
        dry_run = self.query_one("#dry-run-switch", Switch).value

        cancel_event = threading.Event()
        self._cancel_event = cancel_event

        config = AppConfig(
            downloads_dir=downloads_dir,
            max_scan_limit=scan_limit,
            anon_delay_range=(min(anon_min, anon_max), max(anon_min, anon_max)),
            auth_delay_range=(min(auth_min, auth_max), max(auth_min, auth_max)),
            batch_size=batch_size,
            batch_cooldown_range=(min(cd_min, cd_max), max(cd_min, cd_max)),
            rate_limit_strategy=rate_limit_strategy,
            since_date=since_dt,
            until_date=until_dt,
            audio_only=content_type == "audio",
            generate_brief=self.query_one("#exp-brief-switch", Switch).value,
            export_csv=self.query_one("#exp-csv-switch", Switch).value,
            extract_palette=self.query_one("#exp-palette-switch", Switch).value,
            optimize_web=self.query_one("#exp-web-switch", Switch).value,
            transcribe_reels=self.query_one("#exp-whisper-switch", Switch).value,
            dry_run=dry_run,
            headless_progress=True,
            cancel_event=cancel_event,
            progress_callback=self._on_worker_progress,
        )

        if auth_mode == "browser":
            config.cookies_from_browser = str(self.query_one("#browser-select", Select).value)
        elif auth_mode == "sessionid":
            raw_cookie = self.query_one("#session-user-input", Input).value.strip()
            if not raw_cookie:
                self.notify(
                    "Paste your burner account's 'sessionid' cookie (from Chrome DevTools -> Application -> Cookies).",
                    severity="error",
                )
                return
            config.session_id_cookie = raw_cookie
        elif auth_mode == "session":
            session_user = self.query_one("#session-user-input", Input).value.strip().lstrip("@")
            if not session_user:
                self.notify("Enter a burner username for the saved session file.", severity="error")
                return
            config.session_user = session_user

        self._set_running_ui(True)
        self._run_download_worker(
            targets=targets,
            config=config,
            content_type=content_type,
            mode=mode,
            count=count,
            sort_by=sort_by,
        )

    def _on_worker_progress(self, update: dict[str, Any]) -> None:
        """Called from the background worker thread to update live progress & status."""
        self.call_from_thread(self._apply_progress_update, update)

    def _apply_progress_update(self, update: dict[str, Any]) -> None:
        self._progress_state.update(update)
        phase = self._progress_state.get("phase", "Running")
        current = int(self._progress_state.get("current") or 0)
        total = self._progress_state.get("total")
        downloaded = int(self._progress_state.get("downloaded") or 0)
        skipped = int(self._progress_state.get("skipped") or 0)
        failed = int(self._progress_state.get("failed") or 0)
        detail = self._progress_state.get("detail") or ""

        sleep_elapsed = self._progress_state.get("sleep_elapsed")
        sleep_total = self._progress_state.get("sleep_total")

        bar = self.query_one("#job-progress", ProgressBar)
        if isinstance(total, int) and total > 0:
            bar.update(total=total, progress=min(current, total))
            ratio_text = f"[bold cyan]{current}/{total}[/bold cyan]"
        else:
            bar.update(total=None)
            ratio_text = f"[bold cyan]{current}/?[/bold cyan]"

        if isinstance(sleep_total, int) and sleep_total > 0 and isinstance(sleep_elapsed, int):
            rem = max(0, sleep_total - sleep_elapsed)
            pct = int((sleep_elapsed / sleep_total) * 100)
            self.query_one("#status-indicator", Static).update(
                f"[bold yellow]⏳ {phase}[/bold yellow] — "
                f"[bold]{sleep_elapsed}s / {sleep_total}s[/bold] ({pct}% done, {rem}s left)"
            )
        else:
            self.query_one("#status-indicator", Static).update(
                f"[bold green]{phase}[/bold green]" + (f" — {detail}" if detail else "")
            )
        self.query_one("#progress-counts", Static).update(
            f"{ratio_text}  |  "
            f"[green]Saved: {downloaded}[/green]  •  "
            f"[dim]Skipped: {skipped}[/dim]  •  "
            f"[red]Failed: {failed}[/red]"
        )

    def _set_running_ui(self, running: bool, final_status: str = "Idle") -> None:
        self._is_running = running
        self.query_one("#start-btn", Button).disabled = running
        self.query_one("#stop-btn", Button).disabled = not running
        indicator = self.query_one("#status-indicator", Static)
        bar = self.query_one("#job-progress", ProgressBar)
        if running:
            self._progress_state = {
                "phase": "Starting",
                "current": 0,
                "total": None,
                "downloaded": 0,
                "skipped": 0,
                "failed": 0,
                "detail": "Initializing...",
            }
            bar.update(total=None)
            indicator.update("[bold green]Starting...[/bold green]")
            self.query_one("#progress-counts", Static).update(
                "[cyan]0/?[/cyan]  |  [green]Saved: 0[/green]  •  [dim]Skipped: 0[/dim]  •  [red]Failed: 0[/red]"
            )
        else:
            indicator.update(final_status)

    def _prompt_private_session_cookie(
        self,
        *,
        username: str,
        remaining_targets: list[str],
        config: AppConfig,
        content_type: str,
        mode: str,
        count: int,
        sort_by: str,
    ) -> None:
        """Open PrivateAccountModal on the UI thread; retry with sessionid if provided, else deny."""

        def _handle_modal_result(session_cookie: Optional[str]) -> None:
            log_widget = self.query_one("#activity-log", RichLog)
            if not session_cookie:
                log_widget.write(
                    Panel(
                        f"[bold red]Service Denied:[/bold red] @{username} is a private account and no session cookie was provided.",
                        title="Private Account — Denied",
                        border_style="red",
                    )
                )
                self._set_running_ui(False, f"[bold red]DENIED (PRIVATE: @{username})[/bold red]")
                return

            # Update form & config with the supplied burner sessionid cookie and retry
            self.query_one("#auth-select", Select).value = "sessionid"
            self.query_one("#session-user-input", Input).value = session_cookie
            self._sync_form_states()

            config.session_id_cookie = session_cookie
            config.session_user = None
            config.session_file = None
            config.cookies_from_browser = None

            log_widget.write(
                Text.from_markup(
                    f"[cyan]Retrying @{username} with provided burner sessionid cookie...[/cyan]"
                )
            )
            self._set_running_ui(True)
            self._run_download_worker(
                targets=remaining_targets,
                config=config,
                content_type=content_type,
                mode=mode,
                count=count,
                sort_by=sort_by,
            )

        self.push_screen(PrivateAccountModal(username), _handle_modal_result)

    @work(thread=True, exclusive=True)
    def _run_download_worker(
        self,
        *,
        targets: list[str],
        config: AppConfig,
        content_type: str,
        mode: str,
        count: int,
        sort_by: str,
    ) -> None:
        log_widget = self.query_one("#activity-log", RichLog)
        tui_console = TUIConsole(self, log_widget)

        final_status = "Idle"
        prompting_private = False
        total_dl = 0
        total_skip = 0
        total_fail = 0
        current_idx = 0
        try:
            with DownloadDB(config.db_path) as db:
                archiver = InstaArchiver(config=config, db=db, console=tui_console)  # type: ignore[arg-type]
                for idx, raw_url in enumerate(targets, start=1):
                    current_idx = idx - 1
                    if len(targets) > 1:
                        tui_console.print(
                            f"\n[bold magenta]=== Queue [{idx}/{len(targets)}]: {raw_url} ===[/bold magenta]"
                        )
                    result: RunResult = archiver.run(
                        raw_url,
                        content_type=content_type,
                        mode=mode,
                        count=count,
                        sort_by=sort_by,
                    )
                    total_dl += result.downloaded
                    total_skip += result.skipped
                    total_fail += result.failed

                    status_style = "yellow" if result.rate_limited else "green"
                    status_text = "PAUSED (RATE LIMITED)" if result.rate_limited else "COMPLETED"
                    final_status = (
                        f"[bold {status_style}]{status_text}[/bold {status_style}] — "
                        f"Saved: {total_dl} | Skipped: {total_skip} | Failed: {total_fail}"
                    )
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

                    self.call_from_thread(
                        log_widget.write,
                        Panel("\n".join(lines), title="Run Summary", border_style=status_style),
                    )
                    if result.rate_limited:
                        break
        except PrivateAccountError as exc:
            if exc.needs_session:
                prompting_private = True
                self.call_from_thread(
                    self._prompt_private_session_cookie,
                    username=exc.username,
                    remaining_targets=targets[current_idx:],
                    config=config,
                    content_type=content_type,
                    mode=mode,
                    count=count,
                    sort_by=sort_by,
                )
            else:
                final_status = f"[bold red]DENIED (PRIVATE: @{exc.username})[/bold red]"
                self.call_from_thread(
                    log_widget.write,
                    Panel(
                        f"[bold red]Service Denied:[/bold red] {exc}",
                        title="Private Account — Access Denied",
                        border_style="red",
                    ),
                )
        except KeyboardInterrupt:
            final_status = "[bold yellow]STOPPED BY USER[/bold yellow]"
            self.call_from_thread(
                log_widget.write,
                Panel(
                    "[bold yellow]Stopped by user.[/bold yellow]\n"
                    "All completed shortcodes are saved in SQLite — click Start Download anytime to resume.",
                    title="Stopped",
                    border_style="yellow",
                ),
            )
        except Exception as exc:
            final_status = f"[bold red]ERROR:[/bold red] {type(exc).__name__}"
            self.call_from_thread(
                log_widget.write,
                Panel(
                    f"[bold red]{type(exc).__name__}:[/bold red] {exc}",
                    title="Error",
                    border_style="red",
                ),
            )
        finally:
            if not prompting_private:
                self.call_from_thread(self._set_running_ui, False, final_status)
                self.call_from_thread(self.action_refresh_stats)


def launch_tui() -> int:
    app = InstaArchiverTUI()
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(launch_tui())
