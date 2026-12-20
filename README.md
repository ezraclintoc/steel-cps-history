# steel-cps-history

Benchmarks [SteelMC](https://github.com/Steel-Foundation/SteelMC) worldgen chunks per second
from the first release after block-for-block vanilla terrain parity (#183, 2026-05-20) to the
latest release, and renders the results as a self-contained web page.

**[Example page](example/index.html)**: 13 releases at 51×51, measured on an i5-12500H.
Download it and open it in a browser; it has no external dependencies.

## Usage

Requires Linux on x86_64, Python 3.10+ and git. Rust/cargo is only needed for per-PR builds.

```bash
python3 cps_history.py          # interactive setup, then benchmark + render
python3 cps_history.py list     # releases, PR commits, cache state
python3 cps_history.py render   # rebuild site/index.html from results.json
```

The interactive flow:

1. **Data points**: how many releases between v0.10.0 (the first with `PREGEN_SIZE`) and the
   latest, spread evenly in time. Individual PRs (`prs.json`, compiled at each merge commit
   and its parent) are off by default because each build takes minutes.
2. **Calibration**: the oldest and latest selected releases run once at 33×33 (a few seconds).
3. **Size**: pick a region size, or a time budget and get the largest size that fits. The
   default is the largest size that finishes in about a minute (never below 33×33).

Non-interactive: `--points 5 --runs 2 --size 51`, or `--points 21 --budget 30 [--prs]`.

Your results go to `results.json` and `site/index.html`, both gitignored.

## How it measures

- Release points are the official `steel-linux` binaries from GitHub releases. PR points are
  built in a private blobless clone of upstream at `~/.cache/steel-cps-history/steel`. Both
  are cached under `~/.cache/steel-cps-history/`.
- Each run is a fresh `PREGEN_SIZE` pregen on `/dev/shm`, with the seed and window from the
  [steelmc.dev benchmark page](https://steelmc.dev/reference/benchmarks/). Chunks/s is read
  from the server's own `Spawn area prepared` log line, then the server is killed (the world
  is thrown away).
- Runs are interleaved across points, with a cooldown as long as the run (capped at 10 s),
  so thermal drift spreads evenly.
- `results.json` is keyed by settings, so runs at different sizes sit side by side.
- Refuses to run on battery unless `--allow-battery` is given.

## Caveats

- Releases bundle several PRs, so release-to-release changes also include feature work.
  Use the per-PR option to isolate one PR.
- Minecraft 26.3 changed vanilla worldgen itself; the step at that release is a workload
  change, not a regression.
- Chunks/s stays roughly flat up to about 101×101 and drops beyond it, so compare results
  at the same size only.
