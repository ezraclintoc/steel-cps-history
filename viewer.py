"""Terminal results viewer (curses): the web page's charts and tables, in five tabs.

Charts are drawn with braille dots (2×4 per cell), so a line gets 2× the horizontal and
4× the vertical resolution of the character grid. One release selection is shared by
the Overview, Metrics and Releases tabs.
"""

from __future__ import annotations

import curses
import math
import shutil
import subprocess
import webbrowser
from datetime import datetime

import render
from common import load_results
from tui import Theme, _put

TABS = ("Overview", "Steps", "Metrics", "Releases", "PRs", "Compare")
REPO = "https://github.com/Steel-Foundation/SteelMC"
MIN_COLS, MIN_ROWS = 72, 20
HELP = "1-6 tabs · ←→ release · ↑↓ scroll · s settings · o browser · q quit"
METRIC_MIN_ROWS = 8  # one metric chart: title, labels row, 5 plot rows, months
# (key, title, unit, digits, note); "cores" gets the thread count as its ceiling.
METRICS = (
    ("cps_per_cpu", "Chunks per CPU-second", "chunks/CPU-s", 1, "higher is better"),
    ("cores", "Cores busy during pregen", "cores", 1, "of {threads} threads"),
    ("peak_mb", "Peak memory", "MiB", 0, "lower is better"),
    ("startup", "Startup time", "s", 2, "lower is better"),
)
CLAIM_LABEL = {"cps": "CPS gain", "partial": "partial", "none": "none", "milestone": "version bump"}
PADDING_DAYS = 3  # past the latest point, like the page
BRAILLE_BASE = 0x2800
# Dot bit for (column, row) inside one braille cell of 2 columns × 4 rows.
BRAILLE_BITS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def _num(v, digits: int = 0) -> str:
    return "—" if v is None else f"{v:,.{digits}f}"


def _pct(v) -> str:
    return "—" if v is None else f"{'+' if v > 0 else '−' if v < 0 else ''}{abs(v):.1f}%"


def _day(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%b %-d, %Y")


def nice_ticks(lo: float, hi: float, count: int) -> list[float]:
    """Round tick values whose outermost ticks enclose [lo, hi] (same rule as the page)."""
    span = (hi - lo) or 1
    raw = span / count
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start, end = math.floor(lo / step + 1e-9), math.ceil(hi / step - 1e-9)
    return [round(i * step, 10) for i in range(start, end + 1)]


class Braille:
    """A dot canvas; (0, 0) is the top-left dot."""

    def __init__(self, cols: int, rows: int):
        self.cols, self.rows = cols, rows
        self.cells = [[0] * cols for _ in range(rows)]

    def dot(self, x: int, y: int) -> None:
        cx, cy = x // 2, y // 4
        if 0 <= cx < self.cols and 0 <= cy < self.rows:
            self.cells[cy][cx] |= BRAILLE_BITS[x % 2][y % 4]

    def line(self, x0: int, y0: int, x1: int, y1: int) -> None:
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        for i in range(steps + 1):
            self.dot(round(x0 + (x1 - x0) * i / steps), round(y0 + (y1 - y0) * i / steps))

    def char(self, cx: int, cy: int) -> str | None:
        bits = self.cells[cy][cx]
        return chr(BRAILLE_BASE + bits) if bits else None


def chart(win, top: int, left: int, width: int, height: int, points: list[tuple[float, float, str]],
          t0: float, t1: float, refs: list[tuple[float, str]], selected: str | None, digits: int,
          ceiling: float | None = None, extra: list[tuple[float, float]] = (),
          levels: list[tuple[float, str]] = ()) -> None:
    """Line chart of (timestamp, value, id) points in a width×height box.

    Row `top` holds reference-line labels, the last row month labels; `extra` points are
    drawn as amber dots without a line (PR commits); `levels` (value, name) are dotted
    rows across the chart for the other servers.
    """
    if not points or height < 4:
        return
    levels = [(v, name) for v, name in levels if v is not None]
    peak = max(v for _, v, _ in points + [(0, v, "") for _, v in extra] + [(0, v, "") for v, _ in levels])
    if ceiling and ceiling >= peak:
        ticks = [ceiling * i / 4 for i in range(5)]
    else:
        ticks = nice_ticks(0, peak, max(2, min(5, (height - 2) // 2)))
    vmax = ticks[-1] or 1
    tick_digits = 0 if all(t == int(t) for t in ticks) else 1
    label_w = max(len(_num(t, tick_digits)) for t in ticks)
    plot_left, plot_top = left + label_w + 2, top + 1
    level_text = [f"{name} {_num(v, digits)}" for v, name in levels]
    right_w = max([8] + [len(t) + 3 for t in level_text])  # the last value's and the levels' labels
    plot_w, plot_h = width - label_w - 2 - right_w, height - 2
    if plot_w < 10:
        return
    canvas = Braille(plot_w, plot_h)
    X = lambda t: round((t - t0) / ((t1 - t0) or 1) * (plot_w * 2 - 1))
    Y = lambda v: round((plot_h * 4 - 1) * (1 - v / vmax))
    dots = [(X(t), Y(v)) for t, v, _ in points]
    for a, b in zip(dots, dots[1:]):
        canvas.line(*a, *b)
    for x, y in dots:
        canvas.dot(x, y)

    # Label every tick that has a row to itself; short charts keep every other one.
    last_row = None
    for t in reversed(ticks):
        row = plot_top + min(plot_h - 1, Y(t) // 4)
        if last_row is not None and row - last_row < 2:
            continue
        last_row = row
        _put(win, row, left, _num(t, tick_digits).rjust(label_w), Theme.dim)
        for cx in range(0, plot_w, 3):
            _put(win, row, plot_left + cx, "·", Theme.dim)
    for t, label in refs:
        cx = X(t) // 2
        if 0 <= cx < plot_w:
            for cy in range(plot_h):
                _put(win, plot_top + cy, plot_left + cx, "┊", Theme.dim)
            _put(win, top, plot_left + cx, label, Theme.dim)
    level_rows = [plot_top + min(plot_h - 1, Y(v) // 4) for v, _ in levels]
    for row in level_rows:
        _put(win, row, plot_left, "┈" * plot_w, Theme.dim)
    sel_i = next((i for i, p in enumerate(points) if p[2] == selected), None)
    if sel_i is not None:
        for cy in range(plot_h):
            _put(win, plot_top + cy, plot_left + dots[sel_i][0] // 2, "│", Theme.dim)
    for cy in range(plot_h):
        for cx in range(plot_w):
            if ch := canvas.char(cx, cy):
                _put(win, plot_top + cy, plot_left + cx, ch, Theme.accent)
    for t, v in extra:
        _put(win, plot_top + min(plot_h - 1, Y(v) // 4), plot_left + X(t) // 2, "•", Theme.amber | curses.A_BOLD)
    if sel_i is not None:
        x, y = dots[sel_i]
        _put(win, plot_top + y // 4, plot_left + x // 2, "●", Theme.amber | curses.A_BOLD)
    last_x, last_y = dots[-1]
    _put(win, plot_top + last_y // 4, plot_left + last_x // 2 + 2, _num(points[-1][1], digits), curses.A_BOLD)
    taken = {plot_top + last_y // 4}
    for row, _, text in sorted(zip(level_rows, [-v for v, _ in levels], level_text)):
        while row in taken:  # one label per row; move down past the others
            row += 1
        taken.add(row)
        _put(win, row, plot_left + plot_w + 2, text, Theme.dim)

    # Month labels, skipping any that would touch the previous one.
    d = datetime.fromtimestamp(t0)
    d = d.replace(day=1, month=d.month % 12 + 1, year=d.year + (d.month == 12))
    free_from = plot_left
    while d.timestamp() < t1:
        col = plot_left + X(d.timestamp()) // 2
        name = d.strftime("%b")
        if col >= free_from and col + len(name) <= plot_left + plot_w:
            _put(win, plot_top + plot_h, col, name, Theme.dim)
            free_from = col + len(name) + 2
        d = d.replace(month=d.month % 12 + 1, year=d.year + (d.month == 12))


class Viewer:
    def __init__(self, results: dict, settings_key: str | None):
        self.results = results
        self.keys = sorted((k for k, bucket in results.get("runs", {}).items() if any(bucket.values())),
                           key=lambda k: (int(dict(p.split("=", 1) for p in k.split(","))["size"]), k))
        self.key_i = self.keys.index(settings_key) if settings_key in self.keys else len(self.keys) - 1
        self.tab, self.scroll, self.pr_i, self.status = 0, 0, 0, ""
        self.sel: str | None = None
        self.load()

    # Data ---------------------------------------------------------------------------
    def load(self) -> None:
        self.data = render.build_data(self.keys[self.key_i], self.results)
        self.measured = [r for r in self.data["releases"] if r["median"] is not None]
        self.others = [r for r in self.data.get("compare") or [] if r["server"] != "Steel"]
        ids = [r["id"] for r in self.data["releases"]]
        if self.sel not in ids:
            self.sel = self.measured[-1]["id"] if self.measured else (ids[-1] if ids else None)
        self.scroll = 0
        latest = max((_ts(p["date"]) for p in self.data["releases"] + self.data["commits"]), default=0)
        self.t0, self.t1 = _ts(self.data["parity"]["date"]), latest + PADDING_DAYS * 86400
        release_date = {n: r["date"] for r in self.data["releases"] for n in r["prs"]}
        self.refs = [(_ts(release_date[p["number"]]), "26.3") for p in self.data["prs"]
                     if p["claim"] == "milestone" and p["number"] in release_date]

    def release(self, rid: str | None) -> dict | None:
        return next((r for r in self.data["releases"] if r["id"] == rid), None)

    def move_release(self, step: int, among_all: bool = False) -> None:
        pool = self.data["releases"] if among_all else self.measured
        ids = [r["id"] for r in pool]
        if not ids:
            return
        i = ids.index(self.sel) if self.sel in ids else len(ids) - 1
        self.sel = ids[max(0, min(len(ids) - 1, i + step))]

    # Screens ------------------------------------------------------------------------
    def draw(self, win) -> None:
        win.erase()
        h, w = win.getmaxyx()
        if h < MIN_ROWS or w < MIN_COLS:
            _put(win, 0, 0, f"Terminal too small: {w}×{h}.")
            _put(win, 1, 0, f"Needs {MIN_COLS}×{MIN_ROWS}. q quits.")
            win.refresh()
            return
        s, host = self.data["settings"], self.data["host"]
        _put(win, 0, 2, "SteelMC worldgen CPS", Theme.accent)
        world = "Overworld" if s["world"] == "default" else s["world"]
        switch = f"s: settings {self.key_i + 1}/{len(self.keys)}" if len(self.keys) > 1 else ""
        label = render.settings_label(self.keys[self.key_i])  # names the seed only when it isn't the default
        seed = "" if " seed " in label else f" · seed {s['seed']}"
        sub = f"{label} pregen · {world}{seed} · {host.get('cpu', '?')}"
        room = w - 24 - len(switch) - 4
        _put(win, 0, 24, sub if len(sub) <= room else sub[:room - 1] + "…", Theme.dim)
        _put(win, 0, w - len(switch) - 2, switch, Theme.dim)
        x = 2
        for i, name in enumerate(TABS):
            text = f" {i + 1} {name} "
            _put(win, 1, x, text, Theme.focus if i == self.tab else Theme.dim)
            x += len(text) + 1
        body = (self.overview, self.steps, self.metrics, self.releases_table, self.prs_table, self.compare)[self.tab]
        body(win, 3, h - 2, w)
        _put(win, h - 1, 2, self.status or HELP, Theme.amber if self.status else Theme.dim)
        win.refresh()

    def overview(self, win, top: int, bottom: int, w: int) -> None:
        if not self.measured:
            _put(win, top, 2, "No release measured at these settings yet.", Theme.dim)
            return
        first, last = self.measured[0], self.measured[-1]
        x = 2
        tiles = [
            ("First", _num(first["median"]), f"{first['label']}, {_day(first['date'])}"),
            ("Latest", _num(last["median"]), f"{last['label']}, {_day(last['date'])}"),
            ("Change", _pct((last["median"] / first["median"] - 1) * 100), "first to latest"),
        ]
        if sum(len(a) + len(b) + len(c) + 6 for a, b, c in tiles) > w - 2:
            tiles = [(a, b, c.split(",")[0]) for a, b, c in tiles[:2]] + [tiles[2][:2] + ("",)]
        for label, value, note in tiles:
            _put(win, top, x, label, Theme.dim)
            _put(win, top, x + len(label) + 1, value, Theme.accent)
            _put(win, top, x + len(label) + len(value) + 2, note, Theme.dim)
            x += len(label) + len(value) + len(note) + 6
        caption = "chunks/s, median per release"
        if self.others:
            caption += " · ┈ latest " + " and ".join(r["label"] for r in self.others)
        _put(win, top + 2, 2, caption, Theme.dim)
        points = [(_ts(r["date"]), r["median"], r["id"]) for r in self.measured]
        extra = [(_ts(c["date"]), c["median"]) for c in self.data["commits"]]
        chart(win, top + 3, 2, w - 4, bottom - top - 5, points, self.t0, self.t1,
              [(_ts(self.data["parity"]["date"]), f"parity #{self.data['parity']['pr']}")] + self.refs,
              self.sel, 0, extra=extra, levels=[(r["median"], r["server"]) for r in self.others])
        self.release_detail(win, bottom - 1)

    def release_detail(self, win, y: int) -> None:
        r = self.release(self.sel)
        if r is None:
            return
        _put(win, y, 2, "●", Theme.amber | curses.A_BOLD)
        _put(win, y, 4, f"{r['label']}", curses.A_BOLD)
        text = f"{_day(r['date'])}   {_num(r['median'], 1)} chunks/s"
        if r["runs"]:
            text += "   runs " + " · ".join(_num(v, 1) for v in r["runs"])
        if r["prs"]:
            text += "   first ships " + " ".join(f"#{n}" for n in r["prs"])
        _put(win, y, 6 + len(r["label"]), text, Theme.dim)

    def steps(self, win, top: int, bottom: int, w: int) -> None:
        rows = self.data["steps"]
        _put(win, top, 2, "Change between measured releases", curses.A_BOLD)
        _put(win, top + 1, 2, "Feature work shipped in the same window moves the number too.", Theme.dim)
        if not rows:
            _put(win, top + 3, 2, "Measure at least two releases to see changes.", Theme.dim)
            return
        label_w = max(len(f"{r['from']} → {r['to']}") for r in rows) + 2
        bar_w = max(10, w - label_w - 4 - 9 - 30)  # room for "+61.1%" and a few PR numbers
        lo, hi = min(0, *(r["pct"] for r in rows)), max(0, *(r["pct"] for r in rows))
        zero = 2 + label_w + round(-lo / ((hi - lo) or 1) * bar_w)
        scale = bar_w / ((hi - lo) or 1)
        visible = bottom - top - 3
        if len(rows) > visible:
            visible -= 1  # the last row holds the scroll hint
        self.scroll = max(0, min(self.scroll, len(rows) - visible))
        for i, r in enumerate(rows[self.scroll:self.scroll + visible]):
            y = top + 3 + i
            _put(win, y, 2, f"{r['from']} → {r['to']}".rjust(label_w - 2))
            cells = max(1, round(abs(r["pct"]) * scale)) if abs(r["pct"]) >= 0.05 else 0
            start = zero if r["pct"] >= 0 else zero - cells
            _put(win, y, start, "█" * cells if cells else "│", Theme.accent if r["pct"] >= 0 else Theme.amber)
            pct_x = zero + cells + 1 if r["pct"] >= 0 else zero + 1
            _put(win, y, pct_x, _pct(r["pct"]), curses.A_BOLD)
            _put(win, y, 2 + label_w + bar_w + 9, " ".join(f"#{n}" for n in r["prs"]), Theme.dim)
        if len(rows) > visible:
            _put(win, bottom - 1, 2, f"rows {self.scroll + 1}-{self.scroll + visible} of {len(rows)} · ↑↓ scroll", Theme.dim)

    def metrics(self, win, top: int, bottom: int, w: int) -> None:
        cols = 2 if w >= 110 else 1
        avail = bottom - top - 2  # the release detail line and a gap
        rows = max(1, min(math.ceil(len(METRICS) / cols), avail // METRIC_MIN_ROWS))
        per_page = rows * cols
        # Short terminals page through the metrics with ↑↓.
        self.scroll = max(0, min(self.scroll, len(METRICS) - per_page))
        shown = METRICS[self.scroll:self.scroll + per_page]
        cell_h, cell_w = avail // rows, (w - 4) // cols
        if len(shown) < len(METRICS):
            hint = f"metrics {self.scroll + 1}-{self.scroll + len(shown)} of {len(METRICS)} · ↑↓ more"
            _put(win, bottom - 2, 2, hint, Theme.amber)
        for i, (key, title, unit, digits, note) in enumerate(shown):
            y, x = top + (i // cols) * cell_h, 2 + (i % cols) * cell_w
            pts = [(_ts(r["date"]), r["metrics"][key], r["id"]) for r in self.data["releases"]
                   if r["metrics"].get(key) is not None]
            threads = self.data["host"].get("threads")
            _put(win, y, x, title, curses.A_BOLD)
            sel = self.release(self.sel)
            value = sel["metrics"].get(key) if sel else None
            info = f"{_num(value, digits)} {unit} at {sel['label']}" if value is not None else note.format(threads=threads or "?")
            _put(win, y, x + len(title) + 2, info, Theme.dim)
            if not pts:
                _put(win, y + 2, x + 2, "Not recorded in these runs; benchmark again to collect it.", Theme.dim)
                continue
            chart(win, y + 1, x, cell_w - 2, cell_h - 2, pts, self.t0, self.t1, self.refs, self.sel, digits,
                  ceiling=threads if key == "cores" else None,
                  levels=[(r["metrics"].get(key), r["server"]) for r in self.others])
        self.release_detail(win, bottom - 1)

    def releases_table(self, win, top: int, bottom: int, w: int) -> None:
        cols = (("Release", 10, "<"), ("Date", 10, "<"), ("chunks/s", 8, ">"), ("per CPU-s", 9, ">"),
                ("peak MiB", 8, ">"), ("start s", 7, ">"), ("runs", 4, ">"))
        self.table_header(win, top, cols, "first ships")
        rel = self.data["releases"]
        visible = bottom - top - 2
        i = next((k for k, r in enumerate(rel) if r["id"] == self.sel), 0)
        self.scroll = max(min(self.scroll, i), i - visible + 1, 0)
        for k, r in enumerate(rel[self.scroll:self.scroll + visible]):
            m = r["metrics"]
            vals = (r["label"], r["date"][:10], _num(r["median"], 1), _num(m.get("cps_per_cpu"), 1),
                    _num(m.get("peak_mb")), _num(m.get("startup"), 2),
                    f"{len(r['runs']) or '—'}" + ("*" if r.get("noisy") else ""))
            focused = r["id"] == self.sel
            self.table_row(win, top + 1 + k, cols, vals, " ".join(f"#{n}" for n in r["prs"]), focused)
        r = self.release(self.sel)
        if r and r["runs"]:
            noisy = f"   (* {r['noisy']} noisy run{'s' if r['noisy'] > 1 else ''} left out)" if r.get("noisy") else ""
            _put(win, bottom - 1, 2, f"{r['label']} runs: " + " · ".join(_num(v, 1) for v in r["runs"]) + " chunks/s" + noisy, Theme.dim)

    def prs_table(self, win, top: int, bottom: int, w: int) -> None:
        cols = (("PR", 6, "<"), ("Claim", 13, "<"), ("Shipped in", 11, "<"), ("Measured", 9, ">"), ("Reported", 22, "<"))
        self.table_header(win, top, cols, "Title")
        prs = self.data["prs"]
        if not prs:
            return
        visible = bottom - top - 4
        self.pr_i = max(0, min(self.pr_i, len(prs) - 1))
        self.scroll = max(min(self.scroll, self.pr_i), self.pr_i - visible + 1, 0)
        for k, p in enumerate(prs[self.scroll:self.scroll + visible]):
            vals = (f"#{p['number']}", CLAIM_LABEL.get(p["claim"], "—"), p.get("release") or "—",
                    _pct(p["measured_pct"]), (p.get("reported") or "—")[:22])
            self.table_row(win, top + 1 + k, cols, vals, p["title"], self.scroll + k == self.pr_i)
        p = prs[self.pr_i]
        _put(win, bottom - 2, 2, f"#{p['number']} {p['title']}", curses.A_BOLD)
        _put(win, bottom - 1, 2, f"{REPO}/pull/{p['number']}   reported: {p.get('reported') or '—'}", Theme.dim)

    def compare(self, win, top: int, bottom: int, w: int) -> None:
        rows = self.data.get("compare") or []
        if not rows:
            _put(win, top, 2, "No other server measured at these settings.", Theme.dim)
            _put(win, top + 1, 2, "Run with --compare both, or pick one in the setup's Compare row.", Theme.dim)
            return
        label_w = max(len(r["label"]) for r in rows)
        bar_w = max(10, min(50, w - label_w - 26))
        top_value = max(r["median"] or 0 for r in rows) or 1
        for k, r in enumerate(rows):
            y = top + k
            _put(win, y, 2, f"{r['label']:<{label_w}}")
            eighths = round((r["median"] or 0) / top_value * bar_w * 8)
            bar = "█" * (eighths // 8) + ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")[eighths % 8]
            _put(win, y, 4 + label_w, bar, Theme.accent if r["server"] == "Steel" else Theme.amber)
            vs = "" if r["server"] == "Steel" else f"  {_pct(r['vs_steel'])}"
            _put(win, y, 5 + label_w + len(bar), f"{_num(r['median'], 1)}{vs}", Theme.dim)
        y = top + len(rows) + 1
        cols = (("Server", label_w, "<"), ("MC", 5, "<"), ("chunks/s", 9, ">"), ("/CPU-s", 7, ">"),
                ("Peak MiB", 8, ">"), ("Start s", 7, ">"), ("Runs", 5, ">"))
        self.table_header(win, y, cols, "")
        for k, r in enumerate(rows):
            m = r["metrics"]
            runs = f"{len(r['runs'])}{'*' if r['noisy'] else ''}"
            vals = (r["label"], r.get("mc") or "—", _num(r["median"], 1), _num(m["cps_per_cpu"], 1),
                    _num(m["peak_mb"]), _num(m["startup"], 2), runs)
            self.table_row(win, y + 1 + k, cols, vals, "", False)
        y += len(rows) + 2
        for r in rows:
            if y >= bottom:
                break
            _put(win, y, 2, f"{r['server']}: {r['method']}"[:w - 4], Theme.dim)
            y += 1

    def table_header(self, win, y: int, cols, last: str) -> None:
        x = 2
        for name, width, align in cols:
            _put(win, y, x, f"{name:{align}{width}}", Theme.dim)
            x += width + 2
        _put(win, y, x, last, Theme.dim)

    def table_row(self, win, y: int, cols, vals, last: str, focused: bool) -> None:
        if focused:
            _put(win, y, 0, "›", Theme.accent)
        x = 2
        for (_, width, align), v in zip(cols, vals):
            _put(win, y, x, f"{v:{align}{width}}"[:width], curses.A_BOLD if focused else 0)
            x += width + 2
        _put(win, y, x, last, Theme.amber if last.startswith("#") else (curses.A_BOLD if focused else 0))

    # Input --------------------------------------------------------------------------
    def handle(self, key: int) -> bool:
        """Apply one key; False means quit."""
        self.status = ""
        if key in (ord("q"), 27):
            return False
        if ord("1") <= key < ord("1") + len(TABS):
            self.tab, self.scroll = key - ord("1"), 0
        elif key in (9, curses.KEY_BTAB):
            self.tab, self.scroll = (self.tab + (1 if key == 9 else -1)) % len(TABS), 0
        elif key in (curses.KEY_RIGHT, ord("l")):
            self.move_release(1)
        elif key in (curses.KEY_LEFT, ord("h")):
            self.move_release(-1)
        elif key in (curses.KEY_HOME, curses.KEY_END):
            self.move_release(-10**6 if key == curses.KEY_HOME else 10**6)
        elif key in (curses.KEY_UP, curses.KEY_DOWN, ord("k"), ord("j"), curses.KEY_PPAGE, curses.KEY_NPAGE):
            step = (-1 if key in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE) else 1) * (10 if key in (curses.KEY_PPAGE, curses.KEY_NPAGE) else 1)
            if TABS[self.tab] == "Releases":
                self.move_release(step, among_all=True)
            elif TABS[self.tab] == "PRs":
                self.pr_i += step
            else:
                self.scroll = max(0, self.scroll + step)
        elif key in (ord("s"), ord("S")) and len(self.keys) > 1:
            self.key_i = (self.key_i + (1 if key == ord("s") else -1)) % len(self.keys)
            self.load()
        elif key == ord("o"):
            self.status = self.open_page()
        return True

    def open_page(self) -> str:
        page = render.render(self.keys[self.key_i], quiet=True)
        uri = page.resolve().as_uri()
        # xdg-open with its output discarded, so the browser can't print over the screen.
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        elif not webbrowser.open(uri):
            return f"Couldn't start a browser; the page is at {page}"
        return f"Opened {page.name} in your browser"


def _main(stdscr, viewer: Viewer) -> None:
    curses.curs_set(0)
    Theme.init()
    while True:
        viewer.draw(stdscr)
        if not viewer.handle(stdscr.getch()):
            return


def view(settings_key: str | None = None) -> None:
    results = load_results()
    if not any(any(b.values()) for b in results.get("runs", {}).values()):
        raise SystemExit("Nothing measured yet. Run `python3 cps_history.py` first.")
    curses.wrapper(_main, Viewer(results, settings_key))
