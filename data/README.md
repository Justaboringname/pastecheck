# Reference data · 参考数据

_Last updated: 2026-12-08_

## mac-studio-m5max-2026-12-08

One complete pastecheck run on the author's Mac Studio. Verdict: **均匀 (even)**.

| | |
|---|---|
| Model | Mac Studio (`Mac17,14`), Apple M5 Max |
| CPU | 18 cores: 6 Super + two clusters of 6 M (performance) cores |
| GPU | 32 cores |
| macOS | 27.2.1 (26B131) |
| Fans | held at 2000 rpm by fanctl during the test, automatic before and after |
| Run | 2026-12-08, 14 minutes: three rounds of S6 → S6M → ALL → GPU, 15 s loads, 15 s cool-downs |

Files:

- `frames.csv`: one row per SMC tick (1 Hz): the tick number and times (`idx`, `t`, `t_read`, seconds since the first tick), whether the tick was seen or only predicted (`tick_ok`), the phase, rep and segment, the load switch that ran at this tick and when (`switch`, `switch_ms`); every temperature key (T*) with a plausible reading plus `PSTR` and the two fan speeds (280 keys); for each IOReport energy channel the cumulative energy (`E:<channel>`, J) and the time of that value (`ES:<channel>`, seconds since the first tick, from the hardware stamp); per-core busy fraction (`busy<i>`); perf-state activity and level (`act:` / `lvl:`).
- `meta.json`: options, the CPU map, every load with its start and stop tick (`k0`, `k1`), where the threads landed, and peak temperatures.
- `sensors.json`: every key with its update group (A = die tick, B = half a second later, F = fast, ? = didn't change often enough in the 3-second probe to tell).
- `summary.json`, `report.html`: what `python3 analyze.py data/mac-studio-m5max-2026-12-08` writes (the report is in Chinese).

When another Mac of the same model and GPU core count is tested and its run reaches a verdict, its report lists each group's rise per watt next to this one (numbers only, no verdict: one machine is not a population).

Two edits to the raw files, both in `meta.json`: the home folder in `fan.control` was shortened to `~`, and `chip` and `gpu.cores` were added from `pastecheck --check` on the same Mac (the program records both itself since then). The file was re-saved as JSON in the process; no other value changed. `summary.json` and `report.html` are outputs of `analyze.py`, regenerated with the current version.

本目录是作者那台 Mac Studio(M5 Max,32 核 GPU)2026-12-08 的一次完整测试,结论「均匀」。同型号、同 GPU 核数的机器跑完、得出结论以后,报告会把每组的每瓦温升和这台并排列出来(只列数字,不下结论)。`meta.json` 里改过两处:`fan.control` 的用户目录换成了 `~`;补上了 `chip` 和 `gpu.cores`(用同一台机器的 `pastecheck --check` 读出,程序现在会自己记录),文件因此重新存过,其他值没变。`frames.csv`、`sensors.json` 是原始数据;`summary.json`、`report.html` 是 `analyze.py` 用当前版本重新生成的。
