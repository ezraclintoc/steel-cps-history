"""Where benchmark binaries come from: GitHub release downloads, or builds of PR commits."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import common
from common import CACHE_DIR, PRS_FILE, log

OWNER_REPO = "Steel-Foundation/SteelMC"
UPSTREAM = f"https://github.com/{OWNER_REPO}"
CLONE = CACHE_DIR / "steel"  # private blobless clone of upstream
TARGET_DIR = CACHE_DIR / "target"
RELEASE_BIN_DIR = CACHE_DIR / "releases"
COMMIT_BIN_DIR = CACHE_DIR / "commits"
RIVAL_BIN_DIR = CACHE_DIR / "rivals"  # other servers (rivals.py)
# The features Steel's release workflow builds with, so PR points match release points.
RELEASE_FEATURES = "stand-alone,deadlock_detection"
RELEASE_ASSET = "steel-linux"

# First block-for-block terrain parity: #183, 2026-05-20.
PARITY_COMMIT = "28975ac2e"
# `PREGEN_SIZE` appeared here (2026-06-16); older builds cannot run this benchmark.
PREGEN_COMMIT = "d5c851214"

# Measured on an i5-12500H for a thin-LTO commit; used only for time estimates.
EST_BUILD_SECS = 9 * 60


@dataclass
class Point:
    """One thing to benchmark: a release binary or a PR commit built locally."""

    id: str  # release tag, full commit SHA, or "<server>@<tag>" for other servers
    kind: str  # "release" | "commit" | another server's key in rivals.RIVALS
    label: str
    sha: str
    date: str  # ISO commit date
    prs: list[int] = field(default_factory=list)  # CPS PRs first shipped here (releases)
    role: str = ""  # "before #N" / "after #N" (commits)
    asset_url: str = ""
    mc: str = ""  # targeted Minecraft version, when known
    ticking: bool | None = None  # other servers: whether their game ticks during the pregen

    @property
    def is_steel(self) -> bool:
        return self.kind in ("release", "commit")

    @property
    def bin_dir(self) -> Path:
        if self.kind == "release":
            return RELEASE_BIN_DIR / self.id
        if self.kind == "commit":
            return COMMIT_BIN_DIR / self.sha
        # Both ticking variants of a server share its files.
        return RIVAL_BIN_DIR / self.id.split("#")[0].replace("@", "-").replace("+", "_")

    @property
    def binary(self) -> Path:
        return self.bin_dir / "steel"

    @property
    def ready(self) -> bool:
        if not self.is_steel:
            return (self.bin_dir / "READY").exists()  # written last by rivals.prepare
        return self.binary.exists() and (self.bin_dir / "worlds.toml").exists()


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=CLONE, check=True, capture_output=True, text=True).stdout.strip()


def is_ancestor(a: str, b: str) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", a, b], cwd=CLONE).returncode == 0


_fetched = False


def ensure_clone() -> None:
    """Blobless clone of upstream on first use, then one fetch per invocation."""
    global _fetched
    if _fetched:
        return
    if not (CLONE / ".git").exists():
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        log(f"cloning {UPSTREAM} (blobless) into {CLONE}")
        subprocess.run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", UPSTREAM, str(CLONE)], check=True)
    else:
        log("fetching upstream")
        subprocess.run(["git", "fetch", "--quiet", "--tags", "--force", "origin"], cwd=CLONE, check=True)
    _fetched = True


def _github_token() -> str | None:
    """GITHUB_TOKEN, else the gh CLI's login; anonymous calls are limited to 60 an hour."""
    if token := os.environ.get("GITHUB_TOKEN"):
        return token
    if shutil.which("gh") is None:
        return None
    proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def github(path: str, repo: str = OWNER_REPO):
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}{path}", headers={"Accept": "application/vnd.github+json", "User-Agent": "steel-cps-history"})
    if token := _github_token():
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def load_prs() -> list[dict]:
    return json.loads(PRS_FILE.read_text())["prs"]


def releases() -> list[Point]:
    """Every release with a Linux binary that can run the benchmark, oldest first."""
    ensure_clone()
    pr_list = load_prs()
    points = []
    for rel in github("/releases?per_page=100"):
        asset = next((a for a in rel["assets"] if a["name"] == RELEASE_ASSET), None)
        if asset is None or rel["draft"]:
            continue
        try:
            sha = git("rev-parse", f"{rel['tag_name']}^{{commit}}")
        except subprocess.CalledProcessError:
            continue
        if not is_ancestor(PREGEN_COMMIT, sha):
            continue
        date = git("show", "-s", "--format=%cI", sha)
        points.append(Point(id=rel["tag_name"], kind="release", label=rel["tag_name"].split("+")[0],
                            sha=sha, date=date, asset_url=asset["browser_download_url"],
                            mc=rel["tag_name"].partition("+mc")[2]))
    points.sort(key=lambda p: p.date)
    # Label each release with the CPS PRs it is the first to contain.
    for pr in pr_list:
        merge = git("rev-parse", f"{pr['merge']}^{{commit}}")
        first = next((p for p in points if is_ancestor(merge, p.sha)), None)
        if first:
            first.prs.append(pr["number"])
    return points


PR_SCOPES = ("off", "claimed", "all")


def prs_in_scope(scope: str) -> list[dict]:
    """`claimed`: PRs that reported a CPS gain. `all`: every perf PR. Milestones never: releases cover them."""
    if scope == "off":
        return []
    wanted = {"cps"} if scope == "claimed" else {"cps", "partial", "none"}
    return [pr for pr in load_prs() if pr["claim"] in wanted]


def pr_commits(scope: str = "all") -> list[Point]:
    """Merge commit and first parent of each PR in `scope`, deduplicated, oldest first."""
    ensure_clone()
    by_sha: dict[str, Point] = {}
    for pr in prs_in_scope(scope):
        merge = git("rev-parse", f"{pr['merge']}^{{commit}}")
        parent = git("rev-parse", f"{merge}^1")
        for sha, role in ((parent, f"before #{pr['number']}"), (merge, f"after #{pr['number']}")):
            if sha in by_sha:
                by_sha[sha].role += f", {role}"
                continue
            date, subject = git("show", "-s", "--format=%cI%x00%s", sha).split("\x00", 1)
            by_sha[sha] = Point(id=sha, kind="commit", label=sha[:9], sha=sha, date=date, role=role)
    return sorted(by_sha.values(), key=lambda p: p.date)


def _store_defaults(point: Point) -> None:
    """Keep that version's default configs; their shape changes between versions."""
    for name in ("worlds.toml", "config.toml"):
        (point.bin_dir / name).write_text(git("show", f"{point.sha}:package-content/{name}"))


def prepare(point: Point) -> None:
    """Download or build the binary for `point` unless it is cached."""
    if point.ready:
        return
    ensure_clone()
    point.bin_dir.mkdir(parents=True, exist_ok=True)
    if point.kind == "release":
        log(f"downloading {point.id}")
        common.download(point.asset_url, point.binary, mode=0o755)
    else:
        git("checkout", "-q", "--detach", "--force", point.sha)
        log(f"building {point.sha[:9]} ({point.role})")
        started = time.monotonic()
        env = dict(os.environ, CARGO_TARGET_DIR=str(TARGET_DIR))
        _cargo_build(env, point)
        shutil.copy2(TARGET_DIR / "release" / "steel", point.binary)
        log(f"built {point.sha[:9]} in {time.monotonic() - started:.0f}s")
    _store_defaults(point)


def _cargo_build(env: dict[str, str], point: Point) -> None:
    """Build `steel`; under the live dashboard its output goes to the status line, not the terminal."""
    argv = ["cargo", "build", "--release", "--locked", "-p", "steel", "--features", RELEASE_FEATURES]
    if not common.reporter.live:
        if subprocess.run(argv, cwd=CLONE, env=env).returncode != 0:
            raise RuntimeError(f"build failed for {point.sha}")
        return
    proc = subprocess.Popen(argv, cwd=CLONE, env=dict(env, CARGO_TERM_COLOR="never"), stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    tail: list[str] = []
    try:
        for line in proc.stderr:
            line = line.rstrip()
            if line:
                tail = (tail + [line])[-20:]
                common.status(detail=line.strip())
                common.poll()
    finally:
        if proc.poll() is None:  # stopped: take cargo's rustc processes down too
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"build failed for {point.sha}:\n" + "\n".join(tail))


SPREADS = ("time", "prs")


def shipped_perf_prs(points: list[Point]) -> list[list[int]]:
    """For each point, the perf PRs it is the first to ship (milestones left out)."""
    perf = {pr["number"] for pr in load_prs() if pr["claim"] != "milestone"}
    return [[n for n in p.prs if n in perf] for p in points]


def step_prs(releases: list[Point], chosen: list[Point]) -> list[list[int]]:
    """For each chosen release, the perf PRs first shipped since the previous chosen one."""
    shipped = shipped_perf_prs(releases)
    index = {p.id: i for i, p in enumerate(releases)}
    steps, prev = [], None
    for c in chosen:
        i = index[c.id]
        steps.append([] if prev is None else [n for prs in shipped[prev + 1:i + 1] for n in prs])
        prev = i
    return steps


def _timestamps(points: list[Point]) -> list[float]:
    from datetime import datetime

    return [datetime.fromisoformat(p.date).timestamp() for p in points]


def _pick_by_time(points: list[Point], count: int) -> list[Point]:
    times = _timestamps(points)
    chosen = {0, len(points) - 1}
    for k in range(1, count - 1):
        target = times[0] + k * (times[-1] - times[0]) / (count - 1)
        free = [i for i in range(len(points)) if i not in chosen]
        chosen.add(min(free, key=lambda i: abs(times[i] - target)))
    return [points[i] for i in sorted(chosen)]


def _pick_by_prs(points: list[Point], count: int) -> list[Point] | None:
    """Points with about the same number of perf PRs between neighbours; None if no PRs.

    Exact minimum of the sum of squared PR gaps, by dynamic programming. Nearest-target
    picking fails here because PRs arrive in lumps (v0.15.4 ships seven). Squared time
    gaps, as fractions of the whole span, break ties: they add less than 1 in total, and
    two different integer PR splits of the same total always differ by at least 2.
    """
    shipped = shipped_perf_prs(points)
    pos = [0]
    for prs in shipped[1:]:  # PRs already in the first point fall in no step
        pos.append(pos[-1] + len(prs))
    if pos[-1] == 0:
        return None
    times = _timestamps(points)
    span = (times[-1] - times[0]) or 1

    def gap(a: int, b: int) -> float:
        return (pos[b] - pos[a]) ** 2 + ((times[b] - times[a]) / span) ** 2

    n, inf = len(points), float("inf")
    best = [[inf] * n for _ in range(count)]
    back = [[0] * n for _ in range(count)]
    best[0][0] = 0.0
    for j in range(1, count):
        for i in range(j, n):
            for a in range(j - 1, i):
                cost = best[j - 1][a] + gap(a, i)
                if cost < best[j][i]:
                    best[j][i], back[j][i] = cost, a
    path = [n - 1]
    for j in range(count - 1, 0, -1):
        path.append(back[j][path[-1]])
    return [points[i] for i in reversed(path)]


def pick_evenly(points: list[Point], count: int, spread: str = "time") -> list[Point]:
    """`count` points, first and last always included, spread evenly in time or by perf PRs."""
    if count >= len(points):
        return list(points)
    if count <= 1:
        return [points[-1]]
    if spread == "prs" and (picked := _pick_by_prs(points, count)):
        return picked
    return _pick_by_time(points, count)
