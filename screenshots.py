"""PNG screenshots for the README: the rendered page and the interactive TUI.

Both go through headless Chrome/Chromium. The TUI is captured by running its real
drawing code against an in-memory screen, then painting that screen as HTML with the
xterm-256 colors the TUI picks, so the image matches what a 256-color terminal shows.
"""

from __future__ import annotations

import curses
import html
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

import tui
from common import link, log
from runner import Anchor, Calibration
from sources import Point

CHROMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
SCALE = 2  # device pixels per CSS pixel, for sharp README images
# Everything above the tables: tiles, time chart, per-release bars, metric charts.
PAGE_WIDTH, PAGE_HEIGHT = 1100, 2075
TERMINAL_COLS = 112
VIEWER_ROWS = 30
TERMINAL_BG = "#101418"
TERMINAL_FG = "#d7dde3"
# Stand-in attribute bits, above every real curses attribute.
_ACCENT, _FOCUS, _AMBER, _DIM = 1 << 40, 1 << 41, 1 << 42, 1 << 43


def _chrome() -> str:
    chrome = next((c for c in CHROMES if shutil.which(c)), None)
    if chrome is None:
        raise RuntimeError(f"screenshots need one of: {', '.join(CHROMES)}")
    return chrome


def _capture(url: str, out: Path, width: int, height: int, dark: bool = True, transparent: bool = False) -> None:
    scheme = "0" if dark else "1"  # Blink: 0 = dark, 1 = light
    extra = ["--default-background-color=00000000"] if transparent else []
    subprocess.run(
        [_chrome(), "--headless=new", "--disable-gpu", "--hide-scrollbars", *extra,
         f"--blink-settings=preferredColorScheme={scheme}", f"--window-size={width},{height}",
         f"--force-device-scale-factor={SCALE}", f"--screenshot={out}", url],
        check=True, capture_output=True,
    )
    log(f"wrote {link(out)}")


def page_screenshot(page: Path, out: Path) -> None:
    """Dark-mode screenshot of the top of the page; `?shot` hides the theme button."""
    _capture(page.resolve().as_uri() + "?shot", out, PAGE_WIDTH, PAGE_HEIGHT)


def _xterm_hex(index: int) -> str:
    if index >= 232:
        v = 8 + 10 * (index - 232)
        return f"#{v:02x}{v:02x}{v:02x}"
    levels = [0, 95, 135, 175, 215, 255]
    i = index - 16
    return "#" + "".join(f"{levels[c]:02x}" for c in (i // 36, i // 6 % 6, i % 6))


class _Screen:
    """Just enough of a curses window to record what the TUI draws."""

    def __init__(self, keys: list[int], rows: int):
        self.keys, self.rows, self.frames = list(keys), rows, []
        self.erase()

    def erase(self):
        self.grid = [[(" ", 0)] * TERMINAL_COLS for _ in range(self.rows)]

    def getmaxyx(self):
        return self.rows, TERMINAL_COLS

    def addnstr(self, y, x, text, n, attr=0):
        for i, ch in enumerate(text[:n]):
            if x + i < TERMINAL_COLS:
                self.grid[y][x + i] = (ch, attr)

    def refresh(self):
        self.frames.append([row[:] for row in self.grid])

    def getch(self):
        return self.keys.pop(0)


def _frame_html(grid) -> str:
    x = lambda hex_color: _xterm_hex(tui.Theme._xterm256(hex_color))
    styles = {
        _ACCENT: f"color:{x(tui.Theme.TEAL)}",
        _FOCUS: f"background:{x(tui.Theme.TEAL_BG)};color:{x(tui.Theme.BUTTON_TEXT)}",
        _AMBER: f"color:{x(tui.Theme.AMBER)}",
        _DIM: f"color:{x(tui.Theme.MUTED)}",
        curses.A_BOLD: "font-weight:700",
    }
    lines = []
    for row in grid:
        line = ""
        for ch, attr in row:
            css = ";".join(v for bit, v in styles.items() if attr & bit)
            line += f'<span style="{css}">{html.escape(ch)}</span>' if css else html.escape(ch)
        lines.append(line.rstrip())
    return "\n".join(lines)


def tui_screenshot(out: Path, releases: list[Point], commits: dict[str, list[Point]], cal: Calibration) -> None:
    """Both setup screens, stacked in one terminal-window image."""
    saved = (curses.curs_set, tui.Theme.init, tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim)
    curses.curs_set = lambda *_: None
    tui.Theme.init = classmethod(lambda cls: None)
    tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim = _ACCENT | curses.A_BOLD, _FOCUS | curses.A_BOLD, _AMBER, _DIM
    try:
        # 7 releases spread by perf PRs, PRs "claimed", compare with both, focus back on the first row.
        R, L, U, D = curses.KEY_RIGHT, curses.KEY_LEFT, curses.KEY_UP, curses.KEY_DOWN
        keys = [R, R, D, R, D, D, R, D, L, U, U, U, U, 10]
        points = _Screen(keys, rows=24)
        choice = tui._points_screen(points, releases, commits)
        chosen = tui.pick_evenly(releases, choice.count, choice.spread)
        size = _Screen([10], rows=14)
        tui._size_screen(size, cal, chosen, choice.runs, 0)
    finally:
        (curses.curs_set, tui.Theme.init, tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim) = saved

    _terminal_image(out, [("python3 cps_history.py", points.frames[-1]),
                          ("python3 cps_history.py · after calibration", size.frames[-1])])


def viewer_screenshot(out: Path, settings_key: str) -> None:
    """The results viewer's Overview and Metrics tabs, stacked in one image."""
    import viewer
    from common import load_results

    saved = (tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim)
    tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim = _ACCENT | curses.A_BOLD, _FOCUS | curses.A_BOLD, _AMBER, _DIM
    try:
        v = viewer.Viewer(load_results(), settings_key)
        for _ in range(4):  # select a release mid-chart so the cursor shows
            v.handle(curses.KEY_LEFT)
        frames = []
        for tab in "13":
            v.handle(ord(tab))
            screen = _Screen([], rows=VIEWER_ROWS)
            v.draw(screen)
            frames.append(screen.frames[-1])
    finally:
        tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim = saved
    _terminal_image(out, [("python3 cps_history.py view", frames[0]), ("python3 cps_history.py view · metrics", frames[1])])


def _terminal_image(out: Path, windows: list[tuple[str, list]]) -> None:
    """Stacked terminal windows (title, recorded grid) as one PNG with a transparent background."""
    body = "".join(
        f'<div class="win"><div class="bar"><i></i><i></i><i></i><span>{html.escape(title)}</span></div>'
        f"<pre>{_frame_html(grid)}</pre></div>"
        for title, grid in windows
    )
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
body {{ margin: 0; padding: 18px; background: transparent; }}
.stack {{ display: inline-grid; gap: 16px; }}
body, pre {{ font: 14px/1.3 "DejaVu Sans Mono", "JetBrains Mono", monospace; }}
.win {{ background: {TERMINAL_BG}; color: {TERMINAL_FG}; border-radius: 10px; overflow: hidden;
        box-shadow: 0 6px 24px rgba(0,0,0,.35); }}
.bar {{ background: #1c2228; padding: 8px 12px; display: flex; gap: 7px; align-items: center; color: #8b949e; font-size: 12px; }}
.bar i {{ width: 11px; height: 11px; border-radius: 50%; background: #3a424b; display: inline-block; }}
.bar span {{ margin-left: 8px; }}
pre {{ margin: 0; padding: 4px 14px 10px; }}
</style></head><body><div class="stack">{body}</div></body></html>"""
    rows = sum(len(grid) for _, grid in windows)
    # Each row is 14px × 1.3; each window adds a title bar, padding and the gap.
    height = round(rows * 14 * 1.3) + len(windows) * 66 + 36
    width = round(TERMINAL_COLS * 8.43) + 64  # DejaVu Sans Mono is ~0.6em wide
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False) as tmp:
        tmp.write(page)
    try:
        _capture(Path(tmp.name).as_uri(), out, width, height, transparent=True)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def example_calibration(releases: list[dict], bucket: dict, size: int) -> Calibration | None:
    """Anchors from the measured first/latest release at `size`, standing in for a calibration run."""
    measured = [r for r in releases if bucket.get(r["id"])]
    if not measured:
        return None
    to_anchor = lambda r: Anchor(datetime.fromisoformat(r["date"]).timestamp(),
                                 sorted(x["cps"] for x in bucket[r["id"]])[len(bucket[r["id"]]) // 2], 1.0)
    return Calibration(size=size, anchors=[to_anchor(measured[0]), to_anchor(measured[-1])])


def live_screenshot(out: Path, settings_key: str) -> None:
    """The live dashboard partway through pass 2 of 3, rebuilt from the measured runs at `settings_key`."""
    import live
    from common import load_results
    from runner import Settings

    results = load_results()
    measured = results["runs"].get(settings_key, {})
    releases = [Point(**r) for r in results.get("releases", []) if r["id"] in measured]
    others = [Point(**r) for r in results.get("rivals", {}).values() if r["id"] in measured]
    points = tui.pick_evenly(releases, 7, "prs") + others
    if len(points) < 3:
        return
    runs, current = 3, len(points) // 2 + 1
    # Pass 1 done for every point, pass 2 done before the current point.
    bucket = {p.id: [r for r in measured[p.id] if live.counts(r)][:2 if i < current else 1] for i, p in enumerate(points)}
    settings = Settings(**dict(zip(("size", "window", "seed"), (int(v.split("=")[1]) if i < 2 else v.split("=")[1]
                                                                for i, v in enumerate(settings_key.split(",")[:3])))))
    dash = live.Dashboard(points, runs, settings, bucket, None)
    now = dash.started + 14 * 60
    p = points[current]
    expect = dash._pregen_secs(p) or 10.0
    dash.fields = {"phase": "generating", "point": p.id, "pass_no": 2}
    dash.phase_started = now - expect * 0.6
    dash.cores, dash.others, dash.peak_mb = 13.7, 0.3, 1210.0
    order = [(r, q) for n in range(2) for i, q in enumerate(points) for r in bucket[q.id][n:n + 1]]
    dash.lines = [f"[{datetime.fromisoformat(r['at']).astimezone():%H:%M:%S}] pass {n}/{runs} {q.label:<10} {q.date[:10]}: "
                  f"{r['cps']:8.1f} chunks/s ({r['secs']:.2f}s, {r['cpu_secs'] / r['secs']:.1f} cores, {r['peak_mb']:,.0f} MiB peak)"
                  for (r, q), n in zip(order, [1] * len(points) + [2] * len(points))][-6:]
    saved = (tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim)
    tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim = _ACCENT | curses.A_BOLD, _FOCUS | curses.A_BOLD, _AMBER, _DIM
    try:
        screen = _Screen([], rows=26)
        dash.draw(screen, now)
    finally:
        tui.Theme.accent, tui.Theme.focus, tui.Theme.amber, tui.Theme.dim = saved
    _terminal_image(out, [("python3 cps_history.py · benchmarking", screen.frames[-1])])
