"""Run one pregen benchmark, and estimate how long a plan will take."""

from __future__ import annotations

import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import common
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
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Every server answers /seed on its console: "Seed: 123" (Steel) or "Seed: [123]" (Horizon, Pumpkin).
SEED_RE = re.compile(r"Seed: \[?(-?\d+)\]?")
SEED_CHECK_SECS = 5.0
FROZEN_RE = re.compile(r"game is frozen")  # /tick freeze's reply, in Horizon and Pumpkin
FREEZE_CONFIRM_SECS = 5.0
PORT_FREE_WAIT_SECS = 15.0  # a server just killed can hold the port for a moment
# Points that didn't answer /seed this session (Steel before v0.17.1 reads console input only
# from a terminal); they aren't asked again.
_NO_SEED_ANSWER: set[str] = set()


def _stat_fields(pid: int) -> list[str] | None:
    """Fields of /proc/<pid>/stat after the ")" that closes the command name."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return None


def tree_pids(root: int) -> set[int]:
    """`root` and every process descended from it (Horizon runs its engine as a child)."""
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and (fields := _stat_fields(int(entry.name))):
            children.setdefault(int(fields[1]), []).append(int(entry.name))
    pids, todo = set(), [root]
    while todo:
        pid = todo.pop()
        if pid not in pids:
            pids.add(pid)
            todo += children.get(pid, [])
    return pids


def tree_cpu_secs(root: int) -> float | None:
    """User + system CPU time of the server's processes (all threads) so far."""
    total, seen = 0, False
    for pid in tree_pids(root):
        if fields := _stat_fields(pid):
            # utime and stime are the 12th and 13th fields after the command name.
            total, seen = total + int(fields[11]) + int(fields[12]), True
    return total / os.sysconf("SC_CLK_TCK") if seen else None


def tree_peak_mb(root: int) -> float | None:
    """Largest peak resident memory (VmHWM) among the server's processes, in MiB."""
    peaks = []
    for pid in tree_pids(root):
        try:
            status = Path(f"/proc/{pid}/status").read_text()
        except OSError:
            continue
        if m := re.search(r"^VmHWM:\s+(\d+) kB", status, re.M):
            peaks.append(int(m[1]) / 1024)
    return max(peaks) if peaks else None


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
    common.sleep(sample_secs)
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
        self.server_pid = server_pid  # the root of the server's process tree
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
        server = tree_pids(self.server_pid)
        for pid, (name, ticks) in procs.items():
            if pid in server or pid == os.getpid():
                continue
            used = ticks - self.procs[pid][1] if pid in self.procs else ticks
            per_name[name] = per_name.get(name, 0.0) + used / tick / elapsed
        top = sorted(per_name.items(), key=lambda kv: -kv[1])[:3]
        return max(0.0, others), [(n, round(c, 2)) for n, c in top if c >= 0.1]


def is_clean(run: dict) -> bool:
    """False for runs where other programs used more than BUSY_CORES during the pregen."""
    return not run.get("noisy")


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill the server's process group, and any descendant that left it."""
    pids = tree_pids(proc.pid) if proc.poll() is None else set()
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    for pid in pids - {proc.pid}:
        try:
            os.kill(pid, signal.SIGKILL)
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


class Driver:
    """How to start one server's pregen of `settings.size`² chunks and read its result."""

    name = "Steel"

    def __init__(self, point: Point):
        self.point = point

    def setup(self, run_dir: Path, settings: Settings) -> tuple[list[str], dict[str, str]]:
        """Write the server's config into the empty `run_dir`; return its argv and environment."""
        raise NotImplementedError

    def ready(self, line: str) -> bool:
        """True on the log line where the pregen starts (or should be started)."""
        raise NotImplementedError

    def begin(self, proc: subprocess.Popen, settings: Settings) -> None:
        """Start the pregen; Steel's starts by itself."""

    def finished(self, line: str | None, proc: subprocess.Popen, settings: Settings) -> dict | None:
        """{"chunks", "secs", "cps"} once the pregen is done; called per log line and about 10× a second
        (`line` None). May add "cpu_secs" when the end is known only after the fact."""
        raise NotImplementedError


class SteelDriver(Driver):
    START_RE = re.compile(r"Preparing spawn area: (\d+) chunks")
    DONE_RE = re.compile(r"Spawn area prepared: (\d+) chunks in ([\d.]+)s \(([\d.]+) chunks/s\)")

    def setup(self, run_dir, settings):
        config = run_dir / "config"
        config.mkdir()
        worlds = (self.point.bin_dir / "worlds.toml").read_text()
        worlds, n = re.subn(r'(?m)^seed = ".*"$', f'seed = "{settings.seed}"', worlds, count=1)
        if n != 1:
            raise RuntimeError(f"no root `seed = \"...\"` line in {self.point.id}'s worlds.toml")
        (config / "worlds.toml").write_text(worlds)
        server = (self.point.bin_dir / "config.toml").read_text()
        server = re.sub(r"(?m)^server_port = \d+$", f"server_port = {BENCH_PORT}", server)
        (config / "config.toml").write_text(server)
        env = dict(os.environ, PREGEN_SIZE=str(settings.size), PREGEN_WINDOW_SIZE=str(settings.window), TERM="dumb")
        if settings.world:
            env["WORLD_IDENTIFIER"] = settings.world
        return [str(self.point.binary)], env

    def ready(self, line):
        return bool(self.START_RE.search(line))

    def finished(self, line, proc, settings):
        if line and (m := self.DONE_RE.search(line)):
            return {"chunks": int(m[1]), "secs": float(m[2]), "cps": float(m[3])}
        return None


def driver_for(point: Point) -> Driver:
    if point.is_steel:
        return SteelDriver(point)
    import rivals  # imports this module

    return rivals.RIVALS[point.kind].driver(point)


def _read_lines(stream, out: queue.Queue) -> None:
    for raw in stream:
        out.put(raw)
    out.put(None)


def _check_seed(proc: subprocess.Popen, lines: queue.Queue, want: str) -> bool | None:
    """Ask the server for its world seed after the pregen (timing is already taken).

    Asks once a second, since a console may start reading a moment after the pregen ends.
    True when it matches `want`, None when the server never answered; a different seed is an error.
    """
    deadline, asked = time.monotonic() + SEED_CHECK_SECS, 0.0
    while time.monotonic() < deadline:
        if time.monotonic() - asked >= 1.0:
            try:
                proc.stdin.write("seed\n")
                proc.stdin.flush()
            except OSError:
                return None
            asked = time.monotonic()
        common.poll()
        try:
            raw = lines.get(timeout=0.1)
        except queue.Empty:
            continue
        if raw is None:
            return None
        if m := SEED_RE.search(ANSI_RE.sub("", raw)):
            if m[1] != want:
                raise RuntimeError(f"generated with seed {m[1]}, not {want}")
            return True
    return None


def _wait_for_port(port: int) -> None:
    """Wait until `port` can be bound on 127.0.0.1, as the next server will need it."""
    deadline = time.monotonic() + PORT_FREE_WAIT_SECS
    while time.monotonic() < deadline:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return
            except OSError:
                pass
        common.sleep(0.2)


def _freeze(proc: subprocess.Popen, lines: queue.Queue) -> None:
    """/tick freeze, and wait for the server to confirm it."""
    proc.stdin.write("tick freeze\n")
    proc.stdin.flush()
    deadline = time.monotonic() + FREEZE_CONFIRM_SECS
    while time.monotonic() < deadline:
        common.poll()
        try:
            raw = lines.get(timeout=0.1)
        except queue.Empty:
            continue
        if raw is None:
            break
        if FROZEN_RE.search(raw):
            return
    raise RuntimeError("didn't confirm /tick freeze")


def run_once(point: Point, settings: Settings, tmpfs: str, timeout: float) -> dict:
    """Start the server, run one pregen, then kill it (the world is thrown away)."""
    driver = driver_for(point)
    run_dir = Path(tmpfs) / "steel-cps-run"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True)
    argv, env = driver.setup(run_dir, settings)
    _wait_for_port(BENCH_PORT)
    started = time.monotonic()
    proc = subprocess.Popen(
        argv, cwd=run_dir, env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    )
    common.status(phase="starting", point=point.id, pid=proc.pid)
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_read_lines, args=(proc.stdout, lines), daemon=True).start()
    result, startup, cpu_at_start, background, tail = None, None, None, None, []
    timed_out = exited = False
    try:
        while result is None:
            if time.monotonic() - started > timeout:
                timed_out = True
                break
            common.poll()
            try:
                raw = lines.get(timeout=0.1)
            except queue.Empty:
                raw = ""
            if raw is None:
                exited = True
                break
            line = ANSI_RE.sub("", raw).rstrip() if raw else None
            if line is not None:
                tail = (tail + [line])[-40:]
            if startup is None:
                if line is None or not driver.ready(line):
                    continue
                startup = time.monotonic() - started
                if point.ticking is False:
                    _freeze(proc, lines)
                cpu_at_start = tree_cpu_secs(proc.pid)
                background = Background(proc.pid)
                driver.begin(proc, settings)
                common.status(phase="generating", point=point.id, pid=proc.pid)
            result = driver.finished(line, proc, settings)
        if result is not None:
            # Read before the kill: the server is still alive and idle here.
            cpu_now, peak = tree_cpu_secs(proc.pid), tree_peak_mb(proc.pid)
            if "cpu_secs" not in result and cpu_now is not None and cpu_at_start is not None:
                result["cpu_secs"] = cpu_now - cpu_at_start
            if "cpu_secs" in result:
                result["cpu_secs"] = round(result["cpu_secs"], 2)
            others, top = background.finish(result.get("cpu_secs"))
            if others is not None:
                result["others_cores"] = round(others, 2)
                result["others_top"] = top
                result["noisy"] = others > BUSY_CORES
            if peak is not None:
                result["peak_mb"] = round(peak, 1)
            wall = time.monotonic() - started
            if point.id not in _NO_SEED_ANSWER:
                result["seed_ok"] = _check_seed(proc, lines, settings.seed)
                if result["seed_ok"] is None:
                    _NO_SEED_ANSWER.add(point.id)
                    common.log(f"{point.label} doesn't answer /seed, so its seed can't be confirmed (it's set in its config)")
    finally:
        _kill_tree(proc)
        proc.wait()
        shutil.rmtree(run_dir, ignore_errors=True)
        common.status(phase=None, pid=None)
    if result is None:
        reason = f"timed out after {timeout:.0f}s" if timed_out else f"exited with code {proc.returncode}" if exited else "stopped"
        raise RuntimeError(f"{driver.name}: {reason} before the pregen finished; last output:\n" + "\n".join(tail))
    result["format"] = RUN_FORMAT
    result["startup"] = round(startup or 0.0, 2)
    result["wall"] = round(wall, 2)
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

    def _anchor_for(self, point: Point) -> Anchor:
        # Other servers aren't calibrated; the slower Steel anchor is a rough stand-in.
        return self._anchor_at(point) if point.is_steel else min(self.anchors, key=lambda a: a.cps)

    def pregen_secs(self, point: Point, size: int) -> float:
        return size * size / self._anchor_for(point).cps * size_penalty(size)

    def run_secs(self, point: Point, size: int) -> float:
        pregen = self.pregen_secs(point, size)
        return pregen + self._anchor_for(point).overhead_secs + cooldown_for(pregen)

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
