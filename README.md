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

![The live dashboard while benchmarking: overall progress and time left, the release generating now with its server's cores and memory, a table of every point with its runs and median chunks per second as bars, and the latest log lines](example/live.png)

While benchmarking: progress and time left, the run in flight, every point's results so far,
and the log. `--plain` prints the log lines instead.

![The results viewer in a terminal: a braille line chart of chunks per second per release, and four small charts of CPU efficiency, cores busy, peak memory and startup time](example/viewer.png)

The results viewer: the same charts and tables as the page, in the terminal. With other
servers measured, their latest releases show as dotted levels on each chart.

## Usage

Requires Linux on x86_64, Python 3.10+ and git. Rust/cargo is only needed for per-PR builds.

```bash
python3 cps_history.py          # interactive setup, then benchmark + render
python3 cps_history.py view     # browse results in the terminal (--size N for another size)
python3 cps_history.py list     # releases, PR commits, cache state
python3 cps_history.py render   # rebuild site/index.html from results.json
python3 cps_history.py render --example   # refresh example/ and the README images
```

The interactive flow:

1. **Data points**: how many releases between v0.10.0 (the first with `PREGEN_SIZE`) and the
   latest. **Spread** picks them evenly in time, or *by perf PRs*: about the same number of
   `prs.json` PRs between each pair of neighbours, so each step in the chart covers a similar
   amount of perf work (PRs that ship together in one release can't be split). **Individual PRs** compiles PRs from `prs.json` at their
   merge commit and its parent: `off` (default), `claimed` (the 8 PRs that reported a CPS
   gain, about 2 h of builds) or `all` (every perf PR, about 5 h). **Compare with** adds the
   latest Horizon and/or Pumpkin release, and **Others tick** whether their game ticks while
   they generate (see [Other servers](#other-servers)).
2. **Calibration**: the oldest and latest selected releases run once at 33×33 (a few seconds).
3. **Size**: pick a region size, or a time budget and get the largest size that fits. The
   default is the largest size that finishes in about a minute (never below 33×33).
4. **Benchmarking**, on a live dashboard: overall progress and an estimate of the time left,
   the release running now (with a bar against its expected length, its server's cores and
   peak memory, and what other programs are using), each point's runs (`●` done, `·` to go,
   `+N` noisy) and median, and the log. Downloads and PR builds show their progress there
   too. Press `q` twice to stop. The run in flight is thrown away; finished runs are saved.
   When it ends, the log is printed to the terminal so the scrollback keeps it.

An interactive run ends in the results viewer. Its tabs are Overview, Steps, Metrics,
Releases, PRs and Compare (keys `1`–`6` or Tab). `←→` moves the selected release, `↑↓` scrolls, `s`
switches between sizes you've measured, `o` opens the web page in your browser, `q` quits.

Non-interactive: `--points 5 --runs 2 --size 51`, or `--points 21 --budget 30 --prs claimed`, or
`--points 7 --spread prs --size 51`, or `--points 1 --size 101 --compare both`. Ctrl+C stops cleanly: finished runs are already saved, and
the next run resumes from them. The dashboard shows whenever the output is a terminal;
`--plain` (or piping the output) prints timestamped log lines instead, as a CLI would.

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
- Every server and every run uses the same seed (`--seed`, shown on the page, the dashboard
  and the viewer). After each pregen, once its numbers are taken, the tool asks the server
  `/seed` and fails the run if it answers with a different one. Steel v0.17.1 and later,
  Horizon and Pumpkin answer. Older Steel releases read console commands only from a
  terminal, so their seed is set in their config but can't be confirmed this way.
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

## Other servers

`--compare horizon|pumpkin|both` (or the setup's **Compare with** row) also runs the latest
release of two other Rust servers. They generate the same square around chunk (0, 0), with the
same seed, through the same harness, so CPU, memory, startup and the background check match
Steel's runs. The page and the viewer's Compare tab put them next to the latest measured Steel
release, and every chart of Steel's history (chunks/s and each metric) draws each one as a
dotted level, so you can see when Steel passed it.

- **[Horizon](https://github.com/horizon-rust/horizon)** has its own `/pregen`, typed on its
  console. Its chunks/s comes from its own final log line, as Steel's does. Horizon's release
  reads Minecraft's data from your own copy of the game, so the first run prepares it with
  Horizon's `horizon-prepare`: about a minute, about 1 GB in `~/.cache/steel-cps-history`.
  It needs:
  - the Minecraft Java version Horizon pins (26.3 for v0.2.97), launched once from the
    official launcher or Prism Launcher (`--minecraft-dir` if yours lives elsewhere);
  - Java 25.

  The version JSON, asset index and server jar it pins are Mojang's public files; the tool
  fetches them by the SHA-1 Horizon pins, and checks your client jar against its pin too.
- **[Pumpkin](https://github.com/Pumpkin-MC/Pumpkin)** has no pregen command and logs nothing
  when chunks finish. The tool force-loads the square with `/forceload` (16×16 chunks per
  command), and the pregen ends when Pumpkin's CPU use falls back to idle. That end is accurate
  to about 0.1 s, so use 101×101 or larger for Pumpkin. Its binary is checked against the
  release's SHA-256. It runs with telemetry, Bedrock, query and LAN discovery off, on
  127.0.0.1 only.

**Ticking during the pregen.** Steel's pregen runs at startup, before its game loop starts, so
nothing ticks while it generates. Horizon and Pumpkin generate while their server is running.
`--ticking` (the setup's **Others tick** row) chooses what they do meanwhile:

- `off` (default): the tool sends `/tick freeze` before their pregen and waits for them to
  confirm it, so like Steel they only generate.
- `on`: their game keeps ticking; with no players online that's the force-loaded chunks and
  little else. These entries are labelled "ticking".
- `both`: each server twice, once each way.

Freezing barely changes the speed. On the i5-12500H at 99×99 (`--ticking both`, three runs
each, none noisy), frozen against ticking medians were 494 vs 490 chunks/s for Horizon and
538 vs 537 for Pumpkin: under 1%. Ticking costs Pumpkin about 2% more CPU per chunk, but it
uses only about 8 of the 16 threads while generating, so the tick work runs on spare cores. Afterwards Pumpkin idles at about 0.85
cores while ticking and 0 when frozen. Horizon idles at about 1 core either way, so its idle
load isn't the game tick. Runs recorded before this option ticked, and are labelled that way.

Pumpkin's end, found from its CPU use, was checked on disk. After the pregen the world was saved
in Anvil format and every one of the 10,201 chunks (101×101) had reached full status, in all
five runs checked, frozen and ticking.

Each server targets its own Minecraft version (Steel 26.3, Horizon 26.3, Pumpkin 26.4 at the
time of writing), and each counts the border ring it needs around the square its own way, so
treat small differences as noise. Comparisons use the Overworld only.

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
