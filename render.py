"""Turn results.json into a self-contained index.html, optionally with screenshots."""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

from common import PRS_FILE, SITE_DIR, TEMPLATE_FILE, link, load_results, log
from rivals import RIVALS
from runner import DEFAULT_SEED, DEFAULT_WINDOW, is_clean
from screenshots import page_screenshot

# Secondary metrics, each computed per run then reduced to a median per point. Runs from
# before a metric existed lack its fields and are skipped for that metric only.
METRICS = {
    "cps_per_cpu": lambda r: r["chunks"] / r["cpu_secs"] if r.get("cpu_secs") else None,
    "cores": lambda r: r["cpu_secs"] / r["secs"] if r.get("cpu_secs") else None,
    "peak_mb": lambda r: r.get("peak_mb"),
    "startup": lambda r: r.get("startup"),
}


def _measure(all_runs: list[dict]) -> dict:
    # Runs where other programs were busy during the pregen don't count.
    runs = [r for r in all_runs if is_clean(r)]
    cps = [r["cps"] for r in runs]
    metrics = {}
    for name, value in METRICS.items():
        vals = [v for v in map(value, runs) if v is not None]
        metrics[name] = statistics.median(vals) if vals else None
    return {"runs": cps, "median": statistics.median(cps) if cps else None, "metrics": metrics,
            "noisy": len(all_runs) - len(runs)}


def _pct(before, after):
    return (after / before - 1) * 100 if before and after else None


def build_data(settings_key: str, results: dict | None = None) -> dict:
    """Everything the page and the terminal viewer show, for one settings bucket."""
    results = load_results() if results is None else results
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

    return {
        "compare": _compare(releases, bucket, results),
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


STEEL_METHOD = "PREGEN_SIZE at startup, before its game loop starts; chunks/s from its own log line"


def _compare(releases: list[dict], bucket: dict, results: dict) -> list[dict]:
    """The latest measured Steel release, then every other server measured at these settings."""
    steel = next((r for r in reversed(releases) if r["median"] is not None), None)
    others = sorted(({**p, **_measure(bucket[p["id"]])} for p in results.get("rivals", {}).values()
                     if bucket.get(p["id"]) and p["kind"] in RIVALS), key=lambda p: (p["kind"], p["date"]))
    if steel is None or not others:
        return []
    rows = [{**steel, "label": f"Steel {steel['label']}", "server": "Steel", "short": "Steel", "method": STEEL_METHOD}]
    for p in others:
        if "ticking" not in p:  # recorded before the ticking option: those runs ticked
            p.update(ticking=True, label=f"{p['label']} · ticking")
        name = RIVALS[p["kind"]].name
        game = "the game ticks during the pregen" if p["ticking"] else "game frozen with /tick freeze during the pregen"
        rows.append({**p, "server": name, "short": f"{name} ticking" if p["ticking"] else name,
                     "method": f"{RIVALS[p['kind']].method}; {game}"})
    for row in rows:
        row["vs_steel"] = _pct(steel["median"], row["median"])
    return rows


def settings_label(settings_key: str) -> str:
    """Short name for a settings bucket: the size, plus whatever differs from the defaults."""
    s = dict(part.split("=", 1) for part in settings_key.split(","))
    label = f"{s['size']}×{s['size']}"
    if s.get("world", "default") != "default":
        label += f" {s['world'].removeprefix('minecraft:')}"
    if s.get("window") != str(DEFAULT_WINDOW):
        label += f" window {s['window']}"
    if s.get("seed") != DEFAULT_SEED:
        label += f" seed {s['seed']}"
    return label


def render(settings_key: str, out_dir: Path = SITE_DIR, screenshots: bool = False, quiet: bool = False) -> Path:
    data = build_data(settings_key)
    releases, commits = data["releases"], data["commits"]
    html = TEMPLATE_FILE.read_text().replace("/*__DATA__*/null", json.dumps(data).replace("</", "<\\/"))
    out_dir.mkdir(parents=True, exist_ok=True)
    page = out_dir / "index.html"
    page.write_text(html)
    measured = sum(1 for p in releases if p["median"] is not None)
    if not quiet:
        log(f"wrote {link(page)} ({measured} releases, {len(commits)} PR commits measured)")
    if screenshots:
        page_screenshot(page, out_dir / "screenshot.png")
    return page
