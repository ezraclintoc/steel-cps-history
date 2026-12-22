"""Live dashboard while benchmarking: progress, the run in flight, results so far and the log.

`python3 cps_history.py --plain` (or output that isn't a terminal) keeps plain log lines instead.
"""

from __future__ import annotations

import curses
import os
import signal
import statistics
import sys
import time
from typing import Callable

import common
from runner import (BUSY_CORES, Calibration, RUN_FORMAT, Settings, _own_cpu_secs, _system_busy_secs, cooldown_for,
                    is_clean, tree_cpu_secs, tree_peak_mb)
from sources import Point
from tui import Theme, _put, duration

REDRAW_SECS = 0.25
SAMPLE_SECS = 1.0  # how often the server's CPU and memory are read for the "Now" line
CONFIRM_SECS = 3.0  # a second q within this long stops
MIN_COLS, MIN_ROWS = 60, 16
MIN_LOG_ROWS = 4
BLOCKS = " ▏▎▍▌▋▊▉█"
PHASES = {
    "preparing": "preparing",
    "waiting": "waiting for other programs to go quiet",
    "starting": "starting the server",
    "generating": "generating",
    "cooling": "cooling down",
}


def counts(run: dict) -> bool:
    """Runs that count toward the plan: current format and not noisy."""
    return run.get("format", 1) >= RUN_FORMAT and is_clean(run)


def bar(fraction: float, width: int) -> str:
    """`fraction` of `width` cells in eighth blocks, padded with spaces."""
    eighths = round(max(0.0, min(1.0, fraction)) * width * 8)
    full, part = divmod(eighths, 8)
    return ("█" * full + (BLOCKS[part] if part else "")).ljust(width)


class Dashboard(common.Reporter):
    """Curses reporter for the measuring phase; on exit, the log is printed so the scrollback keeps it."""

    live = True

    def __init__(self, points: list[Point], runs: int, settings: Settings, bucket: dict, cal: Calibration | None):
        self.points, self.runs, self.settings, self.bucket, self.cal = points, runs, settings, bucket, cal
        self.lines: list[str] = []
        self.fields: dict = {}
        self.failed: set[str] = set()
        self.started = time.monotonic()
        self.phase_started = self.started
        self.win = None
        self.last_draw = 0.0
        self.confirm_until = 0.0
        self.sample: tuple[float, float, float, float] | None = None  # time, server CPU, system busy, own CPU
        self.cores = self.others = self.peak_mb = None
        self._prev: common.Reporter | None = None

    # -- Reporter -------------------------------------------------------------------------------

    def log(self, line: str) -> None:
        self.lines.append(line)
        self.poll(force=True)

    def status(self, **fields) -> None:
        if "failed" in fields:
            self.failed.add(fields.pop("failed"))
        if "phase" in fields and fields["phase"] != self.fields.get("phase"):
            self.phase_started = time.monotonic()
            self.fields.pop("detail", None)
        if fields.get("pid") != self.fields.get("pid"):
            self.sample, self.cores, self.others, self.peak_mb = None, None, None, None
        if fields.get("point") and fields["point"] != self.fields.get("point"):
            self.failed.discard(fields["point"])
        self.fields.update(fields)

    def poll(self, force: bool = False) -> None:
        if self.win is None:
            return
        while (key := self.win.getch()) != -1:
            if key in (ord("q"), ord("Q")):
                if time.monotonic() < self.confirm_until:
                    signal.signal(signal.SIGINT, signal.SIG_IGN)  # like Ctrl+C: let cleanup finish
                    raise KeyboardInterrupt
                self.confirm_until = time.monotonic() + CONFIRM_SECS
                force = True
            elif key == curses.KEY_RESIZE:
                force = True
        now = time.monotonic()
        if force or now - self.last_draw >= REDRAW_SECS:
            self._sample(now)
            self.draw(self.win, now)
            self.last_draw = now

    def sleep(self, secs: float) -> None:
        until = time.monotonic() + secs
        while (left := until - time.monotonic()) > 0:
            time.sleep(min(0.1, left))
            self.poll()

    def __enter__(self) -> "Dashboard":
        self.win = curses.initscr()
        curses.noecho()
        curses.cbreak()
        self.win.keypad(True)
        self.win.nodelay(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        Theme.init()
        self._prev = common.use_reporter(self)
        self.poll(force=True)
        return self

    def __exit__(self, *_exc) -> None:
        common.use_reporter(self._prev)
        self.win.keypad(False)
        curses.nocbreak()
        curses.echo()
        curses.endwin()
        self.win = None
        for line in self.lines:
            print(line)
        sys.stdout.flush()

    # -- Numbers --------------------------------------------------------------------------------

    def _sample(self, now: float) -> None:
        pid = self.fields.get("pid")
        if not pid or (self.sample and now - self.sample[0] < SAMPLE_SECS):
            return
        cpu, system, own = tree_cpu_secs(pid), _system_busy_secs(), _own_cpu_secs()
        if cpu is None or system is None:
            return
        if self.sample:
            t0, cpu0, system0, own0 = self.sample
            dt = now - t0
            self.cores = (cpu - cpu0) / dt
            self.others = max(0.0, (system - system0 - (cpu - cpu0) - (own - own0)) / dt)
        self.peak_mb = tree_peak_mb(pid)
        self.sample = (now, cpu, system, own)

    def _counted(self, point: Point) -> list[dict]:
        return [r for r in self.bucket.get(point.id, []) if counts(r)]

    def _pregen_secs(self, point: Point) -> float | None:
        """Expected pregen length: this point's earlier runs, else the calibration."""
        if done := self._counted(point):
            return statistics.median(r["secs"] for r in done)
        if self.cal is not None:
            return self.cal.pregen_secs(point, self.settings.size)
        return None

    def _run_secs(self, point: Point) -> float | None:
        """Expected wall time of one more run, cooldown included."""
        if done := self._counted(point):
            secs = statistics.median(r["secs"] for r in done)
            return statistics.median(r.get("wall", secs) for r in done) + cooldown_for(secs)
        if self.cal is not None:
            return self.cal.run_secs(point, self.settings.size)
        return None

    def _remaining(self) -> tuple[int, int, float | None]:
        """(runs done, runs planned, seconds left or None while unknown)."""
        done = planned = 0
        left, known = 0.0, []
        for p in self.points:
            if p.id in self.failed:
                continue
            have = min(self.runs, len(self._counted(p)))
            done, planned = done + have, planned + self.runs
            if have < self.runs:
                known.append((self.runs - have, self._run_secs(p)))
        guesses = [s for _, s in known if s is not None]
        fallback = statistics.mean(guesses) if guesses else None
        for n, secs in known:
            secs = secs if secs is not None else fallback
            if secs is None:
                return done, planned, None
            left += n * secs
        if self.fields.get("phase") in ("starting", "generating", "cooling") and left:
            left = max(0.0, left - (time.monotonic() - self.phase_started))
        return done, planned, left

    # -- Drawing --------------------------------------------------------------------------------

    def draw(self, win, now: float) -> None:
        win.erase()
        h, w = win.getmaxyx()
        if w < MIN_COLS or h < MIN_ROWS:
            _put(win, 0, 0, f"Make the terminal at least {MIN_COLS}×{MIN_ROWS} to see the dashboard.")
            _put(win, 1, 0, "Benchmarking continues; q q or Ctrl+C stops.", Theme.dim)
            win.refresh()
            return
        y = self._header(win, w, now)
        y = self._now(win, y + 1, w, now)
        log_rows = max(MIN_LOG_ROWS, min(len(self.lines), h - y - 4 - len(self.points)))
        table_rows = h - y - 3 - log_rows
        y = self._table(win, y + 1, w, table_rows)
        self._log(win, y + 1, w, h - 2 - (y + 1))
        if now < self.confirm_until:
            _put(win, h - 1, 2, "Press q again to stop. The run in progress is thrown away; finished runs are saved.",
                 Theme.amber)
        else:
            _put(win, h - 1, 2, "q stop (finished runs are saved) · Ctrl+C also stops", Theme.dim)
        win.refresh()

    def _header(self, win, w: int, now: float) -> int:
        s = self.settings
        pass_no = self.fields.get("pass_no")
        title = f"{s.size}×{s.size} chunks · seed {s.seed} · {self.runs} run{'s' * (self.runs != 1)} each"
        if pass_no:
            title += f" · pass {pass_no} of {self.runs}"
        _put(win, 0, 2, "Steel CPS history", Theme.accent)
        _put(win, 0, 21, title)
        done, planned, left = self._remaining()
        label = f"{done} of {planned} runs · {duration(now - self.started)} elapsed" + (
            "" if done >= planned else " · estimating time left" if left is None
            else " · almost done" if left < 30 else f" · about {duration(left)} left")
        width = max(10, w - len(label) - 5)
        self._bar(win, 1, 2, done / planned if planned else 1.0, width, Theme.accent)
        _put(win, 1, 3 + width, label, Theme.dim)
        return 2

    def _now(self, win, y: int, w: int, now: float) -> int:
        phase = self.fields.get("phase")
        point = next((p for p in self.points if p.id == self.fields.get("point")), None)
        _put(win, y, 2, "Now", curses.A_BOLD)
        if phase is None or point is None and phase != "preparing":
            _put(win, y, 8, "between runs", Theme.dim)
            return y + 3
        elapsed = now - self.phase_started
        name = f"{point.label} · {point.date[:10]}" if point else ""
        text = PHASES.get(phase, phase)
        x = 8
        if name:
            _put(win, y, x, name, Theme.accent if point.is_steel else Theme.amber)
            x += len(name) + 3
        if phase == "cooling":
            text += f" {max(0.0, self.fields.get('until', now) - now):.0f}s"
        elif phase in ("starting", "generating"):
            text += f" {elapsed:.1f}s"
        _put(win, y, x, text)
        if phase == "generating" and point and (expect := self._pregen_secs(point)):
            width = min(30, w - 40)
            self._bar(win, y + 1, 8, elapsed / expect, width, Theme.accent if point.is_steel else Theme.amber)
            _put(win, y + 1, 9 + width, f"about {expect:.0f}s expected", Theme.dim)
        stats = []
        if phase in ("starting", "generating"):
            if self.cores is not None:
                stats.append(f"server {self.cores:.1f} cores")
            if self.peak_mb is not None:
                stats.append(f"peak {self.peak_mb:,.0f} MiB")
            if self.others is not None:
                stats.append(f"others {self.others:.1f} cores")
        if detail := self.fields.get("detail"):
            stats.append(detail)
        busy = self.others is not None and self.others > BUSY_CORES
        _put(win, y + 2, 8, " · ".join(stats), Theme.amber if busy else Theme.dim)
        return y + 3

    @staticmethod
    def _bar(win, y: int, x: int, fraction: float, width: int, attr: int) -> None:
        """A progress bar on a dim track."""
        filled = bar(fraction, width).rstrip()
        _put(win, y, x, filled, attr)
        _put(win, y, x + len(filled), "─" * (width - len(filled)), Theme.dim)

    def _table(self, win, y: int, w: int, rows: int) -> int:
        dots_w = max(self.runs, 4)
        _put(win, y, 2, f"  {'Point':<18}{'Date':<12}{'Runs':<{dots_w + 2}}{'chunks/s':>9}", Theme.dim)
        medians = {p.id: statistics.median(r["cps"] for r in runs) for p in self.points if (runs := self._counted(p))}
        top = max(medians.values(), default=0.0)
        bar_x = 2 + 2 + 18 + 12 + dots_w + 2 + 9 + 2
        bar_w = max(0, min(40, w - bar_x - 2))
        current = self.fields.get("point")
        idx = next((i for i, p in enumerate(self.points) if p.id == current), 0)
        rows = max(1, rows - 1)
        first = 0 if len(self.points) <= rows else max(0, min(idx - rows // 2, len(self.points) - rows))
        shown = self.points[first:first + rows]
        for i, p in enumerate(shown):
            row = y + 1 + i
            if first and i == 0 or first + rows < len(self.points) and i == len(shown) - 1:
                _put(win, row, 4, "⋮", Theme.dim)
                continue
            attr = Theme.accent if p.is_steel else Theme.amber
            if p.id == current:
                _put(win, row, 2, "›", Theme.accent)
            _put(win, row, 4, f"{p.label[:17]:<18}", curses.A_BOLD if p.id == current else 0)
            _put(win, row, 22, p.date[:10], Theme.dim)
            recorded = [r for r in self.bucket.get(p.id, []) if r.get("format", 1) >= RUN_FORMAT]
            clean = sum(map(is_clean, recorded))
            dots = "●" * min(clean, self.runs) + "·" * max(0, self.runs - clean)
            _put(win, row, 34, dots, attr)
            if noisy := len(recorded) - clean:
                _put(win, row, 34 + len(dots) + 1, f"+{noisy}", Theme.amber)
            if p.id in self.failed:
                _put(win, row, 36 + dots_w, "   failed", Theme.amber)
            elif p.id in medians:
                _put(win, row, 36 + dots_w, f"{medians[p.id]:9,.1f}")
                if bar_w:
                    _put(win, row, bar_x, bar(medians[p.id] / top, bar_w).rstrip(), attr)
        return y + 1 + len(shown)

    def _log(self, win, y: int, w: int, rows: int) -> None:
        if rows < 2:
            return
        _put(win, y, 2, "Log", Theme.dim)
        _put(win, y, 6, "─" * max(0, w - 9), Theme.dim)
        lines = [part for line in self.lines for part in line.splitlines()][-(rows - 1):]
        for i, line in enumerate(lines):
            _put(win, y + 1 + i, 2, line, Theme.amber if "noisy" in line or "failed" in line or "SKIP" in line else 0)


def reporter_for(plain: bool, points: list[Point], runs: int, settings: Settings, bucket: dict,
                 cal: Calibration | None) -> Callable[[], object]:
    """A context manager factory: the dashboard in a terminal, else plain log lines."""
    import contextlib

    tty = sys.stdout.isatty() and sys.stdin.isatty() and os.environ.get("TERM", "dumb") != "dumb"
    if plain or not tty:
        return contextlib.nullcontext
    return lambda: Dashboard(points, runs, settings, bucket, cal)
