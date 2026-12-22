"""Other Rust Minecraft servers to compare with Steel: Horizon and Pumpkin, latest releases.

Each one generates the same square of chunks as Steel's PREGEN_SIZE (centred on chunk 0, 0,
same seed) through the same harness, so CPU, memory and background checks match:

- Horizon has its own `/pregen`, typed on its console; chunks/s comes from its own final
  log line, as Steel's does. Its release reads Minecraft's data from your own copy of the
  game, prepared once with its `horizon-prepare` (about 1 GB in the cache).
- Pumpkin has no pregen and logs nothing when chunks finish, so the square is force-loaded
  with `/forceload` and the pregen ends when its CPU use drops back to idle.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tarfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from common import download, log
from runner import BENCH_PORT, Driver, Settings, tree_cpu_secs
from sources import Point, github

COMPARE_CHOICES = ("off", "horizon", "pumpkin", "both")
# Whether other servers' games tick during the pregen. Steel's pregen always runs before its game
# loop starts, so "off" (/tick freeze before the pregen) is the like-for-like default.
TICKING_CHOICES = ("off", "on", "both")
FROZEN_SUFFIX = "#frozen"


def chosen(compare: str) -> list[str]:
    return {"off": [], "both": ["horizon", "pumpkin"]}.get(compare, [compare])


def _digest(path: Path, algo: str) -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _latest_release(repo: str, asset_name: str) -> tuple[dict, dict]:
    rel = github("/releases/latest", repo)
    asset = next((a for a in rel["assets"] if a["name"] == asset_name), None)
    if asset is None:
        raise RuntimeError(f"{repo} {rel['tag_name']} has no {asset_name}")
    return rel, asset


# --- Horizon -------------------------------------------------------------------------------

HORIZON_REPO = "horizon-rust/horizon"
HORIZON_ASSET = "horizon-server-linux-x86_64.tar.gz"
HORIZON_DIR = "horizon-server-linux-x86_64"  # inside the tarball
PISTON_META = "https://piston-meta.mojang.com/v1/packages"


def horizon_point() -> Point:
    rel, asset = _latest_release(HORIZON_REPO, HORIZON_ASSET)
    tag = rel["tag_name"]
    lock = github(f"/contents/research-lock.json?ref={tag}", HORIZON_REPO)
    mc = json.loads(base64.b64decode(lock["content"]))["minecraft"]["version"]
    return Point(id=f"horizon@{tag}", kind="horizon", label=f"Horizon {tag}", sha="", date=rel["published_at"],
                 asset_url=asset["browser_download_url"], mc=mc)


def _launcher_dirs(extra: str | None) -> list[Path]:
    """Launcher folders that may hold your Minecraft: --minecraft-dir, the official launcher's, Prism's."""
    home = Path.home()
    return ([Path(extra)] if extra else []) + [
        home / ".minecraft", home / ".var/app/com.mojang.Minecraft/.minecraft",
        home / ".local/share/PrismLauncher", home / ".var/app/org.prismlauncher.PrismLauncher/data/PrismLauncher",
    ]


def _find_client_jar(version: str, sha1: str, minecraft_dir: str | None) -> tuple[Path, Path]:
    """Your own Minecraft client jar for `version`, checked against Horizon's pin, and its launcher folder.

    The official launcher keeps it in versions/, Prism in libraries/; both keep assets/ and
    libraries/ at the top.
    """
    for root in _launcher_dirs(minecraft_dir):
        for jar in (root / "versions" / version / f"{version}.jar",
                    root / "libraries/com/mojang/minecraft" / version / f"minecraft-{version}-client.jar"):
            if jar.exists() and _digest(jar, "sha1") == sha1:
                return jar, root
    raise RuntimeError(
        f"Horizon needs your own Minecraft Java Edition {version}: launch {version} once from the official "
        f"launcher or Prism Launcher, or pass --minecraft-dir with your launcher's game folder.")


def _fetch_pinned(url: str, sha1: str, out: Path) -> None:
    if out.exists() and _digest(out, "sha1") == sha1:
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    download(url, out)
    if _digest(out, "sha1") != sha1:
        out.unlink()
        raise RuntimeError(f"{url} does not match its SHA-1 {sha1}")


def prepare_horizon(point: Point, minecraft_dir: str | None) -> None:
    """Download the release, then build its game files from your own Minecraft install."""
    root = point.bin_dir / HORIZON_DIR
    if not (root / "horizon-server").exists():
        log(f"downloading {point.label}")
        tarball = point.bin_dir / HORIZON_ASSET
        download(point.asset_url, tarball)
        with tarfile.open(tarball) as tar:
            tar.extractall(point.bin_dir, filter="data")
        tarball.unlink()

    pin = json.loads((root / "research-lock.json").read_text())["minecraft"]
    version = pin["version"]
    client, launcher = _find_client_jar(version, pin["client_sha1"], minecraft_dir)

    # A folder laid out like the official launcher's, pointing at your launcher's files. The
    # version JSON, its asset index and the server jar are Mojang's public files, fetched by
    # the exact SHA-1 Horizon pins.
    shim = point.bin_dir / "minecraft-dir"
    version_dir = shim / "versions" / version
    version_json = version_dir / f"{version}.json"
    _fetch_pinned(f"{PISTON_META}/{pin['manifest_sha1']}/{version}.json", pin["manifest_sha1"], version_json)
    manifest = json.loads(version_json.read_text())
    index = manifest["assetIndex"]
    _fetch_pinned(index["url"], index["sha1"], shim / "assets/indexes" / f"{index['id']}.json")
    server = manifest["downloads"]["server"]
    server_jar = point.bin_dir / f"server-{version}.jar"
    _fetch_pinned(server["url"], server["sha1"], server_jar)
    for link, target in ((version_dir / f"{version}.jar", client), (shim / "assets/objects", launcher / "assets/objects"),
                         (shim / "libraries", launcher / "libraries")):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(target)

    log(f"preparing {point.label}'s game files from your Minecraft {version} (a minute or two, about 1 GB)")
    started = time.monotonic()
    proc = subprocess.run([str(root / "horizon-prepare"), "--prepare", "--server-jar", str(server_jar),
                           "--minecraft-dir", str(shim), "--root", str(root)],
                          cwd=point.bin_dir, capture_output=True, text=True)  # vanilla's data generator writes logs/ here
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-15:])
        raise RuntimeError(f"horizon-prepare failed (it needs Java {pin.get('java_major', '')}):\n{tail}")
    log(f"prepared {point.label} in {time.monotonic() - started:.0f}s")


class HorizonDriver(Driver):
    name = "Horizon"
    READY = "For help, type"
    DONE = re.compile(r"Done\. Pregenerating \S+: (\d+) of (\d+) chunks \([\d.]+%\), ([\d.]+) chunks/s")

    def setup(self, run_dir, settings):
        exe = self.point.bin_dir / HORIZON_DIR / "horizon-server"
        subprocess.run([str(exe), "--dir", str(run_dir), "init", "--eula", "--world", "world", "--seed", settings.seed,
                        "--port", str(BENCH_PORT), "--no-whitelist", "--offline", "--yes"],
                       check=True, capture_output=True, text=True)
        toml = run_dir / "server.toml"
        text = toml.read_text()
        for old, new in (('[properties]\n', '[properties]\nhorizon-pregen = true\n'),
                         ('bind = ""                    # listen', 'bind = "127.0.0.1"           # listen'),
                         ('bind = "127.0.0.1:8130"', 'bind = ""'),  # no web panel
                         ('every = "6h"', 'every = "0"'),  # no backups
                         ('restart_on_crash = true', 'restart_on_crash = false')):
            if old not in text:
                raise RuntimeError(f"Horizon's server.toml changed shape: no {old.strip()!r}")
            text = text.replace(old, new, 1)
        toml.write_text(text)
        return [str(exe), "--dir", str(run_dir), "run"], dict(os.environ, TERM="dumb")

    def ready(self, line):
        return self.READY in line

    def begin(self, proc, settings):
        # Radius in blocks: a square of side 2 * (radius / 16) + 1 chunks, around the chunk
        # holding block (8, 8), which is chunk (0, 0) like Steel's.
        proc.stdin.write(f"pregen start {settings.size // 2 * 16} square 8 8\n")
        proc.stdin.flush()

    def finished(self, line, proc, settings):
        if line and (m := self.DONE.search(line)):
            chunks, cps = int(m[1]), float(m[3])
            return {"chunks": chunks, "secs": round(chunks / cps, 2), "cps": cps}
        return None


# --- Pumpkin -------------------------------------------------------------------------------

PUMPKIN_REPO = "Pumpkin-MC/Pumpkin"
PUMPKIN_ASSET = "pumpkin-X64-Linux"
FORCELOAD_MAX_SIDE = 16  # /forceload takes at most 256 chunks per command

# Only what the benchmark needs; Pumpkin fills in the rest with its defaults. Telemetry,
# Bedrock, query and LAN discovery are off, and it listens on 127.0.0.1 only.
PUMPKIN_CONFIG = """seed = "{seed}"

[networking.java]
address = "127.0.0.1:{port}"

[networking.bedrock]
enabled = false

[networking.query]
enabled = false

[networking.lan_broadcast]
enabled = false

[telemetry]
enabled = false
"""


def pumpkin_point() -> Point:
    rel, asset = _latest_release(PUMPKIN_REPO, PUMPKIN_ASSET)
    tag = rel["tag_name"]  # e.g. 0.3.0+26.4-26.70: Java 26.4, Bedrock 26.70
    return Point(id=f"pumpkin@{tag}", kind="pumpkin", label=f"Pumpkin {tag.split('+')[0]}", sha="",
                 date=rel["published_at"], asset_url=asset["browser_download_url"],
                 mc=tag.partition("+")[2].split("-")[0])


def prepare_pumpkin(point: Point, _minecraft_dir: str | None) -> None:
    log(f"downloading {point.label}")
    binary = point.bin_dir / "pumpkin"
    download(point.asset_url, binary)
    sums = point.bin_dir / "checksums.sha256"
    download(point.asset_url.rsplit("/", 1)[0] + "/checksums.sha256", sums)
    want = next((line.split()[0] for line in sums.read_text().splitlines() if line.endswith(PUMPKIN_ASSET)), None)
    if want != _digest(binary, "sha256"):
        binary.unlink()
        raise RuntimeError(f"{point.label}'s binary does not match its published SHA-256")
    binary.chmod(0o755)


class PumpkinDriver(Driver):
    name = "Pumpkin"
    READY = "Server is now running"
    SAMPLE_SECS = 0.1
    QUIET_SECS = 2.0  # this long below the busy line ends the pregen
    IDLE_CORES = 1.0  # Pumpkin idles at about 0.3 cores with the square loaded
    BUSY_SHARE = 0.2  # of the peak: above it counts as still generating
    START_WITHIN_SECS = 30.0

    def setup(self, run_dir, settings):
        (run_dir / "pumpkin.toml").write_text(PUMPKIN_CONFIG.format(seed=settings.seed, port=BENCH_PORT))
        return [str(self.point.bin_dir / "pumpkin")], dict(os.environ, TERM="dumb")

    def ready(self, line):
        return self.READY in line

    def begin(self, proc, settings):
        half = settings.size // 2
        for x in range(-half, half + 1, FORCELOAD_MAX_SIDE):
            for z in range(-half, half + 1, FORCELOAD_MAX_SIDE):
                x2, z2 = min(x + FORCELOAD_MAX_SIDE - 1, half), min(z + FORCELOAD_MAX_SIDE - 1, half)
                proc.stdin.write(f"forceload add {x * 16} {z * 16} {x2 * 16} {z2 * 16}\n")
        proc.stdin.flush()
        self.t0 = self.t = time.monotonic()
        self.cpu0 = self.cpu = tree_cpu_secs(proc.pid) or 0.0
        self.peak, self.last_busy, self.cpu_at_busy = 0.0, None, self.cpu0

    def finished(self, line, proc, settings):
        now = time.monotonic()
        if now - self.t < self.SAMPLE_SECS:
            return None
        cpu = tree_cpu_secs(proc.pid) or self.cpu
        rate = (cpu - self.cpu) / (now - self.t)
        self.t, self.cpu = now, cpu
        self.peak = max(self.peak, rate)
        if rate > max(self.IDLE_CORES, self.BUSY_SHARE * self.peak):
            self.last_busy, self.cpu_at_busy = now, cpu
        if self.last_busy is None:
            if now - self.t0 > self.START_WITHIN_SECS:
                raise RuntimeError("Pumpkin never started generating after /forceload")
            return None
        if now - self.last_busy < self.QUIET_SECS:
            return None
        chunks, secs = settings.size ** 2, self.last_busy - self.t0
        return {"chunks": chunks, "secs": round(secs, 2), "cps": round(chunks / secs, 1),
                "cpu_secs": self.cpu_at_busy - self.cpu0, "end": "cpu-idle"}


@dataclass
class Rival:
    key: str
    name: str
    repo: str
    point: Callable[[], Point]  # its latest release
    prepare: Callable[[Point, str | None], None]  # download, and whatever else it needs to run
    driver: type[Driver]
    method: str


RIVALS = {
    "horizon": Rival("horizon", "Horizon", HORIZON_REPO, horizon_point, prepare_horizon, HorizonDriver,
                     "its own /pregen; chunks/s from its final log line"),
    "pumpkin": Rival("pumpkin", "Pumpkin", PUMPKIN_REPO, pumpkin_point, prepare_pumpkin, PumpkinDriver,
                     "/forceload of the square; ends when its CPU use drops back to idle"),
}


def points(compare: str, ticking: str = "off") -> list[Point]:
    """Latest release of each chosen server; with ticking "both", once frozen and once ticking."""
    out = []
    for key in chosen(compare):
        p = RIVALS[key].point()
        if ticking in ("off", "both"):
            out.append(replace(p, id=p.id + FROZEN_SUFFIX, ticking=False))
        if ticking in ("on", "both"):
            out.append(replace(p, ticking=True, label=f"{p.label} · ticking"))
    return out


def prepare(point: Point, minecraft_dir: str | None = None) -> None:
    if point.ready:
        return
    point.bin_dir.mkdir(parents=True, exist_ok=True)
    RIVALS[point.kind].prepare(point, minecraft_dir)
    (point.bin_dir / "READY").write_text("")
