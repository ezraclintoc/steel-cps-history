"""Turn results.json into a self-contained index.html, optionally with screenshots."""

from __future__ import annotations

import json
import shutil
import statistics
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from common import PRS_FILE, SITE_DIR, TEMPLATE_FILE, load_results, log

CHROMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
# Tiles, the time chart and the per-release bars, at 2x for sharp README images.
SHOT_WIDTH, SHOT_HEIGHT, SHOT_SCALE = 1100, 1215, 2


def _measure(runs: list[dict]) -> dict:
    cps = [r["cps"] for r in runs]
    return {"runs": cps, "median": statistics.median(cps) if cps else None}


def _pct(before, after):
    return (after / before - 1) * 100 if before and after else None


def screenshot(page: Path, out_dir: Path) -> None:
    """screenshot-light.png and screenshot-dark.png of `page`, via headless Chrome/Chromium."""
    chrome = next((c for c in CHROMES if shutil.which(c)), None)
    if chrome is None:
        raise RuntimeError(f"screenshots need one of: {', '.join(CHROMES)}")
    for theme, flags in (("light", ["--blink-settings=preferredColorScheme=1"]),
                         ("dark", ["--blink-settings=preferredColorScheme=0"])):
        out = out_dir / f"screenshot-{theme}.png"
        subprocess.run(
            [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", *flags,
             f"--window-size={SHOT_WIDTH},{SHOT_HEIGHT}", f"--force-device-scale-factor={SHOT_SCALE}",
             f"--screenshot={out}", page.resolve().as_uri() + "?shot"],  # ?shot hides the theme button
            check=True, capture_output=True,
        )
        log(f"wrote {out}")


def render(settings_key: str, out_dir: Path = SITE_DIR, screenshots: bool = False) -> None:
    results = load_results()
    meta = json.loads(PRS_FILE.read_text())
    bucket = results["runs"].get(settings_key, {})
    settings = dict(part.split("=", 1) for part in settings_key.split(","))

    releases = [{**r, **_measure(bucket.get(r["id"], []))} for r in results.get("releases", [])]
    commits = sorted(
        ({**c, **_measure(bucket[c["id"]])} for c in results.get("commits", {}).values() if bucket.get(c["id"])),
        key=lambda c: c["date"],
    )
    median = {p["id"]: p["median"] for p in releases + commits}

    # Change between consecutive measured releases, with the CPS PRs shipped in between.
    steps, prev, pending = [], None, []
    for r in releases:
        pending += r["prs"]
        if r["median"] is None:
            continue
        if prev:
            steps.append({"from": prev["label"], "to": r["label"], "date": r["date"],
                          "pct": _pct(prev["median"], r["median"]), "prs": pending})
        prev, pending = r, []

    pr_commits = results.get("pr_commits", {})
    release_of = {n: r["label"] for r in releases for n in r["prs"]}
    prs = []
    for pr in meta["prs"]:
        shas = pr_commits.get(str(pr["number"]), {})
        before, after = median.get(shas.get("parent")), median.get(shas.get("merge"))
        prs.append({**pr, "before": before, "after": after, "measured_pct": _pct(before, after),
                    "release": release_of.get(pr["number"])})

    data = {
        "settings": settings,
        "host": results.get("hosts", {}).get(settings_key, {}),
        "parity": meta["parity"],
        "releases": releases,
        "commits": commits,
        "steps": steps,
        "prs": prs,
        "generated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
    }
    html = TEMPLATE_FILE.read_text().replace("/*__DATA__*/null", json.dumps(data).replace("</", "<\\/"))
    out_dir.mkdir(parents=True, exist_ok=True)
    page = out_dir / "index.html"
    page.write_text(html)
    measured = sum(1 for p in releases if p["median"] is not None)
    log(f"wrote {page} ({measured} releases, {len(commits)} PR commits measured)")
    if screenshots:
        screenshot(page, out_dir)
