"""
Versions screen — informs the user which release of Bitcoin Core (or
other implementation) they're running, whether a newer version is
available, and what changed between them. Provides an opt-in path to
upgrade when the install method is safe to automate.

Non-goals: this screen never modifies bitcoin.conf, never pushes any
policy, and only auto-runs an upgrade when the user explicitly presses
"Update now".
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical, Center
from textual.screen import Screen, ModalScreen
from textual.widgets import Static, Footer, Header, Button
from rich.panel import Panel
from rich.text import Text
from rich.table import Table
from rich import box

from bitcoin_terminal.versions import (
    IMPLEMENTATIONS, VersionChecker, detect_install_method,
    can_auto_update, version_tuple,
)

# Palette (matches tui.py)
BTC_ORANGE = "#F7931A"
NEON_GREEN = "#39FF14"
SOFT_GREEN = "#00E676"
SOFT_RED = "#FF5252"
SOFT_YELLOW = "#FFD740"
CYAN = "#00BCD4"
PURPLE = "#B388FF"
DIM_BORDER = "#444444"


def _format_date(iso: str) -> str:
    """Turn '2024-04-15T22:00:00Z' into 'Apr 15, 2024'."""
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso.replace('Z', '+00:00'))
        return dt.strftime("%b %d, %Y")
    except (ValueError, TypeError):
        return iso[:10]


def _days_since(iso: str) -> Optional[int]:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace('Z', '+00:00'))
        return max(0, (datetime.now(timezone.utc) - dt).days)
    except (ValueError, TypeError):
        return None


_HEADING_RE = re.compile(r'^#{1,4}\s+', re.MULTILINE)
_LINK_RE = re.compile(r'\[([^\]]+)\]\(([^)]+)\)')
_BOLD_RE = re.compile(r'\*\*([^*]+)\*\*')


def _summarize_body(body: str, max_lines: int = 24) -> str:
    """Strip heavy markdown and truncate release notes for terminal display."""
    if not body:
        return ""
    text = body.strip()
    # Drop HTML tags
    text = re.sub(r'<[^>]+>', '', text)
    # Simplify [txt](url) → txt
    text = _LINK_RE.sub(r'\1', text)
    text = _BOLD_RE.sub(r'\1', text)
    # Normalise heading marks so terminal doesn't show '###'
    text = _HEADING_RE.sub('• ', text)
    lines = [ln.rstrip() for ln in text.splitlines()]
    # Collapse consecutive blanks
    out: List[str] = []
    blank = False
    for ln in lines:
        if not ln.strip():
            if not blank:
                out.append('')
            blank = True
        else:
            out.append(ln)
            blank = False
    if len(out) > max_lines:
        out = out[:max_lines] + ['…', '(release notes truncated — see full '
                                        'notes on GitHub)']
    return '\n'.join(out).strip()


# ── Modals ────────────────────────────────────────────────────────────

class UpdateConfirmDialog(ModalScreen[bool]):
    """Ask the user to confirm running an update command."""

    CSS = """
    UpdateConfirmDialog {
        align: center middle;
    }
    #upd-box {
        width: 70;
        height: auto;
        max-height: 22;
        background: #111111;
        border: thick $accent;
        padding: 1 2;
    }
    #upd-buttons {
        margin-top: 1;
        height: 3;
        align: center middle;
    }
    #upd-buttons Button { margin: 0 1; }
    """

    def __init__(self, command: str, method: str,
                 current: str, target: str) -> None:
        super().__init__()
        self.command = command
        self.method = method
        self.current = current
        self.target = target

    def compose(self) -> ComposeResult:
        with Vertical(id="upd-box"):
            yield Static(self._body())
            with Center(id="upd-buttons"):
                yield Button("Run update", id="btn-yes", variant="warning")
                yield Button("Cancel", id="btn-no", variant="default")

    def _body(self) -> Text:
        t = Text()
        t.append("\n  ⚠  UPGRADE BITCOIN CORE\n\n",
                 style=f"bold {SOFT_YELLOW}")
        t.append(f"  From: {self.current or 'unknown'}   →   ",
                 style="white")
        t.append(f"{self.target}\n\n", style=f"bold {NEON_GREEN}")
        t.append("  This will:\n", style="white")
        t.append("    1. RPC-stop the running node\n", style="dim")
        t.append(f"    2. Run: {self.command}\n", style=f"bold {CYAN}")
        t.append("    3. Restart via bitcoind -daemon\n\n", style="dim")
        t.append("  Upgrading a Bitcoin node is not always the right call.\n",
                 style=SOFT_YELLOW)
        t.append("  Read the release notes first.\n", style="dim")
        return t

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "btn-yes")


# ── Screen ────────────────────────────────────────────────────────────

class VersionsScreen(Screen):
    """Full-screen page that shows current + latest versions and notes."""

    CSS = """
    Screen {
        background: #0a0a0a;
    }
    VersionsScreen {
        background: #0a0a0a;
    }
    #ver-header {
        height: 1;
        margin: 0 1 0 1;
        content-align: center middle;
    }
    #ver-body {
        height: 1fr;
        overflow-y: auto;
        margin: 0 1 0 1;
        padding: 0 1;
        border: solid #2a2a2a;
    }
    #ver-actions {
        height: 3;
        margin: 0 1 0 1;
        align: center middle;
    }
    #ver-actions Button { margin: 0 1; }
    Footer { background: #111111; }
    """

    BINDINGS = [
        ("v", "go_back",      "Dashboard"),
        ("escape", "go_back", "Dashboard"),
        ("q", "app.quit",     "Quit"),
        ("r", "refresh_now",  "Refresh"),
        ("u", "update_now",   "Update"),
    ]

    def __init__(self, subversion: str, datadir: Optional[Path] = None,
                 rpc=None, checker: Optional[VersionChecker] = None,
                 **kwargs):
        super().__init__(**kwargs)
        self.subversion = subversion or ''
        self.datadir = datadir
        self.rpc = rpc
        self.checker = checker or VersionChecker()
        self._refreshing = False

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(self._render_hdr(), id="ver-header")
        with Container(id="ver-body"):
            yield Static(self._render_body(), id="ver-content")
        with Horizontal(id="ver-actions"):
            yield Button("Refresh (r)", id="btn-refresh", variant="primary")
            yield Button("Update Bitcoin Core (u)", id="btn-update",
                         variant="warning")
            yield Button("Back (v)", id="btn-back")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "Bitcoin Terminal — Versions"
        # Kick a background refresh if the cache is stale
        needs = any(not self.checker.is_fresh(imp) for imp in IMPLEMENTATIONS)
        if needs:
            self._start_refresh(force=False)

    # ── Header ───────────────────────────────────────────────────

    def _render_hdr(self) -> Text:
        t = Text(justify="center")
        t.append(" ₿ ", style=f"bold {BTC_ORANGE}")
        t.append("VERSIONS", style="bold white")
        t.append("  •  ", style=f"dim {DIM_BORDER}")
        t.append("v / Esc", style=f"dim {SOFT_YELLOW}")
        t.append(" → back", style="dim white")
        t.append("   •   ", style=f"dim {DIM_BORDER}")
        t.append("r", style=f"dim {SOFT_YELLOW}")
        t.append(" refresh", style="dim white")
        t.append("   •   ", style=f"dim {DIM_BORDER}")
        t.append("u", style=f"dim {SOFT_YELLOW}")
        t.append(" upgrade", style="dim white")
        return t

    # ── Body ─────────────────────────────────────────────────────

    def _render_body(self) -> Text:
        out = Text()
        cmp_ = self.checker.compare(self.subversion)

        # ── Running node ─────────────────────────────────────
        out.append("\n  Running: ", style="dim")
        out.append(cmp_['impl_name'], style=f"bold {BTC_ORANGE}")
        if cmp_['current_version']:
            out.append(f"  {cmp_['current_version']}",
                       style="bold white")
        cur = cmp_.get('current_release')
        if cur:
            out.append(f"   released {_format_date(cur['published_at'])}",
                       style="dim")
        out.append("\n  Subversion: ", style="dim")
        out.append(self.subversion or 'unknown', style="dim white")
        out.append("\n\n")

        # ── Disclaimer ───────────────────────────────────────
        out.append("  ⚠  Not every new release is worth installing.\n",
                   style=f"bold {SOFT_YELLOW}")
        out.append("  Bitcoin consensus rules only change through soft forks — "
                   "the Bitcoin\n", style=SOFT_YELLOW)
        out.append("  network keeps working on older versions. Read the "
                   "release notes,\n", style=SOFT_YELLOW)
        out.append("  weigh security fixes vs. behavior changes, and skip "
                   "upgrades that\n", style=SOFT_YELLOW)
        out.append("  don't matter for how you use your node.\n\n",
                   style=SOFT_YELLOW)

        # ── Cache status ─────────────────────────────────────
        if self._refreshing:
            out.append("  ↻ refreshing release data from github.com …\n\n",
                       style=f"dim {CYAN}")
        else:
            ages = []
            for imp in IMPLEMENTATIONS:
                age = self.checker.cache_age(imp)
                if age is not None:
                    ages.append(age)
            if ages:
                oldest = max(ages)
                out.append(f"  Release data cached · "
                           f"{_fmt_age(oldest)} old · press ",
                           style="dim")
                out.append("r", style=f"bold {SOFT_YELLOW}")
                out.append(" to refresh\n\n", style="dim")
            else:
                out.append("  No release data yet — press ",
                           style=f"dim {SOFT_YELLOW}")
                out.append("r", style=f"bold {SOFT_YELLOW}")
                out.append(" to fetch from github.com\n\n",
                           style=f"dim {SOFT_YELLOW}")

        # ── Per-implementation sections ─────────────────────
        for imp_id in IMPLEMENTATIONS:
            out.append_text(self._render_impl_section(imp_id,
                                                      focus=(imp_id == cmp_['impl_id'])))

        return out

    def _render_impl_section(self, imp_id: str, focus: bool) -> Text:
        info = IMPLEMENTATIONS[imp_id]
        block = Text()

        marker = "▶" if focus else "•"
        color = BTC_ORANGE if focus else "white"
        block.append(f"  {marker}  ", style=f"bold {color}")
        block.append(f"{info['icon']}  ", style=color)
        block.append(info['name'], style=f"bold {color}")
        block.append(f"   {info['repo']}\n", style=f"dim {DIM_BORDER}")

        releases = self.checker.cached_releases(imp_id)
        if not releases:
            block.append("      no release data cached\n\n",
                         style=f"dim {DIM_BORDER}")
            return block

        latest = None
        for rel in releases:
            if not rel.get('prerelease'):
                latest = rel
                break
        latest = latest or releases[0]

        block.append(f"      Latest: ", style="dim")
        block.append(latest['version'], style=f"bold {NEON_GREEN}")
        block.append(f"   ({_format_date(latest['published_at'])})",
                     style="dim")
        days = _days_since(latest['published_at'])
        if days is not None:
            block.append(f"   {days}d ago", style="dim")
        block.append("\n")

        if focus:
            cmp_ = self.checker.compare(self.subversion)
            if cmp_['current_version']:
                block.append(f"      You:    ", style="dim")
                block.append(cmp_['current_version'], style="bold white")
                if cmp_.get('current_release'):
                    dt = _format_date(
                        cmp_['current_release']['published_at'])
                    block.append(f"   ({dt})", style="dim")
                block.append("\n")
            if cmp_['update_available']:
                block.append("      Status: ", style="dim")
                block.append("update available", style=f"bold {SOFT_YELLOW}")
                block.append("\n")
            elif cmp_['current_version']:
                block.append("      Status: ", style="dim")
                block.append("up to date", style=f"bold {NEON_GREEN}")
                block.append("\n")

            # Release notes for the missed versions (or latest)
            missed = cmp_.get('missed_releases') or []
            to_show = missed if missed else [latest]
            for rel in to_show[:5]:
                block.append_text(self._render_release_notes(rel))
        else:
            # Show only latest release notes summary (compact)
            block.append_text(self._render_release_notes(latest,
                                                          max_lines=8,
                                                          indent="      "))

        block.append("\n")
        return block

    def _render_release_notes(self, rel: Dict[str, Any],
                              max_lines: int = 20,
                              indent: str = "        ") -> Text:
        t = Text()
        t.append(f"\n{indent}", style="default")
        t.append(f"{rel['version']}", style=f"bold {BTC_ORANGE}")
        t.append(f"  {_format_date(rel['published_at'])}", style="dim")
        if rel.get('prerelease'):
            t.append("  [pre-release]", style=f"dim {SOFT_YELLOW}")
        t.append("\n")
        summary = _summarize_body(rel.get('body', ''), max_lines=max_lines)
        if summary:
            for line in summary.splitlines():
                t.append(f"{indent}", style="default")
                t.append(f"{line}\n", style="white")
        else:
            t.append(f"{indent}(no release notes)\n",
                     style=f"dim {DIM_BORDER}")
        if rel.get('html_url'):
            t.append(f"{indent}", style="default")
            t.append(f"→ {rel['html_url']}\n",
                     style=f"dim {CYAN}")
        return t

    # ── Actions ──────────────────────────────────────────────────

    def _redraw(self) -> None:
        try:
            self.query_one("#ver-content", Static).update(self._render_body())
        except Exception:
            pass

    def action_go_back(self) -> None:
        self.dismiss()

    def action_refresh_now(self) -> None:
        if self._refreshing:
            self.notify("Refresh already in progress", timeout=2)
            return
        self._start_refresh(force=True)

    def _start_refresh(self, force: bool) -> None:
        self._refreshing = True
        self._redraw()
        self.app.run_worker(lambda: self._refresh_worker(force),
                            thread=True, exclusive=True)

    def _refresh_worker(self, force: bool) -> None:
        try:
            self.checker.refresh_all(force=force)
        finally:
            self.app.call_from_thread(self._on_refresh_done)

    def _on_refresh_done(self) -> None:
        self._refreshing = False
        self._redraw()
        self.notify("Version data refreshed", timeout=2)

    def action_update_now(self) -> None:
        cmp_ = self.checker.compare(self.subversion)
        if cmp_['impl_id'] != 'core':
            self.notify(
                "Auto-update is only supported for Bitcoin Core",
                severity="warning", timeout=4)
            return
        if not cmp_['update_available']:
            self.notify("Already on the latest version — nothing to do",
                        timeout=3)
            return
        latest = cmp_.get('latest_release') or {}
        method = detect_install_method()
        if not can_auto_update(method['method']):
            self._show_manual_instructions(method, latest)
            return

        def _confirmed(yes: bool) -> None:
            if not yes:
                return
            self._run_update(method, latest)

        self.app.push_screen(
            UpdateConfirmDialog(
                command=method['command'] or '',
                method=method['method'],
                current=cmp_['current_version'],
                target=latest.get('version', 'latest'),
            ),
            callback=_confirmed,
        )

    def _show_manual_instructions(self, method: Dict[str, Any],
                                  latest: Dict[str, Any]) -> None:
        cmd = method.get('command') or ''
        notes = method.get('notes') or ''
        url = latest.get('html_url') or IMPLEMENTATIONS['core']['homepage']
        msg = (f"Manual upgrade required ({method['method']}):\n"
               f"{notes}\n"
               + (f"Command: {cmd}\n" if cmd else "")
               + f"Download: {url}")
        self.notify(msg, title="Upgrade instructions", timeout=15)

    def _run_update(self, method: Dict[str, Any],
                    latest: Dict[str, Any]) -> None:
        cmd = method.get('command')
        if not cmd:
            self.notify("No update command available", severity="error",
                        timeout=4)
            return

        # 1. RPC stop
        if self.rpc:
            try:
                self.rpc.call('stop')
                self.notify("Bitcoin Core stopping…", timeout=3)
            except Exception as e:
                self.notify(f"RPC stop failed: {e}",
                            severity="warning", timeout=4)
                return
        else:
            self.notify("No RPC connection — stop node manually",
                        severity="warning", timeout=4)
            return

        # 2. Give the node a moment to release its lock
        self.app.run_worker(
            lambda: self._update_worker(cmd),
            thread=True, exclusive=True,
        )

    def _update_worker(self, cmd: str) -> None:
        # Wait briefly for the node to shut down cleanly
        time.sleep(4)
        try:
            proc = subprocess.run(
                cmd, shell=True, capture_output=True, text=True, timeout=600)
            ok = proc.returncode == 0
            output = (proc.stdout or '') + (proc.stderr or '')
        except (OSError, subprocess.SubprocessError) as e:
            ok = False
            output = str(e)

        def _restart_and_notify() -> None:
            if ok:
                self.notify("Update complete — restarting bitcoind",
                            timeout=4)
            else:
                self.notify(
                    f"Update failed:\n{output[-300:]}",
                    severity="error", timeout=10)
            # Try to bring the node back either way
            self._restart_node()

        self.app.call_from_thread(_restart_and_notify)

    def _restart_node(self) -> None:
        bitcoind = shutil.which('bitcoind')
        if not bitcoind:
            self.notify(
                "bitcoind not in PATH — start it manually",
                severity="warning", timeout=6)
            return
        try:
            args = [bitcoind, '-daemon']
            if self.datadir:
                args.insert(1, f'-datadir={self.datadir}')
            subprocess.Popen(
                args, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            self.notify("bitcoind restarting…", timeout=3)
        except OSError as e:
            self.notify(f"Failed to restart bitcoind: {e}",
                        severity="error", timeout=6)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn-refresh":
            self.action_refresh_now()
        elif bid == "btn-update":
            self.action_update_now()
        elif bid == "btn-back":
            self.action_go_back()


def _fmt_age(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        return f"{h}h {m}m"
    d = int(seconds // 86400)
    h = int((seconds % 86400) // 3600)
    return f"{d}d {h}h"
