"""Run one pregen benchmark, and estimate how long a plan will take."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sources import Point

# Same seed and window as https://steelmc.dev/reference/benchmarks/
DEFAULT_SEED = "8500081009970950196"
DEFAULT_WINDOW = 64
BENCH_PORT = 25599  # avoid clashing with a dev server on 25565
CALIBRATION_SIZE = 33

# Measured on an i5-12500H: chunks/s holds steady up to about 101x101 and falls by
# ~20-30% beyond it (more than one pregen window, more resident chunks).
STEADY_MAX_SIZE = 101
LARGE_SIZE_PENALTY = 1.3
LARGE_SIZE_RAMP = 50  # sizes over which the penalty phases in
MAX_COOLDOWN_SECS = 10.0

# Bumped when runs start recording new fields; older runs don't count toward resuming.
# 2: cpu_secs and peak_mb. (others_cores, added later, is optional: runs without it count as clean.)
RUN_FORMAT = 2
START_RE = re.compile(r"Preparing spawn area: (\d+) chunks")
DONE_RE = re.compile(r"Spawn area prepared: (\d+) chunks in ([\d.]+)s \(([\d.]+) chunks/s\)")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _cpu_secs(pid: int) -> float | None:
    """User + system CPU time of the whole process (all threads) so far."""
    try:
        # Fields after the ")" that closes the command name; utime and stime are 12th and 13th.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return None
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def _peak_mb(pid: int) -> float | None:
    """Peak resident memory of the process so far (VmHWM), in MiB."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except OSError:
        return None
    m = re.search(r"^VmHWM:\s+(\d+) kB", status, re.M)
    return int(m[1]) / 1024 if m else None


# More than this many cores used by other processes means the machine is busy; a desktop
# with a browser and editor open idles around 0.5.
BUSY_CORES = 1.5


def _process_cpu() -> dict[int, tuple[str, int]]:
    """pid -> (name, CPU clock ticks so far) for every process we can read."""
    out = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        name = stat[stat.index("(") + 1:stat.rindex(")")]
        fields = stat.rsplit(")", 1)[1].split()
        out[int(entry.name)] = (name, int(fields[11]) + int(fields[12]))
    return out


def busy_cores(sample_secs: float = 1.0) -> tuple[float, list[tuple[str, float]]]:
    """Cores used by other processes over a short sample, and the busiest few by name."""
    before, started = _process_cpu(), time.monotonic()
    time.sleep(sample_secs)
    after, elapsed = _process_cpu(), time.monotonic() - started
    per_name: dict[str, float] = {}
    for pid, (name, ticks) in after.items():
        if pid in before and pid != os.getpid():
            per_name[name] = per_name.get(name, 0.0) + (ticks - before[pid][1]) / os.sysconf("SC_CLK_TCK") / elapsed
    top = sorted(per_name.items(), key=lambda kv: -kv[1])
    return sum(per_name.values()), [(n, c) for n, c in top[:3] if c >= 0.1]


def _system_busy_secs() -> float | None:
    """CPU seconds all cores have spent busy since boot (idle and iowait excluded).

    System-wide, so it includes processes that started and exited in between, like the
    rustc processes of a cargo build.
    """
    try:
        fields = [int(v) for v in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:]]
    except (OSError, ValueError):
        return None
    user, nice, system, _idle, _iowait, irq, softirq, steal = fields[:8]  # guest time is inside user/nice
    return (user + nice + system + irq + softirq + steal) / os.sysconf("SC_CLK_TCK")


def _own_cpu_secs() -> float:
    t = os.times()
    return t.user + t.system


class Background:
    """CPU used by everything except the server and this tool, over one pregen."""

    def __init__(self, server_pid: int):
        self.server_pid = server_pid
        self.procs, self.system, self.own = _process_cpu(), _system_busy_secs(), _own_cpu_secs()
        self.started = time.monotonic()

    def finish(self, server_cpu_secs: float | None) -> tuple[float | None, list[tuple[str, float]]]:
        """(cores used by others, busiest others by name) since construction."""
        elapsed = time.monotonic() - self.started
        system, own, procs = _system_busy_secs(), _own_cpu_secs(), _process_cpu()
        if system is None or self.system is None or server_cpu_secs is None or elapsed <= 0:
            return None, []
        others = (system - self.system - server_cpu_secs - (own - self.own)) / elapsed
        # Names only cover processes still alive at the end; the total above covers all.
        tick = os.sysconf("SC_CLK_TCK")
        per_name: dict[str, float] = {}
        for pid, (name, ticks) in procs.items():
            if pid in (self.server_pid, os.getpid()):
                continue
            used = ticks - self.procs[pid][1] if pid in self.procs else ticks
            per_name[name] = per_name.get(name, 0.0) + used / tick / elapsed
        top = sorted(per_name.items(), key=lambda kv: -kv[1])[:3]
        return max(0.0, others), [(n, round(c, 2)) for n, c in top if c >= 0.1]


def is_clean(run: dict) -> bool:
    """False for runs where other programs used more than BUSY_CORES during the pregen."""
    return not run.get("noisy")


def _kill_group(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@dataclass
class Settings:
    size: int
    window: int = DEFAULT_WINDOW
    seed: str = DEFAULT_SEED
    world: str | None = None

    @property
    def key(self) -> str:
        return f"size={self.size},window={self.window},seed={self.seed},world={self.world or 'default'}"


def prepare_run_dir(run_dir: Path, point: Point, seed: str) -> None:
    if run_dir.exists():
        shutil.rmtree(run_dir)
    config = run_dir / "config"
    config.mkdir(parents=True)
    worlds = (point.bin_dir / "worlds.toml").read_text()
    worlds, n = re.subn(r'(?m)^seed = ".*"$', f'seed = "{seed}"', worlds, count=1)
    if n != 1:
        raise RuntimeError(f"no root `seed = \"...\"` line in {point.id}'s worlds.toml")
    (config / "worlds.toml").write_text(worlds)
    server = (point.bin_dir / "config.toml").read_text()
    server = re.sub(r"(?m)^server_port = \d+$", f"server_port = {BENCH_PORT}", server)
    (config / "config.toml").write_text(server)


def run_once(point: Point, settings: Settings, tmpfs: str, timeout: float) -> dict:
    """Start the server, wait for the pregen log line, then kill it (the world is thrown away)."""
    run_dir = Path(tmpfs) / "steel-cps-run"
    prepare_run_dir(run_dir, point, settings.seed)
    env = dict(os.environ, PREGEN_SIZE=str(settings.size), PREGEN_WINDOW_SIZE=str(settings.window), TERM="dumb")
    if settings.world:
        env["WORLD_IDENTIFIER"] = settings.world
    started = time.monotonic()
    proc = subprocess.Popen(
        [str(point.binary)], cwd=run_dir, env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    )
    result, startup, cpu_at_start, background, tail = None, None, None, None, []
    # Killing the process group closes stdout, which ends the read loop even if the
    # server hangs without printing anything.
    timed_out = threading.Event()
    watchdog = threading.Timer(timeout, lambda: (timed_out.set(), _kill_group(proc)))
    watchdog.start()
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = ANSI_RE.sub("", raw).rstrip()
            tail = (tail + [line])[-40:]
            if startup is None and START_RE.search(line):
                startup = time.monotonic() - started
                cpu_at_start = _cpu_secs(proc.pid)
                background = Background(proc.pid)
            if m := DONE_RE.search(line):
                result = {"chunks": int(m[1]), "secs": float(m[2]), "cps": float(m[3])}
                # Read before the kill: the process is still alive and idle here.
                cpu_now, peak = _cpu_secs(proc.pid), _peak_mb(proc.pid)
                if cpu_now is not None and cpu_at_start is not None:
                    result["cpu_secs"] = round(cpu_now - cpu_at_start, 2)
                if background is not None:
                    others, top = background.finish(result.get("cpu_secs"))
                    if others is not None:
                        result["others_cores"] = round(others, 2)
                        result["others_top"] = top
                        result["noisy"] = others > BUSY_CORES
                if peak is not None:
                    result["peak_mb"] = round(peak, 1)
                break
    finally:
        watchdog.cancel()
        _kill_group(proc)
        proc.wait()
        shutil.rmtree(run_dir, ignore_errors=True)
    if result is None:
        reason = f"timed out after {timeout:.0f}s" if timed_out.is_set() else f"exited with code {proc.returncode}"
        raise RuntimeError(f"{reason} before 'Spawn area prepared'; last output:\n" + "\n".join(tail))
    result["format"] = RUN_FORMAT
    result["startup"] = round(startup or 0.0, 2)
    result["wall"] = round(time.monotonic() - started, 2)
    return result


def size_penalty(size: int) -> float:
    over = max(0, size - STEADY_MAX_SIZE) / LARGE_SIZE_RAMP
    return 1 + (LARGE_SIZE_PENALTY - 1) * min(1.0, over)


def cooldown_for(pregen_secs: float) -> float:
    """Idle as long as the run lasted, capped; short runs barely heat the CPU."""
    return min(MAX_COOLDOWN_SECS, pregen_secs)


@dataclass
class Anchor:
    timestamp: float
    cps: float
    overhead_secs: float  # startup + teardown, independent of size


@dataclass
class Calibration:
    """Small runs of the oldest and latest selected releases; others are interpolated by date."""

    size: int
    anchors: list[Anchor]  # oldest first

    def _anchor_at(self, point: Point) -> Anchor:
        t = datetime.fromisoformat(point.date).timestamp()
        a, b = self.anchors[0], self.anchors[-1]
        f = 0.0 if b.timestamp == a.timestamp else min(1.0, max(0.0, (t - a.timestamp) / (b.timestamp - a.timestamp)))
        lerp = lambda x, y: x + (y - x) * f
        return Anchor(t, lerp(a.cps, b.cps), lerp(a.overhead_secs, b.overhead_secs))

    def run_secs(self, point: Point, size: int) -> float:
        anchor = self._anchor_at(point)
        pregen = size * size / anchor.cps * size_penalty(size)
        return pregen + anchor.overhead_secs + cooldown_for(pregen)

    def plan_secs(self, points: list[Point], size: int, runs: int, done: dict[str, int] | None = None) -> float:
        """Seconds for `runs` runs of each point, minus runs already recorded in `done`."""
        done = done or {}
        return sum(max(0, runs - done.get(p.id, 0)) * self.run_secs(p, size) for p in points)

    def largest_size_within(self, budget_secs: float, points: list[Point], runs: int, lo: int, hi: int,
                            done_at=None) -> int | None:
        """`done_at(size)` gives the runs already recorded per point at that size, if any."""
        best = None
        for size in range(lo, hi + 1, 2):
            if self.plan_secs(points, size, runs, done_at(size) if done_at else None) > budget_secs:
                break
            best = size
        return best


def calibrate(oldest: Point, latest: Point, tmpfs: str, timeout: float) -> Calibration:
    anchors = []
    for point in [latest] if oldest.id == latest.id else [oldest, latest]:
        run = run_once(point, Settings(size=CALIBRATION_SIZE), tmpfs, timeout)
        anchors.append(Anchor(datetime.fromisoformat(point.date).timestamp(), run["cps"], max(0.0, run["wall"] - run["secs"])))
    return Calibration(size=CALIBRATION_SIZE, anchors=anchors)
