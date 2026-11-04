# swift-async benchmark

Measures, for each SwiftPM project in `projects.json`:

1. **Transformation time**: how long `swift-async fix --skip-tests` takes to analyze and rewrite the project.
2. **Test suite time before vs. after** the transformation, in **debug** and **release**, with enough repetitions
   and controls to tell real effects from noise.

Everything ends up in a single `results/<timestamp>/results.json`.

## Quick start

```sh
python3 -m unittest discover tests          # the harness's own tests (parsing, statistics)

# A short smoke run (~20 min) to see that everything works
python3 bench.py all --rounds 3 --warmup 1 --transform-runs 2 --transform-warmup 1 --configs debug

# A/A calibration: the noise floor of this machine (see below)
python3 bench.py all --aa --rounds 30

# The real benchmark (Vapor: ~2.5 h for debug and release with 30 rounds)
python3 bench.py all
```

Requirements: macOS with Xcode/Swift (6.x), Python 3.10+ (standard library only), git. Run from a plain foreground
terminal (see the checklist).

### Resuming and phases

Each measurement is appended to a checkpoint (`transform.jsonl`, `builds.jsonl`, `sanity.jsonl`, `tests.jsonl`) as
soon as it's taken. An interrupted benchmark resumes where it stopped, with the settings and seed it was started with:

```sh
python3 bench.py all --results results/2026-10-29T15-00-00
```

The phases also run on their own, on the latest benchmark: `prepare`, `transform`, `build`, `test`, `report`.
`report` rebuilds `results.json` from the checkpoints at any time, also during a run.

### Adding a project

Add an entry to `projects.json`. `source` is a path relative to this directory or a git URL, `commit` pins the version:

```json
{ "name": "vapor", "source": "vapor", "commit": "271f04df", "configs": ["debug", "release"] }
```

## What happens

| Phase | What |
|---|---|
| prepare | Clones the project into `work.noindex/<project>/baseline` and `…/transformed` (`…/baseline-aa` for an A/A run) at the pinned commit. Resolves the baseline's dependencies, copies its `Package.resolved` to the other variants, and checks they all resolve the same versions. |
| transform | Builds swift-async in release mode from `async-swift-source` and records its commit, "dirty" flag and binary SHA-256 (a resumed benchmark refuses a different binary). Then: warm-ups plus N timed runs of `fix --skip-tests`, each on a freshly reset copy. Each run's diff is hashed to check that the **transformation is deterministic**. The diff ends up in `diffs/<project>.diff`. |
| build | `swift build --build-tests` of every variant and config. Build times are recorded for information. Nothing is built while tests are being measured. |
| test | First a **sanity run** of each variant, which must run the **same set of tests**. It also prints the expected duration. Then warm-up rounds (discarded) and R measured rounds. Each round runs every variant once, in a **random order per round** (a randomized block design). |
| report | Statistics → `results.json`. |

Every test run is `swift test --skip-build --no-parallel -c <config>` with `SWIFT_DETERMINISTIC_HASHING=1`, plus
`-Xswiftc -enable-testing` in release (needed for `@testable import`).

### Metrics per test run

- `suite_s` (**primary**): the time the tests themselves take, as XCTest (`Executed … in X (Y) seconds`, the wall
  time Y) and Swift Testing (`Test run … after X seconds`) report it. It excludes SwiftPM's start-up and planning,
  which is the same for both variants but adds noise.
- `xctest_s`, `swift_testing_s`: the two parts of `suite_s`.
- `wall_s`: the whole `swift test` command, as a developer experiences it.
- `cpu_s`: user + system CPU time of the command and all its child processes. A transformation that adds
  concurrency can lower wall time while raising CPU time.
- Per test case: its duration, from XCTest's console output and Swift Testing's xUnit file. Swift Testing's console
  only shows display names, and those aren't unique.

Runs with a failing test, a crash or a timeout (`--timeout`, default 30 min, e.g. a deadlock) are kept and counted
per variant in `failures`/`failed_tests`, but excluded from the timing statistics. Flakiness that the transformation
introduces is a finding too.

### Statistics

Durations are skewed and have outliers, so everything is based on medians and ranks (no normality assumed):

- per variant: n, median, mean, stdev, coefficient of variation (CV), quartiles/IQR, min, max
- **Hodges-Lehmann shift** (median of all pairwise differences transformed − baseline) with its distribution-free
  95% CI, in seconds
- **relative change of the medians** with a 95% **percentile-bootstrap CI** (10,000 resamples, seeded)
- **Mann-Whitney U** two-sided p-value (normal approximation, tie- and continuity-corrected)
- per test case: Hodges-Lehmann shift + CI and Mann-Whitney p, with **Benjamini-Hochberg** correction over all test
  cases (`p_bh`). `significant` means `p_bh < 0.05` and the CI excludes 0.
- warnings: CV > 3% (noisy, add rounds), failed runs, thermal throttling observed before a run

## results.json

```
{ "schema_version": 1,
  "settings":    { rounds, warmup, transform_runs, transform_warmup, configs, seed, cooldown, timeout, aa,
                   variants, bootstrap_iterations, test_env, swift_flags, … },
  "environment": { timestamp, os, hardware (model, cpu, P/E cores, memory), power (source, low power mode,
                   thermal), load_average, swift_version, python_version },
  "tool":        { source, binary, binary_sha256, commit, dirty },
  "projects": [ {
    "name", "source", "commit",
    "transform": { "runs": [ {index, wall_s, user_s, sys_s, …} ], "stats": { wall_s, cpu_s },
                   "deterministic", "diff_sha256", "changed_files", "diff_path", "warmup_runs", "failed_runs" },
    "configs": { "debug" | "release": {
      "build":  { <variant>: {wall_s, user_s, sys_s, exit_code, …} },
      "sanity": { <variant>: {…, passed, failed, skipped} },
      "runs":   [ {round, position, warmup, variant, ok, wall_s, user_s, sys_s, cpu_s, suite_s, xctest_s,
                   swift_testing_s, passed, failed, skipped, load_avg_1m, thermal, tests: {name: s},
                   failed_tests, log} ],
      "stats":  { <metric>: { <variant>: {n, median, mean, stdev, cv, q1, q3, iqr, min, max},
                              "comparison": {hl_shift_s, hl_ci95_s, median_change_pct, ci95_pct,
                                             mann_whitney_u, mann_whitney_p} } },
      "per_test": [ {name, n, median_s, hl_shift_s, hl_ci95_s, median_change_pct, p, p_bh, significant} ],
      "failures": { <variant>: n }, "failed_tests": { <variant>: {name: n} }, "warnings": [ … ] } } } ] }
```

Durations are in seconds. Comparisons are always *second variant relative to the first*: `transformed` vs `baseline`,
or `baseline-aa` vs `baseline` in an A/A run. Full logs of every run are in `logs/`.

## Reducing noise

Already handled by the harness:

- **Pre-built variants**: nothing compiles during measurement. Each variant has its own `.build`.
- **Randomized interleaving**: drift (thermals, background jobs, the time of day) affects both variants alike
  instead of biasing whichever ran later. The order is seeded and saved.
- **Warm-ups**: file system caches, dyld, and the first-run cost of the test bundle are discarded.
- **Serial tests** (`--no-parallel`), **deterministic hashing**, identical pinned dependencies.
- **In-process timings** (`suite_s`) strip SwiftPM's overhead.
- `work.noindex/`: Spotlight doesn't index the builds. `caffeinate` keeps the machine awake.
- Load average and thermal state are recorded before each run, so outliers can be explained afterwards.

Do this yourself before a real run:

1. Reboot, log in, and wait ~5 minutes for post-boot indexing and updates to settle.
2. AC power, Low Power Mode off (`pmset -g`).
3. Quit everything else: browsers, IDEs/Xcode, Docker Desktop, Slack, and iCloud/Dropbox sync. Check Activity Monitor.
4. Pause Time Machine (`sudo tmutil disable`, re-enable afterwards) or exclude this folder.
5. Optionally turn off Wi-Fi/network (the tests only use loopback). Vapor's tests bind **ports 8080 and 8123**, so
   nothing else may listen on them.
6. Run from a plain foreground terminal. No `nice` and no `taskpolicy -b`: macOS moves background-QoS work to the
   efficiency cores, which would distort the timings.
7. Don't use the machine during the run. Run it overnight.
8. Run the **A/A calibration** on the same day and setup.

### A/A calibration

`--aa` compares the baseline with an identical second clone, using exactly the same procedure. Its result should be
"no difference". Its CI width is the **noise floor** of this machine and setup: only claim effects of the
transformation that are clearly larger than that. If an A/A run reports a significant difference, something in the
environment is biased, so fix that first.

### Why not a VM?

A macOS VM (tart/Virtualization.framework) keeps host apps out of the guest, but the host still runs them, shares the
same CPU cores and thermals, and adds hypervisor scheduling jitter. In practice this rarely lowers variance on Apple
Silicon. A Linux container would allow core pinning, but it measures a different Swift runtime and concurrency
executor than the one the transformations target. macOS has no core pinning at all. That leaves bare metal, the
controls above, and the A/A calibration as the strongest setup. If you need a second environment as supporting
evidence, a dedicated Linux machine with `isolcpus`/`taskset` and frequency scaling fixed is the next step up.
