<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
  <img src="assets/hero-light.svg" width="100%" alt="pastecheck, an Apple Silicon paste test. Is the thermal paste on your M5 Max even? It heats the chip part by part and compares the parts that should match. Schematic drawing of the M5 Max package: the GPU die next to the CPU die, whose three CPU clusters sit in a row, Super, M0, M1, in the order inferred from heat.">
</picture>

<br>

[![License: MIT](https://img.shields.io/badge/license-MIT-788c5d?style=flat-square)](LICENSE)
![Swift · C · Python](https://img.shields.io/badge/code-Swift%20%C2%B7%20C%20%C2%B7%20Python-788c5d?style=flat-square)
![Tested on M5 Max, macOS 27](https://img.shields.io/badge/tested%20on-M5%20Max%20%C2%B7%20macOS%2027-788c5d?style=flat-square)
![Apple Silicon paste test](https://img.shields.io/badge/Apple%20Silicon-paste%20test-d97757?style=flat-square)

**English** · [简体中文](README.zh.md)

</div>

_Last updated: 2026-12-08_

**pastecheck** checks whether the thermal paste on an Apple M5 Max (or M5 Pro) is spread evenly, without opening the Mac. It loads the chip in four patterns — the Super cluster alone, the Super cluster plus one M cluster, all CPU cores, the GPU — and records every on-die temperature probe at the SMC's once-a-second update. From how much each probe cools in the first seconds after a load stops, it works out the probe's temperature rise per watt, then compares the places that should match: the two identical M clusters, the GPU's partitions, and the same probe position across the Super cores. The verdict is one of three: even, suspicious, or inconclusive, in a single self-contained HTML report that follows the system's light or dark mode.

The program's messages and its HTML report are in Chinese; the [glossary](#glossary) maps the words you'll see. Numbers and file names are not translated.

## Result on the reference Mac

This repository includes one complete run on a Mac Studio M5 Max (`Mac17,14`, 32-core GPU, macOS 27.2.1): 14 minutes, 12 loads, verdict **均匀 (even)**. Raw data and the report are in [`data/mac-studio-m5max-2026-12-08`](data/mac-studio-m5max-2026-12-08).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/checks-dark.svg">
  <img src="assets/checks-light.svg" width="100%" alt="Size of each of the reference run's five differences against its limit. M1 vs M0: 10% (limit 15%). GPU partitions A and B: 0% (limit 15%). GPU partitions C and D: 3% (limit 15%). Pair C·D vs pair A·B: 19% (limit 30%). Super cores, same probe position, largest deviation: 22% (limit 25%). All five are inside their limits.">
</picture>

| Comparison | Result | Limit |
|---|---|---|
| M1 vs M0 (the two identical M clusters) | +10% (±2%); all-core loads only: +10% (±1%) | ±15%, both estimates |
| GPU partitions A·B (the pair the CPU loads heat more) | B vs A: +0% (±4%) | ±15% |
| GPU partitions C·D (the pair the CPU loads heat less) | D vs C: −3% (±0.5%), probe by probe | ±15% |
| GPU pair C·D vs pair A·B | +19% (±1%) | ±30% |
| Super cores, same probe position | largest deviation +22% | +25% |

± is one standard error from a leave-one-rep-out jackknife; a difference counts only if it also exceeds 3 standard errors. Rep-to-rep noise was 2.6%. In 4 of the 12 cool-downs a background task briefly used a core; the affected probe readings (1.2%) were dropped one by one.

## Where the clusters sit, from heat alone

When one block of the chip runs hot, its neighbours warm too, and the nearer they are, the more. The table is the fast part of that warming, per watt (trimmed means over each group's probes, °C/W):

| Probes ↓ · heat source → | Super | M0 | M1 |
|---|---|---|---|
| Super cores (18 probes) | **1.05** | 0.18 | 0.05 |
| M0 cluster (19) | 0.08 | **1.12** | 0.19 |
| M1 cluster (19) | 0.02 | 0.21 | **1.23** |

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/layout-dark.svg">
  <img src="assets/layout-light.svg" width="100%" alt="Schematic of the layout inferred from heat (a mirror image fits equally). The three CPU clusters sit in a row: Super, M0, M1. Per watt, Super warms M0 by 0.08 and M0 warms Super by 0.18 °C; M0 warms M1 by 0.21 and M1 warms M0 by 0.19; Super and M1 barely warm each other (0.02 and 0.05). Super cores 1 and 5 face M0. The probes Tp1* sit on the Super/M0 boundary and Ts0K on the M0/M1 boundary. The GPU die is along one long side of the row; its distance is not measurable. M1 runs 10% warmer per watt than M0, more on its side away from M0.">
</picture>

Both directions say the same thing: the Super cluster heats M0 but hardly M1, and M0 and M1 heat each other, so the three clusters lie in a row, **Super – M0 – M1**, with M0 in the middle. Heat can't tell left from right, so the mirror image fits as well. More the data supports:

- Super cores 1 and 5 (in sensor-key order) are the ones M0 heats most (0.25–0.37 °C/W, against 0.12–0.20 for the other four), so they border M0.
- The five Super cluster probes `Tp1*` are heated about as much by M0 as by the Super cluster (0.19–0.30 and 0.18–0.30 °C/W), so they sit on the Super/M0 boundary. `Ts0K` is heated almost equally by M0 and M1 (0.56 and 0.53): it sits on the M0/M1 boundary. `Ts0G` and `Ts0C` are next to the Super cluster, `Ts00` and `Ts04` next to M1.
- M1 is laid out as a mirror image of M0: probes with the same key index face each other (r = 0.77 between how much M1 heats each M0 probe and how much M0 heats the matching M1 probe).
- GPU load warms M0 and M1 alike (0.025 and 0.024 °C per watt of GPU power), and in both clusters the same probe positions warm most (r = 0.50). With the clusters mirrored, that puts the GPU die along one long side of the row, not past its end. The Super cluster's coupling to the GPU can't be read cleanly: the GPU phase also raises the Super cluster's power channel by about 2 W that isn't core load.
- M1, at the end of the row, has the highest rise per watt, 10% above M0. Every one of its 19 probes runs warmer than its M0 counterpart, more so on the side away from M0: +6% (median) on the half of its probes that face M0, +15% on the other half. That fits M1 being the end cluster, with less silicon beside it to spread heat into, but a local difference in paste or heatsink contact on that side would look the same; runs from other M5 Max owners would tell the two apart. (The Super cluster at the other end isn't comparable: its 30 W are spread over a bigger block.)
- The GPU partitions can only be placed coarsely. During CPU-only loads the GPU is powered down, and each partition reports one shared value: for A and B that value equals the sensors `Ts0a` and `Ts0U` to within 1/64 °C, so the CPU coupling of a partition only places that one sensor. Partition B's (`Ts0U`) warms with all three CPU clusters, A's (`Ts0a`) with M0 and M1, C's mostly with M0, D's mostly with M1.

**Compared with the die photo.** [Counterpoint's teardown note](https://counterpointresearch.com/cn/insights/apple-m5-pro-chip-teardown-analysis) shows a free, annotated photo of this CPU die; the same die is used in M5 Pro and M5 Max (Counterpoint; [TechInsights](https://techinsights.com/blog/what-die-level-analysis-reveals-about-apples-m5-pro-gpu-design)). It puts the six Super cores at one end, in a row of four and a row of two, then a cluster of six P cores, then a second one at the far end, each in two rows of three, with the link to the GPU die ("Fusion Architecture") along one long edge. The heat data matches it on four counts, all four predicted by a separate analysis that never saw a photo:

1. the order Super – M0 – M1. macOS's M0 is the middle cluster (Counterpoint's CPU1–6 P cores) and M1 the one at the far end (CPU7–12);
2. the GPU die along a long side of the row, not past its end;
3. two of the six Super cores warm with M0 far more than the other four: in the photo, M0 sits right beside one end of the row of four Super cores;
4. inside each M cluster, a half of the probes that GPU load warms more, as there would be with one row of three cores along the link edge.

The photo also fits the spread among the Super cores (largest deviation +22%): in the row of four, the inner cores have hot neighbours on both sides, the end core next to M0 has an idle cluster beside it, and the row of two sits apart. Which sensor triplet belongs to which core in the photo isn't known, so this is a fit, not a proof. The photo isn't reproduced here; it belongs to its owner.

## Usage

```bash
make
./build/pastecheck --check
./build/pastecheck
```

pastecheck itself needs no `sudo`, but a root `powermetrics` has to be running while it measures (see [Requirements](#requirements)); `--check` tells you. `--check` takes about 5 seconds and loads nothing: it reports whether this Mac can run the test (CPU layout, sensors, energy counters, fan control, numpy) and writes the sensor and power-channel lists to `runs/<time>-check/`. The full test runs three rounds of S6 → S6M → ALL → GPU, with 15 s loads and 15 s cool-downs, about 14 minutes, and opens the report in Safari.

| Option | Meaning |
|---|---|
| `--reps N` | rounds (3) |
| `--load S`, `--cool S`, `--base S` | seconds of load, cool-down and baseline (15, 15, 6); a cool-down under 12 s makes the verdict inconclusive |
| `--settle-max S` | longest wait for temperatures to settle between phases (45) |
| `--fan RPM\|auto\|keep` | fan speed during the test, through fanctl (2000, allowed 1000–6000; restored afterwards) |
| `--phases S6,S6M,ALL,GPU` | which phases; `Mbg` (one M cluster at background priority) also exists |
| `--smoke` | 1 round of 6 s segments, about 2–3 minutes, only to see that everything runs |
| `--out DIR`, `--no-analyze`, `--no-open` | output folder; skip the report; don't open Safari |

Phases: **S6** runs as many threads as there are Super cores, and the scheduler puts them on the Super cluster. **S6M** adds one M cluster's worth of threads; they land on one M cluster, and which one can differ between reps, so over three reps each M cluster usually gets loaded on its own. **ALL** loads every core. **GPU** runs a Metal FMA kernel on all GPU cores.

A report for existing data: `python3 analyze.py data/mac-studio-m5max-2026-12-08` (or any `runs/<time>`). `make test` checks the analysis against a synthetic run with known answers, without touching hardware.

## Requirements

- **Apple M5 Max or M5 Pro**: one Super cluster and two identical M clusters. Tested only on the Mac Studio above. M5 Pro uses the same CPU die ([Counterpoint](https://counterpointresearch.com/cn/insights/apple-m5-pro-chip-teardown-analysis)) and should work, but is untested; if its GPU doesn't split into four partitions, the GPU checks are skipped and the verdict rests on the CPU checks. Chips with a different CPU layout are refused, because the comparisons need that layout and their sensors and power channels differ; `--check` still writes their lists, and an issue with `check.json` and `sensors.json` attached helps add support.
- **Xcode Command Line Tools** (`xcode-select --install`) for clang and swiftc.
- **python3 with numpy** for the report.
- **A root `powermetrics` while the test runs.** On the test Mac the IOReport CPU energy counters that pastecheck reads only advance while one samples CPU power; `--check` tells you. Keep this running in a second terminal:

  ```bash
  sudo powermetrics --samplers cpu_power -i 1000 -o /dev/null
  ```

  [fanctl](https://github.com/Justaboringname/fanctl)'s daemon runs the same command.
- **Optional: fanctl**, to hold the fans at 2000 rpm during the test so every phase gets the same cooling. Without it the fans stay automatic and the test still runs.
- **An idle Mac.** Other heavy work makes the reps disagree, and the verdict becomes inconclusive.

## Safety

- Any CPU-core or GPU probe above 98 °C, or a firmware hotspot estimate (`TVD*`) above 97 °C, stops all load from the sampler thread in the same second, and the test ends.
- The fans go back to their previous setting on normal exit, Ctrl-C, SIGTERM/SIGHUP/SIGQUIT and the over-temperature stop; each path was tried on the reference Mac. After `kill -9`, a crash, a hang or a reboot there's no chance to restore them and fanctl keeps the pinned speed: run `fanctl auto`. Its own 100 °C protection stays active.
- The test won't start, or stops, while one of a few game processes runs (League of Legends, MoSim; the list is in `pc_games_running` in `src/pc.c`).
- Sampling is all in-process (SMC, IOReport, `host_processor_info`); no other program is started during the test.
- To try the over-temperature path: `PASTECHECK_DIE_LIMIT=50 ./build/pastecheck --phases S6 --reps 1` stops within a second or two of the first load starting (after the usual fan and settling wait).

## How it works

1. **Lock onto the SMC tick.** On-die temperatures update together once a second, in steps of 1/64 °C. The sampler thread finds that tick and switches loads on and off at it (0–1 ms after the tick on the reference Mac). Every switch is written to `frames.csv`.
2. **Fast drop.** The readings follow a power step like a first-order lag of about 1.3 s; at 1 Hz there's no telling whether that is physics or firmware smoothing. The temperature at the moment a load stops, minus a line fitted to cooling seconds 7–15 and extrapolated back to that moment, is the drop across die → lid → paste → heatsink. The heatsink's slow cooling and leftovers from the previous load are subtracted. Each probe gets its own robust fit (repeated median, high outliers dropped), so a background task that briefly wakes a core costs only that probe that one event.
3. **Rise per watt.** For each probe, the fast drops of all loads are regressed on the power change of each block — Super, M0, M1, GPU — taken from the IOReport energy counters. That gives °C/W per block. Errors are leave-one-rep-out jackknife estimates.
4. **Compare what should match.** M0 against M1 two ways — a regression over all loads, and the all-core loads alone, where both clusters run at once at equal power — flagged only if both exceed the limit in the same direction. The GPU partitions are paired by how much the CPU loads heat them; within a pair they're compared probe by probe when their probes line up in key order, otherwise by trimmed means, and the pairs are compared with each other. Super cores are compared position by position. The limits were fixed after the smoke runs and before the full test; every change since, with its reason, is listed at the top of `analyze.py`.

## Limits

- **Only local unevenness.** It finds a patch with too little paste, an air pocket, or one side much thinner. A layer that's uniformly too thick, too thin or dried out looks the same everywhere. For that, compare with your own earlier runs (the report does it automatically) or, on the same model, with the reference Mac here (listed side by side, without a verdict: one machine is not a population).
- **The lid evens things out.** The M5 Max package in the Mac Studio has its dies under one metal lid ([ChargerLAB teardown](https://www.chargerlab.com/teardown-of-the-apple-mac-studio-m5-max-a3545/)). The paste you can reach is between the lid and the heatsink, and the lid spreads heat sideways, so only clear defects show on the die probes.
- **The margins aren't symmetric.** On the reference Mac the comparisons already sit away from zero, most likely because of layout: M1 vs M0 at +10% (limit 15%), GPU pair C·D vs A·B at +19% (limit 30%), and Super core 2's first probe at +22% (limit 25%, with a standard error of only 0.5%). So a defect covering the side that already runs warmer trips a limit sooner — about 5% more on all of M1, or about 9% more on both C and D — than one on the other side, which needs about 30% on M0 or about 70% on A and B. The within-pair GPU checks are balanced (0% and 3%); in the Super check, core 2's first probe needs only about 2% more, the whole coolest core about 40%. Comparing with other Macs of the same model, rather than with zero, would be fairer once there is more than one.
- **One machine set the limits.** They're judgment calls checked against the reference Mac and a synthetic test, not a manufacturer spec.
- **A suspicious result can come from layout.** A block near an edge runs warmer per watt, and one Mac can't separate that from the paste.
- **1 Hz.** Nothing faster than a second is visible. The extrapolation assumes the fast part has decayed by second 7; with the measured cooling time constants (Super 1.24 s, M 1.35 s, GPU 1.57 s) the rise per watt comes out about 0.4%, 0.7% and 1.6% low. Comparisons within one probe type are barely affected (under 1 percentage point; the GPU partitions' time constants differ a little).

## Sensor facts (Mac17,14, macOS 27.2.1)

| Key | What it is |
|---|---|
| `Tp00`…`Tp0y` (18) | 6 Super cores × 3 probes, three consecutive keys per core; the third is the hottest |
| `Tp1E/1I/1Q/1U/1g` | Super cluster-level probes, on the Super/M0 boundary (from their heating) |
| `Tm00`…`Tm1I` (19) | M0 cluster; `Tm1M`…`Tm2n` (19) is M1. Their probes correspond in key order (r = 0.91 in the reference run) |
| `Tm0y`, `Tm2T` | exact copies of `Tp0a` |
| `Tg*` (84) | GPU; while the GPU is powered down they report 4 values, one per partition (20/24/20/20 probes); partition A's value then equals `Ts0a` and B's equals `Ts0U`, to within 1/64 °C |
| `TVD*` | firmware hotspot estimates, each about 8–11 °C above the hottest probe of its group (`TVDC` = `TVDP`: Super; `TVDM`: M clusters; `TVDG`: GPU; `TVDA`: `Ts*`). `TVD0` is the largest of them, and `TCMb` is `TVD0` one tick late |
| `Ts0d`, `Ts0g` | copies of GPU probes |

- The die keys (`Tp/Tm/Tg/Ts/TVD`, and `TH*`, which don't respond to load) update at the same instant; `PSTR`, the PMIC keys (`TPD*/TRD*/TUD*`) and `Tf*` half a second later; fans about 4 times a second.
- Thread placement: 6 threads (not background priority) → Super cluster only; 12 → Super plus one M cluster, not always the same one; 18 → every core; background priority → one M cluster at a low clock (about 1.6 W). A single thread hops among the 6 Super cores.
- With the first version's 6 user-interactive burner threads on the Super cluster, a default-priority main thread was starved for 0.1–0.35 s. That's why loads are switched from the high-priority sampler thread (the burners now run one priority class lower).

## Glossary

| In the program and report | Meaning |
|---|---|
| 均匀 / 可疑 / 无法判断 | even / suspicious / inconclusive |
| 每瓦温升 | temperature rise per watt (°C/W) |
| 快速降温 | fast drop (see How it works) |
| 簇、核、探头、分区 | cluster, core, probe, partition |
| 阶段、轮、加载、冷却、基线 | phase, rep, load, cool-down, baseline |
| 节拍 | SMC update tick |
| 阈值、通过、超出 | limit, passed, exceeded |
| 轮间波动 | rep-to-rep noise |

`summary.json` keeps the Chinese check names; `groups` holds the median rise per watt of the Super, M0, M1 and GPU probes.

## License

MIT, see [LICENSE](LICENSE).
