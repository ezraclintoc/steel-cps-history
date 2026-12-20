"""Paths and helpers shared by the cps-history modules."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
PRS_FILE = TOOL_DIR / "prs.json"
RESULTS_FILE = TOOL_DIR / "results.json"
TEMPLATE_FILE = TOOL_DIR / "template.html"
SITE_DIR = TOOL_DIR / "site"  # your own runs (gitignored)
EXAMPLE_DIR = TOOL_DIR / "example"  # committed sample shown in the README
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "steel-cps-history"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def load_results() -> dict:
    if RESULTS_FILE.exists():
        return json.loads(RESULTS_FILE.read_text())
    return {"runs": {}}


def save_results(results: dict) -> None:
    tmp = RESULTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(results, indent=2) + "\n")
    tmp.replace(RESULTS_FILE)
