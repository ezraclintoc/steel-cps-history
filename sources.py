"""Where benchmark binaries come from: GitHub release downloads, or builds of PR commits."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from common import CACHE_DIR, PRS_FILE, log

OWNER_REPO = "Steel-Foundation/SteelMC"
UPSTREAM = f"https://github.com/{OWNER_REPO}"
API = f"https://api.github.com/repos/{OWNER_REPO}"
CLONE = CACHE_DIR / "steel"  # private blobless clone of upstream
TARGET_DIR = CACHE_DIR / "target"
RELEASE_BIN_DIR = CACHE_DIR / "releases"
COMMIT_BIN_DIR = CACHE_DIR / "commits"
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

    id: str  # release tag, or full commit SHA
    kind: str  # "release" | "commit"
    label: str
    sha: str
    date: str  # ISO commit date
    prs: list[int] = field(default_factory=list)  # CPS PRs first shipped here (releases)
    role: str = ""  # "before #N" / "after #N" (commits)
    asset_url: str = ""

    @property
    def bin_dir(self) -> Path:
        if self.kind == "release":
            return RELEASE_BIN_DIR / self.id
        return COMMIT_BIN_DIR / self.sha

    @property
    def binary(self) -> Path:
        return self.bin_dir / "steel"

    @property
    def ready(self) -> bool:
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


def github(path: str):
    req = urllib.request.Request(f"{API}{path}", headers={"Accept": "application/vnd.github+json", "User-Agent": "steel-cps-history"})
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
                            sha=sha, date=date, asset_url=asset["browser_download_url"]))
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
        tmp = point.binary.with_suffix(".part")
        req = urllib.request.Request(point.asset_url, headers={"User-Agent": "steel-cps-history"})
        with urllib.request.urlopen(req, timeout=300) as resp, open(tmp, "wb") as out:
            shutil.copyfileobj(resp, out)
        tmp.chmod(0o755)
        tmp.replace(point.binary)
    else:
        git("checkout", "-q", "--detach", "--force", point.sha)
        log(f"building {point.sha[:9]} ({point.role})")
        started = time.monotonic()
        env = dict(os.environ, CARGO_TARGET_DIR=str(TARGET_DIR))
        proc = subprocess.run(["cargo", "build", "--release", "--locked", "-p", "steel", "--features", RELEASE_FEATURES], cwd=CLONE, env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"build failed for {point.sha}")
        shutil.copy2(TARGET_DIR / "release" / "steel", point.binary)
        log(f"built {point.sha[:9]} in {time.monotonic() - started:.0f}s")
    _store_defaults(point)


def pick_evenly(points: list[Point], count: int) -> list[Point]:
    """`count` points spread evenly in time, always including the first and the last."""
    if count >= len(points):
        return list(points)
    if count <= 1:
        return [points[-1]]
    from datetime import datetime

    times = [datetime.fromisoformat(p.date).timestamp() for p in points]
    chosen = {0, len(points) - 1}
    for k in range(1, count - 1):
        target = times[0] + k * (times[-1] - times[0]) / (count - 1)
        free = [i for i in range(len(points)) if i not in chosen]
        chosen.add(min(free, key=lambda i: abs(times[i] - target)))
    return [points[i] for i in sorted(chosen)]
