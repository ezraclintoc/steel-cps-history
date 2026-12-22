#!/usr/bin/env python3
"""Benchmark SteelMC worldgen chunks/s from vanilla-parity to the latest release.

    python3 cps_history.py            # interactive: pick points, calibrate, pick size
    python3 cps_history.py view       # browse results in the terminal
    python3 cps_history.py render     # rebuild site/index.html from results.json (--example: README sample)
    python3 cps_history.py list       # show releases and PR commits

Data points are GitHub release binaries (downloaded, not compiled). Optionally, every
PR in prs.json is also compiled at its merge commit and first parent, so each PR gets
its own before/after delta. Each run is one fresh PREGEN_SIZE pregen on tmpfs with a
fixed seed; chunks/s is read from the server's own "Spawn area prepared" log line.
Runs are interleaved across points so thermal drift spreads evenly.

Non-interactive: pass --points and either --size or --budget (plus --prs, --runs).
"""

from __future__ import annotations

import argparse
import platform
import signal
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import render
import rivals
import screenshots
import sources
import tui
from common import EXAMPLE_DIR, RESULTS_FILE, link, load_results, log, save_results, sleep, status
import live
import viewer
from runner import (BUSY_CORES, DEFAULT_SEED, DEFAULT_WINDOW, RUN_FORMAT, Settings, busy_cores, calibrate,
                    cooldown_for, is_clean, run_once)
from sources import Point


def host_info() -> dict:
    cpu = platform.processor()
    try:
        cpu = next(l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines() if l.startswith("model name"))
    except (OSError, StopIteration):
        pass
    import os

    return {"cpu": cpu, "threads": os.cpu_count(), "os": platform.platform()}


def on_battery() -> bool:
    supplies = list(Path("/sys/class/power_supply").glob("A*/online"))
    return bool(supplies) and all(p.read_text().strip() == "0" for p in supplies)


def record_metadata(results: dict, releases: list[Point], commits: list[Point], others: list[Point]) -> None:
    """Store what render needs, so rendering works offline."""
    results["releases"] = [asdict(p) for p in releases]
    results["commits"] = {p.id: asdict(p) for p in commits} | results.get("commits", {})
    results["rivals"] = results.get("rivals", {}) | {p.id: asdict(p) for p in others}
    prs = {}
    for pr in sources.load_prs():
        merge = sources.git("rev-parse", f"{pr['merge']}^{{commit}}")
        prs[str(pr["number"])] = {"merge": merge, "parent": sources.git("rev-parse", f"{merge}^1")}
    results["pr_commits"] = prs


def cmd_list(_args) -> None:
    print("Releases:")
    for p in sources.releases():
        print(f"  {p.label:<10} {p.date[:10]}  {'cached ' if p.ready else '       '} {' '.join(f'#{n}' for n in p.prs)}")
    print("PR commits (--prs all; --prs claimed keeps only PRs that reported a CPS gain):")
    for p in sources.pr_commits("all"):
        print(f"  {p.sha[:9]}  {p.date[:10]}  {'cached ' if p.ready else '       '} {p.role}")
    print("Other servers (--compare), latest releases:")
    for p in rivals.points("both"):
        print(f"  {p.label:<16} {p.date[:10]}  {'cached ' if p.ready else '       '} Minecraft {p.mc}")


MAX_NOISY_RETRIES = 2


def done_at(args):
    """size -> {point id: current-format runs already recorded}, for resume-aware estimates."""
    runs = load_results().get("runs", {})

    def done(size: int) -> dict[str, int]:
        bucket = runs.get(Settings(size=size, window=args.window, seed=args.seed, world=args.world).key, {})
        return {pid: sum(counts_toward_resume(r) for r in rs) for pid, rs in bucket.items()}

    return done


def wait_for_idle(max_wait: float) -> float:
    """Wait up to `max_wait` seconds for other processes to go quiet; returns the cores they use."""
    busy, top = busy_cores()
    deadline = time.monotonic() + max_wait
    warned = False
    while busy > BUSY_CORES and time.monotonic() < deadline:
        if not warned:
            names = ", ".join(f"{n} {c:.1f}" for n, c in top) or "many small processes"
            log(f"machine busy: {busy:.1f} cores used by others ({names}); waiting up to {tui.duration(max_wait)}")
            warned = True
        status(phase="waiting", detail=f"{busy:.1f} cores in use: {names}")
        sleep(4)
        busy, top = busy_cores()
    if busy > BUSY_CORES:
        log(f"still {busy:.1f} cores busy; running anyway (the run records it)")
    elif warned:
        log("machine idle again")
    return busy


def counts_toward_resume(run: dict) -> bool:
    return run.get("format", 1) >= RUN_FORMAT and is_clean(run)


def measure_point(p: Point, tag: str, settings: Settings, args, results: dict, bucket: dict, failed: dict) -> None:
    """One run of `p`, redone up to MAX_NOISY_RETRIES times while other programs make it noisy.

    Noisy runs stay in results.json (flagged) but are left out of medians and resuming.
    """
    for attempt in range(MAX_NOISY_RETRIES + 1):
        busy = wait_for_idle(args.idle_wait) if args.idle_wait > 0 else None
        try:
            run = run_once(p, settings, args.tmpfs, args.timeout)
        except RuntimeError as err:
            log(f"run failed for {p.label}: {err}")
            status(failed=p.id)
            failed[p.id] = str(err)
            save_results(results)
            return
        if busy is not None:
            run["busy_cores"] = round(busy, 2)
        run["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        bucket.setdefault(p.id, []).append(run)
        failed.pop(p.id, None)
        save_results(results)
        extra = "".join([
            f", {run['cpu_secs'] / run['secs']:.1f} cores" if run.get("cpu_secs") else "",
            f", {run['peak_mb']:,.0f} MiB peak" if run.get("peak_mb") else "",
        ])
        log(f"{tag} {p.label:<10} {p.date[:10]}: {run['cps']:8.1f} chunks/s ({run['secs']:.2f}s{extra})")
        cooldown = cooldown_for(run["secs"])
        status(phase="cooling", point=p.id, until=time.monotonic() + cooldown)
        sleep(cooldown)
        status(phase=None)
        if is_clean(run):
            return
        names = ", ".join(f"{n} {c:.1f}" for n, c in run.get("others_top", [])) or "short-lived processes"
        what = f"other programs used {run['others_cores']:.1f} cores during that run ({names})"
        if attempt < MAX_NOISY_RETRIES:
            log(f"  noisy: {what}; redoing it")
        else:
            log(f"  noisy: {what}; gave up after {MAX_NOISY_RETRIES + 1} tries, kept out of the median")


def cmd_run(args) -> None:
    if on_battery() and not args.allow_battery:
        sys.exit("On battery power: results would be throttled. Plug in, or pass --allow-battery.")
    interactive = args.points is None
    if interactive and not sys.stdin.isatty():
        sys.exit("No terminal for the interactive setup; pass --points and --size or --budget.")

    releases = sources.releases()
    commits = {scope: sources.pr_commits(scope) for scope in sources.PR_SCOPES}
    if not releases:
        sys.exit("No usable releases found.")

    if interactive:
        try:
            pick = tui.choose_points(releases, commits)
        except tui.Cancelled:
            return
    else:
        pick = tui.PointChoice(args.points, args.runs, args.prs, args.spread, args.compare, args.ticking)
    if args.world and pick.compare != "off":
        sys.exit("Comparisons with other servers use the Overworld only; drop --world or --compare.")
    others = rivals.points(pick.compare, pick.ticking)
    chosen = sources.pick_evenly(releases, pick.count, pick.spread) + commits[pick.pr_scope] + others
    builds = sum(1 for p in chosen if p.kind == "commit" and not p.ready)
    latest = releases[-1]

    size, cal = args.size, None
    if size is None:
        oldest = chosen[0] if chosen[0].kind == "release" else min((p for p in chosen if p.kind == "release"), key=lambda p: p.date)
        for p in (oldest, latest):
            sources.prepare(p)
        log(f"calibrating at 33×33 on {latest.label}" + ("" if oldest.id == latest.id else f" and {oldest.label}"))
        cal = calibrate(oldest, latest, args.tmpfs, args.timeout)
        log("calibration: " + ", ".join(f"{a.cps:,.0f} chunks/s" for a in cal.anchors))
        if interactive:
            try:
                size = tui.choose_size(cal, chosen, pick.runs, builds, done_at(args)).size
            except tui.Cancelled:
                return
        else:
            fit = cal.largest_size_within(args.budget * 60 - builds * sources.EST_BUILD_SECS, chosen, pick.runs,
                                          tui.MIN_SIZE, tui.MAX_SIZE, done_at(args))
            if fit is None:
                sys.exit(f"A {args.budget}-minute budget does not fit even {tui.MIN_SIZE}×{tui.MIN_SIZE}.")
            size = fit
    if size % 2 == 0:
        sys.exit("--size must be odd so the area has a single center chunk.")

    settings = Settings(size=size, window=args.window, seed=args.seed, world=args.world)
    results = load_results()
    record_metadata(results, releases, commits["all"], others)
    results.setdefault("hosts", {})[settings.key] = host_info()
    results["last_settings"] = asdict(settings)
    bucket = results["runs"].setdefault(settings.key, {})
    failed = results.setdefault("failed", {})
    save_results(results)
    log(f"{len(chosen)} points × {pick.runs} runs at {size}×{size}")

    dashboard = live.reporter_for(args.plain, chosen, pick.runs, settings, bucket, cal)
    started = time.monotonic()
    try:
        with dashboard():
            ready = []
            for p in chosen:
                status(phase="preparing", point=p.id)
                try:
                    if p.is_steel:
                        sources.prepare(p)
                    else:
                        rivals.prepare(p, args.minecraft_dir)
                    ready.append(p)
                except (RuntimeError, OSError) as err:
                    log(f"SKIP {p.label}: {err}")
                    status(failed=p.id)
                    failed[p.id] = str(err)
                    save_results(results)
            status(phase=None)

            started = time.monotonic()
            for pass_no in range(1, pick.runs + 1):
                status(pass_no=pass_no)
                for p in ready:
                    if sum(counts_toward_resume(r) for r in bucket.get(p.id, [])) >= pass_no:
                        continue
                    measure_point(p, f"pass {pass_no}/{pick.runs}", settings, args, results, bucket, failed)
    except KeyboardInterrupt:
        print(file=sys.stderr)  # end the "^C" line
        log("interrupted; finished runs are saved, run again to resume")
        sys.exit(130)
    log(f"benchmarking took {tui.duration(time.monotonic() - started)}; results in {link(RESULTS_FILE)}")
    render.render(settings.key)
    if interactive and sys.stdout.isatty():
        viewer.view(settings.key)


def cmd_view(args) -> None:
    results = load_results()
    if args.size is not None:
        key = Settings(size=args.size, window=args.window, seed=args.seed, world=args.world).key
    else:
        key = Settings(**results["last_settings"]).key if "last_settings" in results else None
    viewer.view(key)


def cmd_render(args) -> None:
    results = load_results()
    if args.size is not None:
        key = Settings(size=args.size, window=args.window, seed=args.seed, world=args.world).key
    elif "last_settings" in results:
        key = Settings(**results["last_settings"]).key
    else:
        sys.exit("Nothing measured yet.")
    if args.example:
        render.render(key, EXAMPLE_DIR, screenshots=True)
        size = int(dict(part.split("=", 1) for part in key.split(","))["size"])
        cal = screenshots.example_calibration(results.get("releases", []), results["runs"].get(key, {}), size)
        if cal is not None:
            commits = {scope: sources.pr_commits(scope) for scope in sources.PR_SCOPES}
            screenshots.tui_screenshot(EXAMPLE_DIR / "tui.png", sources.releases(), commits, cal)
        screenshots.viewer_screenshot(EXAMPLE_DIR / "viewer.png", key)
        screenshots.live_screenshot(EXAMPLE_DIR / "live.png", key)
    else:
        render.render(key, screenshots=args.screenshots)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cmd", nargs="?", default="run", choices=["run", "view", "render", "list"])
    parser.add_argument("--points", type=int, help="number of releases (non-interactive)")
    parser.add_argument("--spread", default="time", choices=sources.SPREADS,
                        help="pick releases evenly in time, or with about as many perf PRs between each")
    parser.add_argument("--runs", type=int, default=2, help="runs per point; the median is reported")
    parser.add_argument("--prs", nargs="?", const="claimed", default="off", choices=sources.PR_SCOPES,
                        help="also compile PRs before/after: 'claimed' (reported a CPS gain, default) or 'all'")
    parser.add_argument("--compare", default="off", choices=rivals.COMPARE_CHOICES,
                        help="also run the latest Horizon and/or Pumpkin release on the same square and seed")
    parser.add_argument("--ticking", default="off", choices=rivals.TICKING_CHOICES,
                        help="other servers: freeze their game during the pregen like Steel's (off), let it tick (on), or both")
    parser.add_argument("--minecraft-dir",
                        help="your launcher's game folder, if Horizon can't find your Minecraft install by itself")
    parser.add_argument("--size", type=int, help="PREGEN_SIZE, odd side length in chunks")
    parser.add_argument("--budget", type=int, help="minutes; pick the largest size that fits")
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW, help="PREGEN_WINDOW_SIZE")
    parser.add_argument("--seed", default=DEFAULT_SEED)
    parser.add_argument("--world", help="WORLD_IDENTIFIER, e.g. minecraft:the_end")
    parser.add_argument("--timeout", type=float, default=900, help="seconds before a run is abandoned")
    parser.add_argument("--tmpfs", default="/dev/shm", help="directory for throwaway worlds")
    parser.add_argument("--plain", action="store_true",
                        help="print log lines while benchmarking instead of the live dashboard")
    parser.add_argument("--allow-battery", action="store_true")
    parser.add_argument("--idle-wait", type=float, default=120,
                        help="seconds to wait for other processes to go quiet before each run (0: don't wait)")
    parser.add_argument("--screenshots", action="store_true", help="render: also write site/screenshot.png (needs Chrome)")
    parser.add_argument("--example", action="store_true", help="render: write example/ (page, page and TUI screenshots) for the README")
    args = parser.parse_args()
    if args.cmd == "run" and args.points is not None and args.size is None and args.budget is None:
        parser.error("--points needs --size or --budget")
    signal.signal(signal.SIGINT, _interrupt_once)
    try:
        {"run": cmd_run, "view": cmd_view, "render": cmd_render, "list": cmd_list}[args.cmd](args)
    except KeyboardInterrupt:
        print(file=sys.stderr)  # end the "^C" line
        sys.exit(130)


def _interrupt_once(_signum, _frame) -> None:
    """Unwind on the first Ctrl+C; ignore later ones so cleanup (killing the server) can finish."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise KeyboardInterrupt


if __name__ == "__main__":
    main()
