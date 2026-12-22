"""Interactive setup screens (curses): pick data points, then size or time budget."""

from __future__ import annotations

import curses
from dataclasses import dataclass

from rivals import COMPARE_CHOICES, TICKING_CHOICES
from runner import Calibration
from sources import EST_BUILD_SECS, PR_SCOPES, SPREADS, Point, pick_evenly, shipped_perf_prs, step_prs

MIN_SIZE, MAX_SIZE = 17, 301
FIRST_RUN_TARGET_SECS = 60
QUICK_MIN_SIZE = 33  # below this the dependency border dominates and runs are noisy
BUDGET_MINUTES = [1, 2, 3, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 360, 480, 720]
COMPARE_NOTES = {
    "off": "Horizon and Pumpkin: their latest releases, same square and seed",
    "horizon": "uses your own Minecraft files (official launcher or Prism), prepared once: ~1 min, ~1 GB",
    "pumpkin": "a ~30 MB download; its pregen's end is read from its CPU use",
    "both": "Horizon needs your own Minecraft files, prepared once: ~1 min, ~1 GB",
}
TICKING_NOTES = {
    "off": "/tick freeze first, like Steel, whose pregen runs before its game loop",
    "on": "their game keeps ticking while they generate",
    "both": "each other server twice: frozen, then ticking",
}
HELP = "↑↓ move · ←→ change · PgUp/PgDn big step · space toggle · enter continue · q quit"


class Cancelled(Exception):
    pass


@dataclass
class PointChoice:
    count: int
    runs: int
    pr_scope: str  # one of sources.PR_SCOPES
    spread: str = "time"  # one of sources.SPREADS
    compare: str = "off"  # one of rivals.COMPARE_CHOICES
    ticking: str = "off"  # one of rivals.TICKING_CHOICES


@dataclass
class SizeChoice:
    size: int
    budget_minutes: int | None  # set when the size came from a time budget


def duration(secs: float) -> str:
    secs = int(round(secs))
    if secs < 60:
        return f"{secs}s"
    h, m = divmod(secs // 60, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


class Theme:
    """Steel's palette (steelmc.dev) mapped to the terminal's nearest colors.

    Uses the terminal's own background; never redefines terminal colors.
    """

    TEAL = "#00d5be"  # teal-400: the "MC" in the SteelMC wordmark
    TEAL_BG = "#22c4a8"  # the site's teal/emerald button, for the focused value
    BUTTON_TEXT = "#022f2e"  # teal-950, dark text on the button
    AMBER = "#ffb900"  # amber-400 highlight
    MUTED = "#7aa9a3"  # muted teal-gray for hints

    accent = curses.A_BOLD
    focus = curses.A_REVERSE
    amber = curses.A_BOLD
    dim = curses.A_DIM

    @staticmethod
    def _xterm256(hex_color: str) -> int:
        """Nearest xterm-256 index (6x6x6 cube or gray ramp) to an sRGB hex color."""
        r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
        levels = [0, 95, 135, 175, 215, 255]
        nearest = lambda v: min(range(6), key=lambda i: abs(levels[i] - v))
        ci = [nearest(v) for v in (r, g, b)]
        cube = 16 + 36 * ci[0] + 6 * ci[1] + ci[2]
        cube_rgb = [levels[i] for i in ci]
        gray_i = max(0, min(23, round((sum((r, g, b)) / 3 - 8) / 10)))
        gray_v = 8 + 10 * gray_i
        dist = lambda c: sum((x - y) ** 2 for x, y in zip(c, (r, g, b)))
        return cube if dist(cube_rgb) <= dist([gray_v] * 3) else 232 + gray_i

    @classmethod
    def init(cls) -> None:
        if not curses.has_colors():
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        if curses.COLORS >= 256:
            c = cls._xterm256
            teal, teal_bg, button_text, amber, muted = (c(cls.TEAL), c(cls.TEAL_BG), c(cls.BUTTON_TEXT),
                                                        c(cls.AMBER), c(cls.MUTED))
        else:
            teal, teal_bg, button_text, amber, muted = (curses.COLOR_CYAN, curses.COLOR_CYAN, curses.COLOR_BLACK,
                                                        curses.COLOR_YELLOW, curses.COLOR_WHITE)
        curses.init_pair(1, teal, bg)
        curses.init_pair(2, button_text, teal_bg)
        curses.init_pair(3, amber, bg)
        curses.init_pair(4, muted, bg)
        cls.accent = curses.color_pair(1) | curses.A_BOLD
        cls.focus = curses.color_pair(2) | curses.A_BOLD
        cls.amber = curses.color_pair(3)
        cls.dim = curses.color_pair(4) if curses.COLORS >= 256 else curses.A_DIM


def _put(win, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if 0 <= y < h and x < w:
        try:
            win.addnstr(y, x, text, max(0, w - x - 1), attr)
        except curses.error:
            pass


def _row(win, y: int, focused: bool, label: str, value: str, note: str = "") -> None:
    if focused:
        _put(win, y, 2, "›", Theme.accent)
    _put(win, y, 4, f"{label:<18}", curses.A_BOLD if focused else 0)
    _put(win, y, 23, f" {value} ", Theme.focus if focused else 0)
    _put(win, y, 25 + len(value) + 2, note, Theme.dim)


def _timeline(win, y: int, releases: list[Point], chosen: list[Point]) -> None:
    from datetime import datetime

    h, w = win.getmaxyx()
    width = max(20, min(w - 6, 90))
    times = [datetime.fromisoformat(p.date).timestamp() for p in releases]
    t0, t1 = times[0], times[-1]
    bar = ["─"] * width
    picked = {p.id for p in chosen}
    for p, t in zip(releases, times):
        i = round((t - t0) / ((t1 - t0) or 1) * (width - 1))
        if p.id in picked:
            bar[i] = "●"
        elif bar[i] == "─":
            bar[i] = "┼" if p.prs else "·"
    style = {"●": Theme.accent, "┼": Theme.amber}
    for i, ch in enumerate(bar):
        _put(win, y, 3 + i, ch, style.get(ch, Theme.dim))
    first, last = releases[0], releases[-1]
    _put(win, y + 1, 3, f"{first.label} {first.date[:10]}  (first release after parity with PREGEN_SIZE)", Theme.dim)
    right = f"{last.label} {last.date[:10]}"
    _put(win, y + 2, max(3, 3 + width - len(right)), right, Theme.dim)


def _points_screen(stdscr, releases: list[Point], commits: dict[str, list[Point]]) -> PointChoice:
    curses.curs_set(0)
    Theme.init()
    count, spread_i, runs, scope_i, compare_i, ticking_i, focus = min(5, len(releases)), 0, 2, 0, 0, 0, 0
    rows = 6
    total_prs = sum(len(prs) for prs in shipped_perf_prs(releases)[1:])
    while True:
        spread = SPREADS[spread_i]
        chosen = pick_evenly(releases, count, spread)
        steps = step_prs(releases, chosen)
        stdscr.erase()
        _put(stdscr, 1, 2, "SteelMC worldgen CPS history", Theme.accent)
        _put(stdscr, 2, 2, "From the first release after vanilla worldgen parity to the latest release.", Theme.dim)
        _timeline(stdscr, 4, releases, chosen)
        _row(stdscr, 8, focus == 0, "Data points", f"◀ {count} / {len(releases)} releases ▶", "first and latest always included")
        if spread == "time":
            spread_note = "even gaps in time"
        else:
            spread_note = f"about {total_prs / max(1, count - 1):.1f} perf PRs per step ({total_prs} shipped after {releases[0].label})"
        _row(stdscr, 9, focus == 1, "Spread", "◀ over time ▶" if spread == "time" else "◀ by perf PRs ▶", spread_note)
        _row(stdscr, 10, focus == 2, "Runs per point", f"◀ {runs} ▶", "median is reported")
        scope = PR_SCOPES[scope_i]
        if scope == "off":
            pr_note = "per-PR before/after needs local builds; releases need none"
        else:
            todo = [c for c in commits[scope] if not c.ready]
            what = "PRs that reported a CPS gain" if scope == "claimed" else "every perf PR"
            pr_note = f"{what}: {len(commits[scope])} commits, {len(todo)} to build (~{duration(len(todo) * EST_BUILD_SECS)})"
        _row(stdscr, 11, focus == 3, "Individual PRs", f"◀ {scope} ▶", pr_note)
        compare = COMPARE_CHOICES[compare_i]
        _row(stdscr, 12, focus == 4, "Compare with", f"◀ {compare} ▶", COMPARE_NOTES[compare])
        ticking = TICKING_CHOICES[ticking_i]
        _row(stdscr, 13, focus == 5, "Others tick", f"◀ {ticking} ▶",
             TICKING_NOTES[ticking] if compare != "off" else "only with Compare with")
        _put(stdscr, 15, 2, "Selected releases", curses.A_BOLD)
        x = 22
        for mark, attr, text in (("●", Theme.accent, "selected"), ("┼", Theme.amber, "ships a CPS PR"), ("·", Theme.dim, "other release")):
            _put(stdscr, 15, x, mark, attr)
            _put(stdscr, 15, x + 2, text, Theme.dim)
            x += len(text) + 6
        width = stdscr.getmaxyx()[1]
        for i, (p, prs) in enumerate(zip(chosen, steps)):
            _put(stdscr, 16 + i, 4, f"{p.label:<10} {p.date[:10]}")
            if i == 0:
                continue
            _put(stdscr, 16 + i, 27, f"+{len(prs):<3}", Theme.dim)
            listed = " ".join(f"#{n}" for n in prs)
            room = width - 33
            if len(listed) > room:
                listed = listed[:max(0, room - 1)].rsplit(" ", 1)[0] + " …"
            _put(stdscr, 16 + i, 32, listed, Theme.amber)
        _put(stdscr, stdscr.getmaxyx()[0] - 1, 2, HELP, Theme.dim)
        stdscr.refresh()

        key = stdscr.getch()
        step = 5 if key in (curses.KEY_PPAGE, curses.KEY_NPAGE) else 1
        sign = 1 if key in (curses.KEY_RIGHT, curses.KEY_PPAGE, ord("l")) else -1 if key in (curses.KEY_LEFT, curses.KEY_NPAGE, ord("h")) else 0
        if key in (ord("q"), 27):
            raise Cancelled
        if key in (curses.KEY_UP, ord("k")):
            focus = (focus - 1) % rows
        elif key in (curses.KEY_DOWN, ord("j"), 9):
            focus = (focus + 1) % rows
        elif key in (10, 13, curses.KEY_ENTER):
            return PointChoice(count, runs, PR_SCOPES[scope_i], spread, compare, TICKING_CHOICES[ticking_i])
        elif focus == 0 and sign:
            count = max(2, min(len(releases), count + sign * step))
        elif focus == 1 and (sign or key == ord(" ")):
            spread_i = (spread_i + (sign or 1)) % len(SPREADS)
        elif focus == 2 and sign:
            runs = max(1, min(10, runs + sign * step))
        elif focus == 3 and (sign or key == ord(" ")):
            scope_i = (scope_i + (sign or 1)) % len(PR_SCOPES)
        elif focus == 4 and (sign or key == ord(" ")):
            compare_i = (compare_i + (sign or 1)) % len(COMPARE_CHOICES)
        elif focus == 5 and (sign or key == ord(" ")):
            ticking_i = (ticking_i + (sign or 1)) % len(TICKING_CHOICES)


def _size_screen(stdscr, cal: Calibration, points: list[Point], runs: int, builds: int, done_at=None) -> SizeChoice:
    """`done_at(size)` returns {point id: runs already recorded at that size}, for resuming."""
    curses.curs_set(0)
    Theme.init()
    done_at = done_at or (lambda size: {})
    build_secs = builds * EST_BUILD_SECS
    fits = lambda budget: cal.largest_size_within(budget - build_secs, points, runs, MIN_SIZE, MAX_SIZE, done_at)
    # Default: whatever finishes in about a minute, so a first run is quick.
    size = max(fits(FIRST_RUN_TARGET_SECS) or MIN_SIZE, QUICK_MIN_SIZE)
    mode, budget_i, focus = 0, BUDGET_MINUTES.index(10), 1
    oldest, latest = cal.anchors[0], cal.anchors[-1]
    while True:
        stdscr.erase()
        _put(stdscr, 1, 2, "Region size", Theme.accent)
        cal_line = f"Calibrated at {cal.size}×{cal.size}: latest {latest.cps:,.0f} chunks/s"
        if len(cal.anchors) > 1:
            cal_line += f", oldest {oldest.cps:,.0f}; releases in between interpolated by date"
        _put(stdscr, 2, 2, cal_line, Theme.dim)
        _row(stdscr, 4, focus == 0, "Choose by", "◀ fixed size ▶" if mode == 0 else "◀ time budget ▶")
        if mode == 1:
            budget = BUDGET_MINUTES[budget_i] * 60
            fit = fits(budget)
            _row(stdscr, 5, focus == 1, "Time budget", f"◀ {duration(budget)} ▶", "includes builds" if builds else "")
            if fit is None:
                _put(stdscr, 7, 4, f"Too short: even {MIN_SIZE}×{MIN_SIZE} does not fit. Raise the budget or go back and pick fewer points.", Theme.amber | curses.A_BOLD)
            else:
                size = fit
                _put(stdscr, 7, 4, "Largest region that fits: ")
                _put(stdscr, 7, 30, f"{size}×{size}", Theme.accent)
                _put(stdscr, 7, 31 + len(f"{size}×{size}"), f"({size * size:,} chunks per run)", Theme.dim)
        else:
            _row(stdscr, 5, focus == 1, "Region size", f"◀ {size}×{size} ▶", f"{size * size:,} chunks per run")
        done = done_at(size)
        run_total = cal.plan_secs(points, size, runs, done)
        have = sum(min(runs, done.get(p.id, 0)) for p in points)
        _put(stdscr, 9, 4, f"{len(points)} points × {runs} runs = ~{duration(run_total)} of benchmarking (cooldowns included)")
        if have:
            _put(stdscr, 9, 4, f"{len(points)} points × {runs} runs: {have} already recorded at {size}×{size}, "
                 f"~{duration(run_total)} for the other {len(points) * runs - have} (cooldowns included)")
        if builds:
            _put(stdscr, 10, 4, f"+ {builds} commit builds at ~{duration(EST_BUILD_SECS)} each = ~{duration(build_secs)}  (total ~{duration(run_total + build_secs)})")
        if size < 33:
            _put(stdscr, 12, 4, "Below 33×33 most of the work is the dependency border and short runs are noisy.", Theme.amber)
        elif size >= 101:
            _put(stdscr, 12, 4, "101×101 matches the steelmc.dev benchmark page. Throughput drops past it on this kind of machine.", Theme.dim)
        _put(stdscr, stdscr.getmaxyx()[0] - 1, 2, HELP, Theme.dim)
        stdscr.refresh()

        key = stdscr.getch()
        big = key in (curses.KEY_PPAGE, curses.KEY_NPAGE)
        sign = 1 if key in (curses.KEY_RIGHT, curses.KEY_PPAGE, ord("l")) else -1 if key in (curses.KEY_LEFT, curses.KEY_NPAGE, ord("h")) else 0
        if key in (ord("q"), 27):
            raise Cancelled
        if key in (curses.KEY_UP, curses.KEY_DOWN, ord("j"), ord("k"), 9):
            focus = 1 - focus
        elif key in (10, 13, curses.KEY_ENTER):
            if mode == 1 and fits(BUDGET_MINUTES[budget_i] * 60) is None:
                continue
            return SizeChoice(size, BUDGET_MINUTES[budget_i] if mode == 1 else None)
        elif focus == 0 and (sign or key == ord(" ")):
            mode = 1 - mode
        elif focus == 1 and sign and mode == 0:
            size = max(MIN_SIZE, min(MAX_SIZE, size + sign * (20 if big else 2)))
        elif focus == 1 and sign and mode == 1:
            budget_i = max(0, min(len(BUDGET_MINUTES) - 1, budget_i + sign * (3 if big else 1)))


def choose_points(releases: list[Point], commits: dict[str, list[Point]]) -> PointChoice:
    return curses.wrapper(_points_screen, releases, commits)


def choose_size(cal: Calibration, points: list[Point], runs: int, builds: int, done_at=None) -> SizeChoice:
    return curses.wrapper(_size_screen, cal, points, runs, builds, done_at)
