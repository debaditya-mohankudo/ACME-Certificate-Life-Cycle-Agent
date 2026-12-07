"""HomeScreen — read-only config summary (CA_PROVIDER, managed domains, LLM
mode). No network calls, no cert-store access — matches the safety of
main.py's existing read-only query commands.

Imports the `config` module and reads `config.settings.*` live, rather than
`from config import settings` — the latter binds a name at import time, and
since ConfigScreen *reassigns* config.settings (config.settings = ...) rather
than mutating it in place, any module that did `from config import settings`
would keep pointing at the stale pre-reload object forever, not just until
next re-import. Found as a real bug: after saving ConfigScreen, HomeScreen's
summary didn't update even after screen-resume refresh, because it was
importing settings, not config.
"""
from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Footer, Header, Static

import config
from tui.tui_widgets import bordered, breadcrumb_bar, log_ui, stat_tile, status_chip


def _format_config_summary() -> str:
    directory_url = config.settings.ACME_DIRECTORY_URL or "(resolved from CA_PROVIDER preset)"
    lines = [
        f"ACME directory URL: {directory_url}",
        f"Challenge mode: {config.settings.HTTP_CHALLENGE_MODE}",
        "",
    ]

    return "\n".join(lines)


def _status_chips() -> list[Static]:
    llm_disabled = config.settings.LLM_DISABLED
    return [
        status_chip("acme mode", kind="success"),
        status_chip("deterministic (No LLM calls)" if llm_disabled else "LLM planner enabled", kind="success" if llm_disabled else "warning"),
    ]


def _list_value(items: list[str], max_shown: int = 3) -> str:
    """Comma-separated names for a stat tile's value, truncated with a
    "+N more" suffix so a long MANAGED_DOMAINS list doesn't blow out the
    tile's width — the tile is meant to show the actual names at a glance,
    not just a count, per explicit user feedback ("its not showing the
    domain names")."""
    if not items:
        return "(none)"
    shown = ", ".join(items[:max_shown])
    remaining = len(items) - max_shown
    return f"{shown} +{remaining} more" if remaining > 0 else shown


def _stat_tiles() -> list[Widget]:
    domains = config.settings.MANAGED_DOMAINS
    ca_provider = config.settings.CA_PROVIDER
    return [
        stat_tile(f"Managed Domains ({len(domains)})", _list_value(domains)),
        stat_tile("CA Provider", ca_provider),
    ]


class HomeScreen(Screen):
    """What this app does, plus a read-only render of the active config."""

    BINDINGS = [
        ("r", "run_screen", "Run"),
        ("d", "domain_status_screen", "Domain Status"),
        ("c", "config_screen", "Edit Config"),
    ]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield breadcrumb_bar(["Home"], 0)
        yield Vertical(
            Static(
                "ACME Certificate Lifecycle Agent — TUI\n\n"
                "A deterministic LangGraph state machine that automates TLS "
                "certificate renewal via ACME. This "
                "TUI drives the same CLI (main.py) a terminal user would — it "
                "never bypasses the graph or the CLI's own safety checks.",
                id="intro",
            ),
            Horizontal(*_status_chips(), classes="status-chips", id="status-chips-row"),
            Horizontal(*_stat_tiles(), classes="stat-tiles", id="stat-tiles-row"),
            bordered(Static(_format_config_summary(), id="config-details"), "Active Configuration").add_class(
                "panel"
            ),
            id="home-body",
        )
        yield Footer()

    def on_mount(self) -> None:
        log_ui("screen_shown", screen="HomeScreen")

    def on_screen_resume(self) -> None:
        log_ui("screen_resumed", screen="HomeScreen")
        self.refresh_summary()

    def refresh_summary(self) -> None:
        """Re-render the config summary, status chips, and stat tiles against
        the current config.settings. Called explicitly from
        AcmeTuiApp.pop_screen (not just relying on on_screen_resume above) —
        see app.py's comment: on_screen_resume doesn't reliably fire on
        pop_screen in this Textual version, which would otherwise leave this
        panel showing stale values after ConfigScreen edits and pops back.

        Chips/tiles are Horizontal rows of child widgets, not a single
        Static's text — .update() doesn't apply; remove and re-mount the
        row's children instead."""
        self.query_one("#config-details", Static).update(_format_config_summary())

        chips_row = self.query_one("#status-chips-row", Horizontal)
        chips_row.remove_children()
        chips_row.mount_all(_status_chips())

        tiles_row = self.query_one("#stat-tiles-row", Horizontal)
        tiles_row.remove_children()
        tiles_row.mount_all(_stat_tiles())

    def action_run_screen(self) -> None:
        log_ui("key_pressed", screen="HomeScreen", key="r")
        from tui.screens.run import RunScreen

        self.app.push_screen(RunScreen())

    def action_domain_status_screen(self) -> None:
        log_ui("key_pressed", screen="HomeScreen", key="d")
        from tui.screens.domain_status import DomainStatusScreen

        self.app.push_screen(DomainStatusScreen())

    def action_config_screen(self) -> None:
        log_ui("key_pressed", screen="HomeScreen", key="c")
        from tui.screens.config_edit import ConfigScreen

        self.app.push_screen(ConfigScreen())
