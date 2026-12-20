"""Turn results.json into the self-contained site/index.html."""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone

from common import PRS_FILE, SITE_FILE, TEMPLATE_FILE, load_results, log


def _measure(runs: list[dict]) -> dict:
    cps = [r["cps"] for r in runs]
    return {"runs": cps, "median": statistics.median(cps) if cps else None}


def _pct(before, after):
    return (after / before - 1) * 100 if before and after else None


def render(settings_key: str) -> None:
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
    SITE_FILE.parent.mkdir(parents=True, exist_ok=True)
    SITE_FILE.write_text(html)
    measured = sum(1 for p in releases if p["median"] is not None)
    log(f"wrote {SITE_FILE} ({measured} releases, {len(commits)} PR commits measured)")
