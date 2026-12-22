# steel-cps-history

Benchmarks [SteelMC](https://github.com/Steel-Foundation/SteelMC) worldgen chunks per second
from the first release after block-for-block vanilla terrain parity (#183, 2026-05-20) to the
latest release, and renders the results as a self-contained web page.

![The generated page: SteelMC worldgen chunks per second rising from 394 at v0.10.0 to 980 at v0.17.3, the change between releases, and small charts of CPU efficiency, cores busy, peak memory and startup time](example/screenshot.png)

The generated page, from an example run of all 21 releases at 51×51 on an i5-12500H
(13 of them with CPU and memory data). The full
page, with hover details and tables, is [example/index.html](example/index.html) (download it
and open it in a browser; it has no external dependencies).

![The interactive setup in a terminal: choosing data points along a release timeline, then a region size](example/tui.png)

The interactive setup: pick how many releases to measure, then a region size or time budget.

![The results viewer in a terminal: a braille line chart of chunks per second per release, and four small charts of CPU efficiency, cores busy, peak memory and startup time](example/viewer.png)

The results viewer: the same charts and tables as the page, in the terminal.

## Usage

Requires Linux on x86_64, Python 3.10+ and git. Rust/cargo is only needed for per-PR builds.

```bash
python3 cps_history.py          # interactive setup, then benchmark + render
python3 cps_history.py view     # browse results in the terminal (--size N for another size)
python3 cps_history.py list     # releases, PR commits, cache state
python3 cps_history.py render   # rebuild site/index.html from results.json
python3 cps_history.py render --example   # refresh example/ and both README images
```

The interactive flow:

1. **Data points**: how many releases between v0.10.0 (the first with `PREGEN_SIZE`) and the
   latest. **Spread** picks them evenly in time, or *by perf PRs*: about the same number of
   `prs.json` PRs between each pair of neighbours, so each step in the chart covers a similar
   amount of perf work (PRs that ship together in one release can't be split). **Individual PRs** compiles PRs from `prs.json` at their
   merge commit and its parent: `off` (default), `claimed` (the 8 PRs that reported a CPS
   gain, about 2 h of builds) or `all` (every perf PR, about 5 h).
2. **Calibration**: the oldest and latest selected releases run once at 33×33 (a few seconds).
3. **Size**: pick a region size, or a time budget and get the largest size that fits. The
   default is the largest size that finishes in about a minute (never below 33×33).

An interactive run ends in the results viewer. Its tabs are Overview, Steps, Metrics,
Releases and PRs (keys `1`–`5` or Tab). `←→` moves the selected release, `↑↓` scrolls, `s`
switches between sizes you've measured, `o` opens the web page in your browser, `q` quits.

Non-interactive: `--points 5 --runs 2 --size 51`, or `--points 21 --budget 30 --prs claimed`, or
`--points 7 --spread prs --size 51`. Ctrl+C stops cleanly: finished runs are already saved, and
the next run resumes from them.

Your results go to `results.json` and `site/index.html`, both gitignored. Images
(`--screenshots`, `--example`) need Chrome or Chromium.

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
- Besides chunks/s, each run records chunks per CPU-second, cores busy, peak memory (from
  `/proc` for the server process, all threads) and startup time, shown as small charts
  under the main one. Runs from before CPU and memory were recorded are kept for chunks/s
  but don't count toward resuming, so the next run tops them up.
- `results.json` is keyed by settings, so runs at different sizes sit side by side.
- Background activity is handled twice:
  - Before each run it samples what other processes use for a second. Above 1.5 cores (a
    compile, a game) it names the busiest and waits up to `--idle-wait` seconds (default
    120, `0` to skip).
  - During each pregen it measures the CPU everything else used: system-wide from
    `/proc/stat`, minus the server and the tool, so processes that start and exit mid-run
    (like a cargo build's `rustc`) still count. Above 1.5 cores the run is marked noisy and
    redone, up to twice. Noisy runs stay in `results.json` but are left out of medians and
    don't count toward resuming; the page and the viewer show how many were dropped.
- A run that doesn't finish within `--timeout` (default 900 s) is killed and recorded as failed.
- Refuses to run on battery unless `--allow-battery` is given.

## Caveats

- Releases bundle several PRs, so release-to-release changes also include feature work.
  Use the per-PR option to isolate one PR.
- Release binaries are built with Steel's `deadlock_detection` feature, which adds a little
  lock overhead. Every release has it, and PR commits are built with the same features as
  the release workflow (`stand-alone,deadlock_detection`), so all points are comparable.
- Minecraft 26.3 changed vanilla worldgen itself; the step at that release is a workload
  change, not a regression.
- Chunks/s stays roughly flat up to about 101×101 and drops beyond it, so compare results
  at the same size only.
