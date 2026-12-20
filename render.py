"""Turn results.json into a self-contained index.html, optionally with screenshots."""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

from common import PRS_FILE, SITE_DIR, TEMPLATE_FILE, link, load_results, log
from screenshots import page_screenshot

# Secondary metrics, each computed per run then reduced to a median per point. Runs from
# before a metric existed lack its fields and are skipped for that metric only.
METRICS = {
    "cps_per_cpu": lambda r: r["chunks"] / r["cpu_secs"] if r.get("cpu_secs") else None,
    "cores": lambda r: r["cpu_secs"] / r["secs"] if r.get("cpu_secs") else None,
    "peak_mb": lambda r: r.get("peak_mb"),
    "startup": lambda r: r.get("startup"),
}


def _measure(runs: list[dict]) -> dict:
    cps = [r["cps"] for r in runs]
    metrics = {}
    for name, value in METRICS.items():
        vals = [v for v in map(value, runs) if v is not None]
        metrics[name] = statistics.median(vals) if vals else None
    return {"runs": cps, "median": statistics.median(cps) if cps else None, "metrics": metrics}


def _pct(before, after):
    return (after / before - 1) * 100 if before and after else None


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
        # Only what the page shows; the OS string stays in results.json.
        "host": {k: v for k, v in results.get("hosts", {}).get(settings_key, {}).items() if k in ("cpu", "threads")},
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
    log(f"wrote {link(page)} ({measured} releases, {len(commits)} PR commits measured)")
    if screenshots:
        page_screenshot(page, out_dir / "screenshot.png")
