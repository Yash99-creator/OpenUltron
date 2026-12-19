"""``ultron cursor`` — Ultron Cursor HUD overlay (Windows)."""

from __future__ import annotations

import click


@click.command("cursor")
@click.option(
    "--api",
    default=None,
    help="Ultron server URL (default http://127.0.0.1:8000, or ULTRON_CURSOR_API).",
)
@click.option(
    "--hotkey",
    default=None,
    help="Global toggle hotkey, e.g. ctrl+space or alt+u (default ctrl+space).",
)
@click.option(
    "--offset",
    type=float,
    default=None,
    help="Orb centre offset down-right of the cursor, px at 100% scale (default 24).",
)
@click.option(
    "--show",
    is_flag=True,
    default=False,
    help="Show the quick prompt as soon as the Ultron backend is attached.",
)
@click.option(
    "--managed",
    is_flag=True,
    default=False,
    help="Exit when the Ultron backend goes down (used by the desktop app).",
)
@click.option(
    "--check",
    is_flag=True,
    default=False,
    help="Run the offline + live self-checks and exit.",
)
def cursor(
    api: str | None,
    hotkey: str | None,
    offset: float | None,
    show: bool,
    managed: bool,
    check: bool,
) -> None:
    """Cursor HUD: a liquid-glass red Ultron orb and status bubble that follow
    the mouse cursor as a click-through overlay, synced with the running
    Ultron backend (Windows).

    Attaches to Ultron automatically and hides whenever the backend is down.
    Saying "Ultron" mirrors the wake-word turn on the cursor: listening ->
    thinking -> acting -> final reply + action confirmation. Press Ctrl+Space
    (or --hotkey) to open the quick prompt, which streams through Ultron's
    normal brain/tool path; Esc dismisses it; the hotkey again (or the tray
    icon) hides the HUD. Quit from the tray icon or Ctrl+Alt+Q.
    """
    from ultron import cursor_overlay

    argv: list[str] = []
    if api:
        argv += ["--api", api]
    if hotkey:
        argv += ["--hotkey", hotkey]
    if offset is not None:
        argv += ["--offset", str(offset)]
    if show:
        argv.append("--show")
    if managed:
        argv.append("--managed")
    if check:
        argv.append("--check")
    raise SystemExit(cursor_overlay.main(argv))
