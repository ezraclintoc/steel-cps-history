"""Paths and helpers shared by the cps-history modules."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
PRS_FILE = TOOL_DIR / "prs.json"
RESULTS_FILE = TOOL_DIR / "results.json"
TEMPLATE_FILE = TOOL_DIR / "template.html"
SITE_DIR = TOOL_DIR / "site"  # your own runs (gitignored)
EXAMPLE_DIR = TOOL_DIR / "example"  # committed sample shown in the README
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "steel-cps-history"


class Reporter:
    """Where progress goes. This one prints log lines (the --plain output); live.Dashboard
    replaces it while benchmarking in a terminal."""

    live = False  # True when subprocess output must be captured instead of shown

    def log(self, line: str) -> None:
        print(line, flush=True)

    def status(self, **fields) -> None:
        """What is happening now, e.g. phase="generating", pid=..., detail=..."""

    def poll(self) -> None:
        """Called often (about 10× a second) from long-running loops."""

    def sleep(self, secs: float) -> None:
        time.sleep(secs)


reporter = Reporter()


def use_reporter(new: Reporter) -> Reporter:
    """Make `new` the current reporter; returns the previous one."""
    global reporter
    old, reporter = reporter, new
    return old


def log(msg: str) -> None:
    reporter.log(f"[{datetime.now():%H:%M:%S}] {msg}")


def status(**fields) -> None:
    reporter.status(**fields)


def poll() -> None:
    reporter.poll()


def sleep(secs: float) -> None:
    reporter.sleep(secs)


def link(path: Path) -> str:
    """`path` as a clickable terminal hyperlink (OSC 8; Ctrl+click in most terminals).

    Plain text when output is piped or redirected, so logs stay clean.
    """
    if not sys.stdout.isatty():
        return str(path)
    return f"\033]8;;{path.resolve().as_uri()}\033\\{path}\033]8;;\033\\"


def load_results() -> dict:
    if RESULTS_FILE.exists():
        return json.loads(RESULTS_FILE.read_text())
    return {"runs": {}}


def save_results(results: dict) -> None:
    tmp = RESULTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(results, indent=2) + "\n")
    tmp.replace(RESULTS_FILE)


def download(url: str, out: Path, mode: int | None = None) -> None:
    """Fetch `url` to `out` through a .part file, reporting progress to the status line."""
    tmp = out.with_suffix(out.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "steel-cps-history"})
    with urllib.request.urlopen(req, timeout=300) as resp, open(tmp, "wb") as f:
        total, done = int(resp.headers.get("Content-Length") or 0), 0
        while chunk := resp.read(1 << 16):
            f.write(chunk)
            done += len(chunk)
            status(detail=f"{done / 1e6:.1f} of {total / 1e6:.1f} MB" if total else f"{done / 1e6:.1f} MB")
            poll()
    if mode is not None:
        tmp.chmod(mode)
    tmp.replace(out)
