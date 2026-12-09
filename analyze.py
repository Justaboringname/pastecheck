#!/usr/bin/env python3
"""pastecheck 分析:读一次运行的 frames.csv / meta.json / sensors.json,
算出每个片上温度探头的「每瓦温升」,检查本该一致的探头是否一致,输出:
  report.html   自包含报告(深浅色自动)
  summary.json  关键数值,留作以后(比如重新涂硅脂后)对比的基线

  python3 analyze.py runs/<目录> [--no-open]

方法(细节见 README):
- SMC 温度每秒刷新一次,读数对负载阶跃呈约 1.3 s 的一阶响应(在 1 Hz 下分不出是物理还是固件平滑)。
- 每次加载在刷新节拍上停下;「快速降温」= 停负载那一刻的温度 − 冷却后段(第 7 秒起)拟合直线外推回
  停负载时刻的值,散热器整体的慢变化和上一轮的残留漂移被扣掉。这段温差落在芯片到散热器的路径上,
  硅脂就在这条路径里。
- 各次加载的功耗组合不同(Super / Super+一个 M 簇 / 全部 CPU / GPU),对每个探头做线性回归
  drop = Σ R_b·ΔP_b,解出它对 Super、M0、M1、GPU 各自功耗的 °C/W。
- 判定只比较「本该一致」的地方:两个镜像的 M 簇、GPU 的 4 个分区、6 个 Super 核的同位置探头。
"""
import csv
import html
import io
import json
import math
import os
import subprocess
import sys

try:
    import numpy as np
except ImportError:
    sys.stderr.write("analyze.py 需要 numpy,这个 python3 没装:%s\n" % sys.executable)
    sys.exit(3)

# ---------------------------------------------------------------- 事先定好的判定规则(看数据之前写死)
DROP_S = 6          # 停负载后看几秒的降温
SUPER_HI = 0.25     # Super 探头比 6 个核同位置探头的中位数高出 25% 以上……
M_ASYM = 0.15       # 两个 M 簇的每瓦温升中位数相差 15% 以上……
GPU_LR = 0.15       # GPU 同一对的两个分区(被 CPU 负载加热得一样多的两个)相差 15% 以上……
GPU_NF = 0.30       # GPU 的两对分区之间相差 30% 以上……
K_SIGMA = 3.0       # ……并且超过 3 倍的轮间波动(标准误),才算异常
NOISE_MAX = 0.08    # 轮间相对波动中位数超过 8% → 数据太吵,无法判断
# 这些规则在冒烟测试(每次加载 6 秒、各 1 轮)之后改过,都在跑完整测试之前定下、没看过完整测试的数据:
# 1. GPU:84 个探头在 GPU 断电时按分区共用读数(4 组),同一分区内的探头每瓦温升本来就差 2 倍
#    (屏蔽核、缓存区域),「单个探头对全体中位数 +20%」不成立,改为分区之间比较。
# 2. M0/M1:冒烟里回归估计会偏向「只在全核负载里被测到」的那个簇(两次冒烟 +4% 与 +16%),于是加了
#    「只看全核负载」的对称估计,两种都超阈值、方向一致才算异常(旧的单一规则下,第二次冒烟的 +16%
#    会被判异常)。探头按键名一一对应时,用逐对比值的中位数,不用中位数之比。
# 3. 降温量从「停后 6 秒的降温」改为上面的外推法;冷却不足 12 秒时退回「6 秒降温 − 基线漂移」。
# 看过第一次完整测试(runs/20261208-175036)的数据之后,又改了四处数据处理(判定阈值没动;改之前那次的
# 结论也是「均匀」,五项比较都通过):
# 4. 开测时一个 GPU 分区 3 秒没变,20 个探头被标成「节拍未知」,其中 13 个被漏掉 → 片上各族一律纳入。
# 5. 冷却期间有后台程序短暂占用 Super 核,把个别探头又加热 1–4 °C → 每个探头单独做抗干扰的直线拟合
#    (重复中位数 + 剔除偏高的点),残差仍大于 0.35 °C 的只扔这个探头这一次;功耗基线改用中位数。
# 6. 误差改用「留一轮」折刀估计:逐轮单独拟合时,一轮里只要缺一次就整轮作废。
# 7. 独立重算(只看原始数据)发现 GPU 分区的中位数在双峰分布上不稳定(C·D 两个分区被算成差 8%,均值只差 1%),
#    改成:探头一一对应的分区逐个探头对比,否则比 20% 截尾均值。

BLOCKS = ["S", "M0", "M1", "G"]
BLOCK_NAME = {"S": "Super 簇", "M0": "M0 簇", "M1": "M1 簇", "G": "GPU"}
GROUP_NAME = {"super": "Super 核探头 Tp0*", "m0": "M0 簇探头", "m1": "M1 簇探头", "gpu": "GPU 探头 Tg*"}


# ---------------------------------------------------------------- 读数据

def load_run(d):
    meta = json.load(open(os.path.join(d, "meta.json")))
    sensors = json.load(open(os.path.join(d, "sensors.json")))
    with open(os.path.join(d, "frames.csv"), "rb") as f:
        text = f.read().replace(b"\x00", b"").decode("utf-8", "replace")
    if text and not text.endswith("\n"):
        text = text[:text.rfind("\n") + 1]  # a torn last line (crash, panic, forced reboot)
    rd = csv.reader(io.StringIO(text))
    header = next(rd)
    strcols = {i for i, h in enumerate(header) if h in ("phase", "seg", "switch", "switch_ms")}

    def whole(r):
        if len(r) != len(header):
            return False
        try:
            for i, v in enumerate(r):
                if i not in strcols:
                    float(v)
            return True
        except ValueError:
            return False
    rows = [r for r in rd if whole(r)]
    if len(rows) < 10:
        raise SystemExit("frames.csv 里只有 %d 行,数据太少,没法分析" % len(rows))
    col = {h: i for i, h in enumerate(header)}
    idx = np.array([int(r[col["idx"]]) for r in rows])
    t = np.array([float(r[col["t"]]) for r in rows])
    seg = [r[col["seg"]] for r in rows]

    def num(name):
        return np.array([float(r[col[name]]) for r in rows])

    # Tick-A keys, plus keys that simply did not change during the 3 s classification window ('?'):
    # all '?' keys of the on-die families (a power-gated GPU partition can sit on one value for seconds:
    # all 20 probes of one partition were '?' in the 2026-12-08 run), and other '?' keys whose
    # 3-character family has tick-A members (that keeps tick-B families such as TPD*/TRD* out).
    fam_a = {s["key"][:3] for s in sensors if s["group"] == "A"}
    keys = [s["key"] for s in sensors if s["key"] in col and
            (s["group"] == "A" or (s["group"] == "?" and (s["key"][:2] in ("Tp", "Tm", "Tg", "Ts") or s["key"][:3] in fam_a)))]
    T = np.column_stack([num(k) for k in keys])
    energy = {h[2:]: (num(h), num("ES:" + h[2:])) for h in header if h.startswith("E:")}
    lvl = {h[4:]: num(h) for h in header if h.startswith("lvl:")}
    fans = [num(k) for k in ("F0Ac", "F1Ac") if k in col]
    pos = {int(k): i for i, k in enumerate(idx)}
    # Switch records (pastecheck v2): which frame's tick an armed load switch ran at, and when.
    sw = None
    if "switch" in col:
        sw = [dict(idx=int(r[col["idx"]]), phase=r[col["phase"]], rep=int(r[col["rep"]]), what=r[col["switch"]],
                   ms=float(r[col["switch_ms"]]) if r[col["switch_ms"]] else float("nan"), tick_ok=r[col["tick_ok"]] == "1")
              for r in rows]
    return dict(meta=meta, keys=keys, T=T, t=t, seg=seg, energy=energy, lvl=lvl, fans=fans, pos=pos, sw=sw)


def run_events(R):
    """Loads as (phase, rep, k0, k1). From the CSV's switch records when present (they say at which tick
    each switch really ran), checked against meta.json; otherwise from meta.json."""
    meta_events = R["meta"].get("events", [])
    if not R["sw"]:
        return list(meta_events)
    out, start = [], None
    for f in R["sw"]:
        if f["what"] == "load":
            start = f
        elif f["what"] == "cool" and start is not None:
            # meta.json entry for the same load: same phase and rep, and the same start/stop ticks.
            m = next((e for e in meta_events if e["phase"] == start["phase"] and e["rep"] == start["rep"]
                      and e.get("k0") == start["idx"] and e.get("k1") == f["idx"]), None)
            out.append(dict(phase=start["phase"], rep=start["rep"], k0=start["idx"], k1=f["idx"],
                            placement_ok=m.get("placement_ok", True) if m else True, in_meta=m is not None,
                            switch_ms=(start["ms"], f["ms"])))
            start = None
    return out


def priority(k):
    for i, p in enumerate(("Tp0", "Tp1", "Tm", "Tg", "Ts")):
        if k.startswith(p):
            return i
    return 9


def find_aliases(keys, T, gpu_rows):
    """Keys whose series equals another key's (e.g. Tm0y / Tm2T copy Tp0a). GPU probes share one value
    per partition whenever the GPU is power-gated, so pairs involving a Tg key are only compared on
    frames where the GPU was running; without such frames no Tg key is treated as a copy."""
    alias = {}
    order = sorted(range(len(keys)), key=lambda i: (priority(keys[i]), i))
    kept = []
    rows = np.array(sorted(gpu_rows), dtype=int)

    def same(i, j):
        if keys[i].startswith("Tg") or keys[j].startswith("Tg"):
            if len(rows) < 5:
                return False
            return np.nanmax(np.abs(T[rows, i] - T[rows, j])) < 1e-6
        return np.nanmax(np.abs(T[:, i] - T[:, j])) < 1e-6
    for i in order:
        dup = next((j for j in kept if same(i, j)), None)
        if dup is None:
            kept.append(i)
        else:
            alias[keys[i]] = keys[dup]
    return alias


# ---------------------------------------------------------------- 每次加载的功耗和降温

def window_power(R, name, a, b):
    """Average W of energy channel `name` between frames a and b (cumulative J, hardware stamps)."""
    if name not in R["energy"] or a not in R["pos"] or b not in R["pos"]:
        return float("nan")
    J, S = R["energy"][name]
    ia, ib = R["pos"][a], R["pos"][b]
    dt = S[ib] - S[ia]
    return (J[ib] - J[ia]) / dt if dt > 0.3 else float("nan")


def block_power(R, a, b):
    g = window_power(R, "GPU Energy", a, b)
    afr = window_power(R, "AFR0", a, b)
    return {"S": window_power(R, "PCPU", a, b), "M0": window_power(R, "MCPU0", a, b),
            "M1": window_power(R, "MCPU1", a, b), "G": g + (afr if math.isfinite(afr) else 0)}


def loaded_blocks(dp):
    """Blocks whose power rose by more than 2 W and 15 % of the largest rise (GPU loads add ~2.3 W to the
    Super channel, mostly its shared logic rather than the cores; that is not a Super load)."""
    fin = [dp[b] for b in BLOCKS if math.isfinite(dp[b])]
    mx = max(fin) if fin else 0
    return [b for b in BLOCKS if math.isfinite(dp[b]) and dp[b] > max(2.0, 0.15 * mx)]


KNOWN = {"Super", "Super+M0", "Super+M1", "全部 CPU", "GPU", "M0(低频)", "M1(低频)"}
LEVEL_BLOCK = lambda name: "S" if name.startswith("PCPU") else "M0" if name.startswith("MCPU0") else \
    "M1" if name.startswith("MCPU1") else "G" if name.startswith("GPU") else None


def event_label(dp):
    on = loaded_blocks(dp)
    if on == ["G"]:
        return "GPU"
    if set(on) == {"S", "M0", "M1"}:
        return "全部 CPU"
    if on == ["S"]:
        return "Super"
    if set(on) == {"S", "M0"}:
        return "Super+M0"
    if set(on) == {"S", "M1"}:
        return "Super+M1"
    if not on:
        lo = [b for b in ("M0", "M1") if dp[b] > 0.5]
        return (lo[0] + "(低频)") if lo else "空载"
    return "+".join(BLOCK_NAME[b] for b in on)


BURST_W = {"S": 1.5, "M0": 1.5, "M1": 1.5, "G": 3.0}  # power above the idle level that counts as background work


def frame_powers(R):
    """Per-frame power of each block from the cumulative energy counters. The CPU counters arrive in
    ~1.07 s batches with their own stamps; a frame whose stamp did not move repeats the last value."""
    if "fp" in R:
        return R["fp"]
    out = {}
    for b, names in (("S", ["PCPU"]), ("M0", ["MCPU0"]), ("M1", ["MCPU1"]), ("G", ["GPU Energy", "AFR0"])):
        tot = None
        for name in names:
            if name not in R["energy"]:
                continue
            J, S = R["energy"][name]
            P = np.full(len(J), np.nan)
            last = 0
            for i in range(1, len(J)):
                if np.isfinite(S[i]) and np.isfinite(S[last]) and S[i] - S[last] > 0.3:
                    P[i] = (J[i] - J[last]) / (S[i] - S[last])
                    last = i
                else:
                    P[i] = P[i - 1]
            tot = P if tot is None else tot + np.nan_to_num(P)
        out[b] = tot if tot is not None else np.full(len(R["t"]), np.nan)
    R["fp"] = out
    return out


TAIL_RMS_MAX = 0.35   # °C. Clean tails scatter ~0.05 (M, GPU) to ~0.25 (Super cores, woken by the OS now
                      # and then); a background burst left 1–4 °C in the 2026-12-08 run.


def robust_line(x, y):
    """Line through the cooling tail that ignores upward bumps (background work only ever adds heat).
    Siegel's repeated-median line first (robust to up to half the points being off), then points more
    than 3 robust sigma ABOVE it are dropped and the rest refitted by least squares. Returns intercept,
    slope, rms of the kept points, and how many were kept."""
    ok = np.isfinite(y)
    x, y = x[ok], y[ok]
    n = len(y)
    if n < 5:
        return float("nan"), float("nan"), float("nan"), n
    dx = x[None, :] - x[:, None]
    dy = y[None, :] - y[:, None]
    with np.errstate(divide="ignore", invalid="ignore"):
        sl = np.where(dx != 0, dy / dx, np.nan)
    slope = float(np.median(np.nanmedian(sl, axis=1)))
    icpt = float(np.median(y - slope * x))
    res = y - (icpt + slope * x)
    sig = max(0.03, 1.4826 * float(np.median(np.abs(res - np.median(res)))))
    keep = res < 3 * sig
    if keep.sum() < 5:
        return float("nan"), float("nan"), float("nan"), int(keep.sum())
    A = np.column_stack([np.ones(keep.sum()), x[keep]])
    coef, *_ = np.linalg.lstsq(A, y[keep], rcond=None)
    rms = float(np.sqrt(np.mean((y[keep] - A @ coef) ** 2)))
    return float(coef[0]), float(coef[1]), rms, int(keep.sum())


def fast_drop(R, k0, k1, cool):
    """Fast part of the temperature drop after the stop at tick k1, per key (NaN where unusable).

    The readings fall with a ~1.3 s time constant onto a slow background (heatsink cooling, plus any
    drift left over from the previous load). With >= 12 s of cooling recorded, a line through seconds
    7..cool (fast part gone, < 1 %) extrapolated back to k1 is that background, and the drop is T(k1)
    minus it. Each key gets its own robust line, so a background process that briefly heats one Super
    core only costs that core's probes this one event. With shorter cooling (smoke runs) the drop over
    DROP_S seconds is corrected with the slope measured over the 5 s before the load instead."""
    T, pos = R["T"], R["pos"]
    if cool >= 12:
        tail = [k for k in range(k1 + 7, k1 + cool + 1) if k in pos]
        x = np.array([k - k1 for k in tail], dtype=float)
        Y = T[[pos[k] for k in tail]]
        out = np.full(T.shape[1], np.nan)
        for j in range(T.shape[1]):
            b, slope, rms, n = robust_line(x, Y[:, j])
            if math.isfinite(b) and rms <= TAIL_RMS_MAX and abs(slope) < 0.4:
                out[j] = T[pos[k1], j] - b
        return out
    pre = [k for k in range(k0 - 5, k0 + 1) if k in pos]
    x = np.array([k - k0 for k in pre], dtype=float)
    A = np.column_stack([np.ones_like(x), x])
    coef, *_ = np.linalg.lstsq(A, T[[pos[k] for k in pre]], rcond=None)
    return T[pos[k1]] - T[pos[k1 + DROP_S]] + coef[1] * DROP_S


CURRENT_PHASES = {"S6", "S6M", "ALL", "GPU", "Mbg"}  # whose placement expectations match this analysis


def analyse_events(R):
    ev_out = []
    load = R["meta"]["options"]["load"]
    R["skipped"] = 0
    for ev in run_events(R):
        k0, k1 = ev["k0"], ev["k1"]
        cool_o = R["meta"]["options"]["cool"]
        need = [k0 - 5, k0 - 1, k0 + 2, k1 - 1, k1, k1 + DROP_S] + ([k1 + cool_o] if cool_o >= 12 else [])
        if any(k not in R["pos"] for k in need) or k1 - k0 < 5:
            R["skipped"] += 1  # e.g. the run was stopped during this load or its cooling
            continue
        cool = R["meta"]["options"]["cool"]
        fp = frame_powers(R)
        pos = R["pos"]
        load_f = [pos[k] for k in range(k0 + 2, k1) if k in pos]
        idle_k = [k for k in list(range(k0 - 5, k0)) + list(range(k1 + 3, k1 + cool + 1)) if k in pos]
        # Medians, so a background burst in the window does not shift the levels.
        p_idle = {b: float(np.nanmedian(fp[b][[pos[k] for k in idle_k]])) for b in BLOCKS}
        dp = {b: float(np.nanmedian(fp[b][load_f])) - p_idle[b] for b in BLOCKS}
        # Background bursts (other processes): counted for the report; the per-key robust tail fit in
        # fast_drop() is what keeps them out of the numbers.
        bursts = sorted({k - k1 for k in range(k1 + 3, k1 + cool + 1) if k in pos and any(
            math.isfinite(fp[b][pos[k]]) and fp[b][pos[k]] > p_idle[b] + BURST_W[b] for b in BLOCKS)})
        T = R["T"]
        base = T[[pos[k] for k in (k0 - 2, k0 - 1, k0)]].mean(0)
        drop = fast_drop(R, k0, k1, cool)
        # A burst in the last seconds of the load lifts T(k1) on top of the load itself: compare each
        # block with its own level during the load (the steady ~2.3 W the GPU phase adds to the Super channel is fine;
        # per-core counters show only ~0.5 W of it on the cores themselves).
        load_med = {b: float(np.nanmedian(fp[b][load_f])) for b in BLOCKS}
        end_burst = [b for b in BLOCKS if any(
            k in pos and math.isfinite(fp[b][pos[k]]) and fp[b][pos[k]] > load_med[b] + BURST_W[b] for k in range(k1 - 3, k1))]
        # Throttling / instability checks.
        mid = (k0 + 2 + k1 - 1) // 2
        p_a, p_b = block_power(R, k0 + 2, mid), block_power(R, mid, k1 - 1)
        on = loaded_blocks(dp)
        # Only the blocks this load drives: stray background work elsewhere is already a regressor.
        unstable = [b for b in on if abs(p_b[b] - p_a[b]) > 0.08 * p_a[b]]
        label = event_label(dp)
        lv_drop = 0.0
        rows_a = [R["pos"][k] for k in range(k0 + 2, mid)]
        rows_b = [R["pos"][k] for k in range(mid, k1)]
        with np.errstate(all="ignore"), __import__("warnings").catch_warnings():
            __import__("warnings").simplefilter("ignore")
            for name, series in R["lvl"].items():
                if LEVEL_BLOCK(name) not in on:
                    continue  # only the loaded block's DVFS level says anything about throttling
                a, b = np.nanmean(series[rows_a]), np.nanmean(series[rows_b])
                if math.isfinite(a) and math.isfinite(b) and a > 0.5:
                    lv_drop = max(lv_drop, a - b)
        tvd = [i for i, k in enumerate(R["keys"]) if k.startswith("TVD")]
        tvd_max = float(np.nanmax(T[[R["pos"][k] for k in range(k0, k1 + 1)]][:, tvd])) if tvd else float("nan")
        fan = [float(np.nanmean(f[[R["pos"][k] for k in range(k0, k1 + 1)]])) for f in R["fans"]]
        problems = []
        if label not in KNOWN:
            problems.append("负载落点异常(%s)" % label)
        if end_burst:
            problems.append("加载末尾有后台程序占用 %s" % "/".join(BLOCK_NAME[b] for b in end_burst))
        if ev["phase"] in CURRENT_PHASES and not ev.get("placement_ok", True):
            problems.append("线程没落在预期的簇上")
        if lv_drop > 0.08:
            problems.append("加载中频率档位下降(疑似降频)")
        if unstable:
            problems.append("功耗不稳:" + "/".join(BLOCK_NAME[b] for b in unstable))
        if tvd_max > 92:
            problems.append("热点估计 %.0f °C,接近降频点" % tvd_max)
        # Curve for the report: ΔT relative to the pre-load baseline, from k0-5 to the end of the cool window.
        span = [k for k in range(k0 - 5, k1 + R["meta"]["options"]["cool"] + 1) if k in R["pos"]]
        curve = T[[R["pos"][k] for k in span]] - base
        ev_out.append(dict(phase=ev["phase"], rep=ev["rep"], k0=k0, k1=k1, dp=dp, label=label, drop=drop,
                           base=base, curve=curve, curve_t=[k - k0 for k in span], problems=problems,
                           valid=not problems, tvd_max=tvd_max, fan=fan, load=load,
                           switch_ms=ev.get("switch_ms", (float("nan"), float("nan"))),
                           bursts=bursts))
    return ev_out


# ---------------------------------------------------------------- 回归:每个探头对各模块功耗的 °C/W

def solve(events, cols, si):
    if not cols or not events:
        return None
    X = np.array([[e["dp"][b] for b in cols] for e in events], dtype=float).reshape(len(events), len(cols))
    y = np.array([e["drop"][si] for e in events])
    ok = np.all(np.isfinite(X), 1) & np.isfinite(y)
    X, y = X[ok], y[ok]
    if len(y) < len(cols) or np.linalg.matrix_rank(X) < len(cols):
        return None
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    return coef


def fit_resistances(events, keys):
    valid = [e for e in events if e["valid"]]
    # A block gets a column only if some valid load drives it (the GPU phase lifts the Super channel by ~2.3 W:
    # that alone must not create a Super column, which would then be unidentifiable).
    cols = [b for b in BLOCKS if any(b in loaded_blocks(e["dp"]) for e in valid)]
    # M0 and M1 can only be told apart if some load drives one of them without the other (Super + one
    # M cluster). With only all-core loads their columns are nearly proportional; then fit them as one
    # combined "MM" column and leave the M0/M1 coefficients undefined.
    m_sep = True
    if "M0" in cols and "M1" in cols:
        if not any(set(loaded_blocks(e["dp"])) & {"M0", "M1"} in ({"M0"}, {"M1"}) for e in valid):
            m_sep = False
            for e in events:
                e["dp"]["MM"] = e["dp"]["M0"] + e["dp"]["M1"]
            cols = [b for b in cols if b not in ("M0", "M1")] + ["MM"]
    reps = sorted({e["rep"] for e in valid})
    R = np.full((len(keys), len(BLOCKS)), np.nan)
    Rmm = np.full(len(keys), np.nan)
    Rrep = np.full((len(reps), len(keys), len(BLOCKS)), np.nan)

    def store(c, row, mm=None):
        for j, b in enumerate(cols):
            if b == "MM":
                if mm is not None:
                    mm[0][mm[1]] = c[j]
            else:
                row[BLOCKS.index(b)] = c[j]
    for si in range(len(keys)):
        c = solve(valid, cols, si)
        if c is not None:
            store(c, R[si], (Rmm, si))
        for ri, r in enumerate(reps):
            c = solve([e for e in valid if e["rep"] == r], cols, si)
            if c is not None:
                store(c, Rrep[ri, si])
    # Uncertainty: leave-one-rep-out jackknife of the pooled fit. Unlike per-rep fits (exactly determined,
    # so one probe-event lost to a background burst voids that probe's whole rep) it still works when a
    # rep has a gap. Rjk[r] = fit without rep r; se = sqrt((n-1)/n * Σ (Rjk[r] - mean)^2).
    Rjk = np.full((len(reps), len(keys), len(BLOCKS)), np.nan)
    Rmm_jk = np.full((len(reps), len(keys)), np.nan)
    if len(reps) > 1:
        for ri, r in enumerate(reps):
            rest = [e for e in valid if e["rep"] != r]
            for si in range(len(keys)):
                c = solve(rest, cols, si)
                if c is not None:
                    store(c, Rjk[ri, si], (Rmm_jk[ri], si))
    with np.errstate(invalid="ignore"), __import__("warnings").catch_warnings():
        __import__("warnings").simplefilter("ignore")
        se = jackknife_se(Rjk)
        sd = se * math.sqrt(max(1, len(reps)))  # rep-to-rep spread equivalent, for display and the noise gate
    return R, se, sd, Rrep, cols, reps, m_sep, Rmm, Rjk, Rmm_jk


def jackknife_se(q):
    """Jackknife standard error along axis 0 (replicates), ignoring missing replicates."""
    q = np.asarray(q, dtype=float)
    n = np.sum(np.isfinite(q), 0)
    dev = q - np.nanmean(q, 0)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = np.sqrt((n - 1) / np.maximum(n, 1) * np.nansum(dev ** 2, 0))
    return np.where(n >= 2, out, np.nan)


def tail_bias(tau, cool):
    """Share of a first-order fast drop (time constant tau, s) that the line fitted to cooling seconds
    7..cool and extrapolated back to the stop still counts as 'slow' heat, i.e. how much too small the drop is."""
    if not (math.isfinite(tau) and tau > 0) or cool < 9:
        return float("nan")
    n = np.arange(7, cool + 1, dtype=float)
    y = np.exp(-n / tau)
    slope, icept = np.polyfit(n, y, 1)
    return float(icept)


def fit_tau(R_run, events, si):
    """Cooling time constant (s) from the first seconds after the stop: T = c + A·exp(-n/τ) + d·n."""
    taus = []
    for e in events:
        if not e["valid"]:
            continue
        k1 = e["k1"]
        ks = [k for k in range(k1, k1 + 13) if k in R_run["pos"]]
        if len(ks) < 8:
            continue
        y = R_run["T"][[R_run["pos"][k] for k in ks], si]
        n = np.arange(len(ks), dtype=float)
        if not np.all(np.isfinite(y)) or y[0] - y[min(6, len(y) - 1)] < 3:  # missing data / too small a step
            continue
        best = None
        for tau in np.arange(0.4, 4.01, 0.05):
            X = np.column_stack([np.ones_like(n), np.exp(-n / tau), n])
            c, *_ = np.linalg.lstsq(X, y, rcond=None)
            rss = float(np.sum((X @ c - y) ** 2))
            if best is None or rss < best[0]:
                best = (rss, tau)
        taus.append(best[1])
    return float(np.median(taus)) if taus else float("nan")


def gpu_partitions(R, events, gpu):
    """While the GPU is power-gated the SMC reports one shared value per GPU partition. Keys that read
    identical values in >= 80 % of the CPU-only frames belong to the same partition."""
    kidx = {k: i for i, k in enumerate(R["keys"])}
    rows = []
    for e in events:
        if e["label"] in ("Super", "Super+M0", "Super+M1", "全部 CPU"):
            rows += [R["pos"][k] for k in range(e["k0"] - 3, e["k1"] + 4) if k in R["pos"]]
    if len(rows) < 10 or len(gpu) < 8:
        return []
    G = R["T"][np.array(rows)][:, [kidx[k] for k in gpu]]
    eq = np.zeros((len(gpu), len(gpu)))
    for r in G:
        eq += r[:, None] == r[None, :]
    eq /= len(G)
    parent = list(range(len(gpu)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(gpu)):
        for j in range(i + 1, len(gpu)):
            if eq[i, j] >= 0.8:
                parent[find(i)] = find(j)
    groups = {}
    for i, k in enumerate(gpu):
        groups.setdefault(find(i), []).append(k)
    parts = [g for g in groups.values() if len(g) >= 4]
    return sorted(parts, key=lambda g: gpu.index(g[0]))


# ---------------------------------------------------------------- 判定

def analyse(d):
    R = load_run(d)
    keys, T = R["keys"], R["T"]
    events = analyse_events(R)
    gpu_rows = [R["pos"][k] for e in events if e["label"] == "GPU" for k in range(e["k0"] + 1, e["k1"] + 1) if k in R["pos"]]
    alias = find_aliases(keys, T, gpu_rows)
    Rm, se, sd, Rrep, cols, reps, m_sep, Rmm, Rjk, Rmm_jk = fit_resistances(events, keys)
    solved = bool(np.isfinite(Rm).any())
    kidx = {k: i for i, k in enumerate(keys)}
    out = dict(run=os.path.basename(os.path.abspath(d)), meta=R["meta"], events=events, keys=keys, alias=alias,
               cols=cols, nreps=len(reps), checks=[], flags=[], notes=[])
    stopped = R["meta"].get("stopped")
    meta = R["meta"]
    complete = meta.get("finished") is True or (
        "finished" not in meta and "planned_events" in meta and len(meta.get("events", [])) >= meta["planned_events"])
    if not stopped and "planned_events" in meta and not complete:
        stopped = "程序没有正常结束(被强制杀掉、崩溃或死机)"
    if stopped:
        out["notes"].append("测试提前结束:%s(完成 %d 次加载,计划 %s 次)" % (stopped, len(events), R["meta"].get("planned_events", "?")))
    if R.get("skipped"):
        out["notes"].append("%d 次加载的数据不完整(多半是测试中途停了),没有参与分析" % R["skipped"])
    if R["sw"]:
        miss = sum(1 for f in R["sw"] if not f["tick_ok"])
        ms = [f["ms"] for f in R["sw"] if f["what"] and math.isfinite(f["ms"])]
        if ms:
            out["notes"].append("负载开关相对 SMC 节拍:中位数 %+.0f ms,最早 %+.0f ms,最晚 %+.0f ms;%d 个节拍没看到刷新(按预测时刻计)" % (
                float(np.median(ms)), min(ms), max(ms), miss))
    if not m_sep:
        out["notes"].append("没有只加载一个 M 簇的负载,M0 和 M1 分不开")
    probe_cols = [kidx[k] for k in keys if k.startswith(("Tp0", "Tm", "Tg")) and k not in alias]
    hit = [e for e in events if e["valid"] and e["bursts"]]
    lost = sum(int(np.sum(~np.isfinite(e["drop"][probe_cols]))) for e in events if e["valid"])
    if R["meta"]["options"]["cool"] < 12 and hit:
        out["notes"].append("%d 次冷却里有后台程序短暂占用过 CPU/GPU(冷却不到 12 秒,没有逐个探头剔除)" % len(hit))
    elif hit or lost:
        out["notes"].append("%d 次冷却里有后台程序短暂占用过 CPU/GPU;受影响的探头按单次剔除,共 %d 个「探头×次」(占 %.1f%%),其余照常使用" % (
            len(hit), lost, 100.0 * lost / max(1, len(probe_cols) * len([e for e in events if e["valid"]]))))

    def rv(k, b):
        return Rm[kidx[k], BLOCKS.index(b)]

    def group_stat(ks, b):
        """Pooled median R of keys `ks` for block b, and the same median in each jackknife replicate."""
        bi = BLOCKS.index(b)
        pooled = float(np.nanmedian([Rm[kidx[k], bi] for k in ks]))
        per = []
        for ri in range(len(reps)):
            v = [Rjk[ri, kidx[k], bi] for k in ks if math.isfinite(Rjk[ri, kidx[k], bi])]
            per.append(float(np.median(v)) if len(v) >= max(3, len(ks) // 2) else float("nan"))
        return pooled, np.array(per)

    def ratio(a_ks, ba, b_ks, bb):
        """(group b / group a) - 1, with its jackknife standard error."""
        pa, qa = group_stat(a_ks, ba)
        pb, qb = group_stat(b_ks, bb)
        sig = float(jackknife_se(qb / qa - 1))
        return pb / pa - 1, sig, pa, pb

    def tmean(v):
        """20 % trimmed mean: GPU partitions hold two clusters of probes (on and off the active cores),
        where a median can jump between clusters (it put one partition 6 % low in the first full run)."""
        v = np.sort(np.asarray([x for x in v if math.isfinite(x)], dtype=float))
        if len(v) < 5:
            return float("nan")
        k = int(len(v) * 0.2)
        return float(np.mean(v[k:len(v) - k]))

    def gpu_compare(ka, kb):
        """(partition b vs a) - 1. If their probes correspond in key order (same count, r >= 0.7), the median
        of probe-by-probe ratios; otherwise the ratio of trimmed means. Jackknife SE either way."""
        ra = np.array([Rm[kidx[k], 3] for k in ka])
        rb = np.array([Rm[kidx[k], 3] for k in kb])
        ok = np.isfinite(ra) & np.isfinite(rb) if len(ka) == len(kb) else None
        corr = float(np.corrcoef(ra[ok], rb[ok])[0, 1]) if ok is not None and ok.sum() > 4 else float("nan")
        paired = math.isfinite(corr) and corr >= 0.7

        def stat(src):
            a = np.array([src[kidx[k], 3] for k in ka])
            b = np.array([src[kidx[k], 3] for k in kb])
            if paired:
                m = np.isfinite(a) & np.isfinite(b)
                return float(np.median(b[m] / a[m] - 1)) if m.sum() > 4 else float("nan")
            return tmean(b) / tmean(a) - 1
        r = stat(Rm)
        sig = float(jackknife_se([stat(Rjk[ri]) for ri in range(len(reps))])) if len(reps) > 1 else float("nan")
        return r, sig, paired, corr

    def judged(r, sig, limit):
        return abs(r) > limit and (not math.isfinite(sig) or abs(r) > K_SIGMA * sig)

    def pm(sig):
        if not math.isfinite(sig):
            return ""
        return "(±%.1f%%)" % (sig * 100) if sig < 0.01 else "(±%.0f%%)" % (sig * 100)

    # Groups.
    sup = [k for k in keys if k.startswith("Tp0") and k not in alias]
    gpu = [k for k in keys if k.startswith("Tg") and k not in alias]
    mk = [k for k in keys if k.startswith("Tm") and k not in alias]
    m0, m1 = [], []
    for k in mk:
        a, b = rv(k, "M0"), rv(k, "M1")
        if math.isfinite(a) and math.isfinite(b):
            (m0 if a > b else m1).append(k)
    out["groups"] = dict(super=sup, m0=m0, m1=m1, gpu=gpu)

    # Per-sensor rows: R for the sensor's own block.
    home = {**{k: "S" for k in sup}, **{k: "M0" for k in m0}, **{k: "M1" for k in m1}, **{k: "G" for k in gpu}}
    rel_noise = []
    out["rows"] = {}
    gpu_events = [e for e in events if e["label"] == "GPU"]
    for k, b in home.items():
        i, bi = kidx[k], BLOCKS.index(b)
        row = dict(key=k, block=b, r=Rm[i, bi], se=se[i, bi], sd=sd[i, bi],
                   tau=fit_tau(R, gpu_events if b == "G" else events, i))
        out["rows"][k] = row
        if math.isfinite(row["r"]) and row["r"] > 0 and math.isfinite(row["sd"]):
            rel_noise.append(row["sd"] / row["r"])
    noise = float(np.median(rel_noise)) if rel_noise else float("nan")
    out["noise"] = noise

    valid = [e for e in events if e["valid"]]
    for e in events:
        if not e["valid"]:
            out["notes"].append("第 %d 轮 %s 被排除:%s" % (e["rep"], e["label"], ";".join(e["problems"])))
    if len(reps) < 2:
        out["notes"].append("只有 1 轮,没有轮间误差,只按百分比阈值判断")

    def flag(cond, text):
        if cond:
            out["flags"].append(text)

    # 1) Super: same probe position across the 6 cores.
    sup_cores = []
    nsc = len(sup) // 3  # three probes per Super core, in key order (Mac17,14)
    n_super_cpu = sum(1 for c in meta.get("cpu_map", []) if c.get("cluster") == "Super")
    if n_super_cpu and len(sup) != 3 * n_super_cpu:
        out["checks"].append(dict(name="Super 核同位置探头", value="数据不足(%d 个 Super 探头对不上 %d 个 Super 核 × 3)" % (
            len(sup), n_super_cpu), limit="", ok=None))
    elif not any(loaded_blocks(e["dp"]) == ["S"] for e in events if e["valid"]):
        out["checks"].append(dict(name="Super 核同位置探头", value="数据不足(需要只加载 Super 簇的负载 S6)", limit="", ok=None))
    elif len(sup) >= 6 and len(sup) % 3 == 0 and "S" in cols:
        for p in range(3):
            vals = [out["rows"][sup[c * 3 + p]] for c in range(nsc)]
            med = float(np.nanmedian([v["r"] for v in vals]))
            for c, v in enumerate(vals):
                v["dev"] = (v["r"] - med) / med if med > 0 else float("nan")
                sig = v["se"] if math.isfinite(v["se"]) else 0.0
                v["flag"] = bool(v["dev"] > SUPER_HI and (v["r"] - med) > K_SIGMA * sig)
                flag(v["flag"], "Super 第 %d 核的第 %d 个探头 %s 比同位置中位数高 %.0f%%" % (c + 1, p + 1, v["key"], v["dev"] * 100))
        devs = [out["rows"][k]["dev"] for k in sup if math.isfinite(out["rows"][k]["dev"])]
        if devs:
            out["checks"].append(dict(name="Super %d 核同位置探头" % nsc, value="最高偏离 %+.0f%%" % (max(devs) * 100),
                                      limit="+%d%%" % (SUPER_HI * 100), ok=not any(out["rows"][k]["flag"] for k in sup)))
            sup_cores = [[out["rows"][sup[c * 3 + p]] for p in range(3)] for c in range(nsc)]
        else:
            out["checks"].append(dict(name="Super %d 核同位置探头" % nsc, value="数据不足(回归解不出来)", limit="", ok=None))
    else:
        out["checks"].append(dict(name="Super 核同位置探头", value="数据不足", limit="", ok=None))
    out["super_cores"] = sup_cores

    # 2) M0 vs M1 (mirrored clusters).
    out["m_pairs"] = None
    if len(m0) >= 6 and len(m1) >= 6 and "M0" in cols and "M1" in cols:
        # The two clusters number their probes the same way (key order); if the per-probe pattern repeats
        # (r >= 0.7), compare probe by probe, otherwise only the medians.
        n = min(len(m0), len(m1))
        r0 = np.array([out["rows"][k]["r"] for k in m0[:n]])
        r1 = np.array([out["rows"][k]["r"] for k in m1[:n]])
        corr = float(np.corrcoef(r0, r1)[0, 1]) if n > 2 else float("nan")
        paired = len(m0) == len(m1) and math.isfinite(corr) and corr >= 0.7
        r, sig, p0, p1 = ratio(m0, "M0", m1, "M1")
        if paired:
            ok = np.isfinite(r0) & np.isfinite(r1)
            r = float(np.median(r1[ok] / r0[ok] - 1))
            per = []
            for ri in range(len(reps)):
                a = np.array([Rjk[ri, kidx[k], 1] for k in m0])
                b = np.array([Rjk[ri, kidx[k], 2] for k in m1])
                ok = np.isfinite(a) & np.isfinite(b)
                per.append(float(np.median(b[ok] / a[ok] - 1)) if ok.sum() >= n // 2 else float("nan"))
            sig = float(jackknife_se(per))
        # Cross-check that does not depend on how the other loads went: only the all-core loads, where
        # both clusters run at the same time and power. Subtract the Super cluster's share (from the
        # regression), then compare cluster by cluster. Whatever the heatsink history adds to an event
        # adds to both clusters alike and cancels in the ratio. (M0<->M1 mutual heating stays in and
        # dilutes a real difference by roughly a fifth.)
        sym = []
        for e in valid:
            if e["label"] != "全部 CPU" or e["phase"] != "ALL":
                continue
            a = np.array([(e["drop"][kidx[k]] - rv(k, "S") * e["dp"]["S"]) / e["dp"]["M0"] for k in m0[:n]])
            b = np.array([(e["drop"][kidx[k]] - rv(k, "S") * e["dp"]["S"]) / e["dp"]["M1"] for k in m1[:n]])
            ok = np.isfinite(a) & np.isfinite(b)
            if ok.sum() < n // 2:
                continue
            sym.append(float(np.median(b[ok] / a[ok] - 1)) if paired else float(np.median(b[ok]) / np.median(a[ok]) - 1))
        r2 = float(np.mean(sym)) if sym else float("nan")
        sig2 = float(np.std(sym, ddof=1) / math.sqrt(len(sym))) if len(sym) >= 2 else float("nan")
        if not math.isfinite(r2):
            # The rule needs both estimates; without a valid all-core load it cannot be applied.
            out["checks"].append(dict(name="M0 与 M1(镜像的两个簇)", value="M1 比 M0 %+.0f%%%s;缺少有效的全核负载,没法交叉验证" % (r * 100, pm(sig)),
                                      limit="±%d%%(两种都超)" % (M_ASYM * 100), ok=None))
        else:
            bad1, bad2 = judged(r, sig, M_ASYM), judged(r2, sig2, M_ASYM)
            value = "M1 比 M0 %+.0f%%%s;全核时 %+.0f%%%s" % (r * 100, pm(sig), r2 * 100, pm(sig2))
            if bad1 and bad2 and r * r2 < 0:
                out["checks"].append(dict(name="M0 与 M1(镜像的两个簇)", value=value + ",方向相反",
                                          limit="±%d%%(两种都超)" % (M_ASYM * 100), ok=None))
                out["notes"].append("M0/M1 的两种估计都超过阈值但方向相反,这一项无法判断")
            else:
                bad = bad1 and bad2
                flag(bad, "M1 簇每瓦温升比 M0 %s %.0f%%(只看全核负载:%+.0f%%)" % ("高" if r > 0 else "低", abs(r) * 100, r2 * 100))
                if bad1 and not bad2:
                    out["notes"].append("M0/M1:回归估计 %+.0f%% 超过阈值,全核对称估计 %+.0f%% 没超;按规则记为通过。全核对称估计不受"
                                        "「哪个簇被单独加载过」的影响,以它为准%s" % (
                                            r * 100, r2 * 100, ",但它也接近阈值,建议再跑一次确认" if abs(r2) > M_ASYM - 0.05 else ""))
                elif bad2 and not bad1:
                    out["notes"].append("M0/M1:全核对称估计 %+.0f%% 超过阈值,回归估计 %+.0f%% 没超;按规则记为通过,但值得再跑一次确认" % (
                        r2 * 100, r * 100))
                out["checks"].append(dict(name="M0 与 M1(镜像的两个簇)", value=value, limit="±%d%%(两种都超)" % (M_ASYM * 100), ok=not bad))
        per_rep = []
        for ri, rp in enumerate(reps):
            solo = sorted({e["label"] for e in valid if e["rep"] == rp and e["label"] in ("Super+M0", "Super+M1")})
            a = np.array([Rrep[ri, kidx[k], 1] for k in m0[:n]])
            b = np.array([Rrep[ri, kidx[k], 2] for k in m1[:n]])
            ok = np.isfinite(a) & np.isfinite(b)
            per_rep.append(dict(rep=rp, solo="、".join(solo) or "–", ratio=float(np.median(b[ok] / a[ok] - 1)) if ok.sum() >= 3 else float("nan")))
        out["m_pairs"] = dict(m0=m0[:n], m1=m1[:n], corr=corr, paired=paired, ratio=r, sig=sig, med0=p0, med1=p1,
                              sym=r2, sym_sig=sig2, per_rep=per_rep)
    else:
        out["checks"].append(dict(name="M0 与 M1(镜像的两个簇)", value="数据不足(两个 M 簇没能分开加载)", limit="", ok=None))

    # 3) GPU: four partitions, paired by how strongly the CPU loads heat them (accepted only if the two
    # pairs separate clearly, beyond 3 jackknife SE and by 1.5x); the two partitions of a pair should match,
    # and the pairs should not differ by more than GPU_NF.
    out["gpu_parts"] = []
    parts = gpu_partitions(R, events, gpu) if "G" in cols else []
    cpu_cols = "S" in cols and (("M0" in cols and "M1" in cols) or "MM" in cols)

    def coupling(ks, src, ri=None):
        """near (total CPU coupling) and side (M0 minus M1 coupling) from the pooled fit or replicate ri."""
        med = lambda bi: float(np.nanmedian([src[kidx[k], bi] for k in ks]))
        cs = med(0)
        if m_sep:
            c0, c1 = med(1), med(2)
        else:  # M0/M1 not separable: the combined-M coefficient, split evenly (same quantity in the replicates)
            mm = Rmm if ri is None else Rmm_jk[ri]
            c0 = c1 = float(np.nanmedian([mm[kidx[k]] for k in ks])) / 2
        return cs, c0, c1

    if len(parts) == 4 and cpu_cols:
        info = []
        for ks in parts:
            cs, c0, c1 = coupling(ks, Rm)
            reps_ = [coupling(ks, Rjk[ri], ri) for ri in range(len(reps))]
            info.append(dict(keys=ks, near=cs + c0 + c1, side=c0 - c1, cs=cs, c0=c0, c1=c1, r=tmean([Rm[kidx[k], 3] for k in ks]),
                             near_jk=[a + b + c for a, b, c in reps_], side_jk=[b - c for a, b, c in reps_]))
        order = sorted(range(4), key=lambda i: -info[i]["near"])
        gap = min(info[i]["near"] for i in order[:2]) - max(info[i]["near"] for i in order[2:])
        gap_jk = [min(info[i]["near_jk"][ri] for i in order[:2]) - max(info[i]["near_jk"][ri] for i in order[2:])
                  for ri in range(len(reps))]
        gap_se = float(jackknife_se(gap_jk)) if len(reps) > 1 else float("nan")
        far_max = max(info[i]["near"] for i in order[2:])
        rows_clear = gap > 0 and (gap > K_SIGMA * gap_se if math.isfinite(gap_se) else gap > 0.03) and \
            min(info[i]["near"] for i in order[:2]) > 1.5 * max(far_max, 1e-6)
        # While powered down a partition reports one shared value; if another key reads exactly the same in
        # every CPU-only frame, that key is where the value comes from (on Mac17,14: A = Ts0a, B = Ts0U).
        cpu_rows = sorted({R["pos"][k] for e in events if e["label"] in ("Super", "Super+M0", "Super+M1", "全部 CPU")
                           for k in range(e["k0"] - 3, e["k1"] + 4) if k in R["pos"]})
        for i, ks in enumerate(parts):
            info[i]["standin"] = None
            block = T[np.ix_(cpu_rows, [kidx[k] for k in ks])] if cpu_rows else np.zeros((0, 1))
            shared = [r for r, row in zip(cpu_rows, block) if np.all(np.isfinite(row)) and np.ptp(row) == 0]
            if len(shared) >= 10:
                v = T[shared, kidx[ks[0]]]
                for k2 in keys:
                    if k2.startswith("Tg") or k2 in alias:
                        continue
                    w = T[shared, kidx[k2]]
                    if np.all(np.isfinite(w)) and np.max(np.abs(w - v)) <= 1 / 64 + 1e-6:
                        info[i]["standin"] = k2
                        break
        # Partitions are lettered A-D in key order. Their positions on the GPU die are NOT known: while the
        # GPU is power-gated each partition reports one shared reading of unknown location, and that is all
        # the CPU-only loads give. So the pairs are named by data ("the pair the CPU heats more"), not by place.
        for i in range(4):
            info[i]["letter"] = "ABCD"[i]
            info[i]["name"] = "分区 " + "ABCD"[i]
        if not rows_clear:
            out["gpu_parts"] = list(info)
            out["checks"].append(dict(name="GPU 分区", value="分不清哪一对分区被 CPU 加热得多(两对差别不够明显),没法配对比较",
                                      limit="", ok=None))
        else:
            for pair, desc in ((order[:2], "CPU 加热得多的一对"), (order[2:], "CPU 加热得少的一对")):
                a, b = sorted(pair)  # by letter
                la, lb = info[a]["letter"], info[b]["letter"]
                info[a]["role"] = info[b]["role"] = desc
                out["gpu_parts"] += [info[a], info[b]]
                r, sig, paired, corr = gpu_compare(info[a]["keys"], info[b]["keys"])
                bad = judged(r, sig, GPU_LR)
                flag(bad, "GPU 分区 %s 和 %s 相差 %.0f%%" % (la, lb, abs(r) * 100))
                how = "逐个探头对比" if paired else "截尾均值"
                out["checks"].append(dict(name="GPU 分区 %s·%s(%s)" % (la, lb, desc),
                                          value="%s 比 %s %+.0f%%%s,%s" % (lb, la, r * 100, pm(sig), how),
                                          limit="±%d%%" % (GPU_LR * 100), ok=not bad))
                info[a]["pair"] = info[b]["pair"] = dict(paired=paired, corr=corr)
            hot = "·".join(sorted(info[i]["letter"] for i in order[:2]))
            cold = "·".join(sorted(info[i]["letter"] for i in order[2:]))
            near_keys = info[order[0]]["keys"] + info[order[1]]["keys"]
            far_keys = info[order[2]]["keys"] + info[order[3]]["keys"]
            r, sig, *_ = gpu_compare(near_keys, far_keys)
            bad = judged(r, sig, GPU_NF)
            flag(bad, "GPU 分区 %s 比 %s %s %.0f%%" % (cold, hot, "高" if r > 0 else "低", abs(r) * 100))
            out["checks"].append(dict(name="GPU 两对分区之间(%s 对比 %s)" % (cold, hot), value="%+.0f%%%s" % (r * 100, pm(sig)),
                                      limit="±%d%%" % (GPU_NF * 100), ok=not bad))
    else:
        why = ("没找到 4 个分区(找到 %d 个)" % len(parts) if "G" in cols and cpu_cols else
               "需要 GPU 负载" if "G" not in cols else "需要分别驱动 Super 簇和 M 簇的 CPU 负载")
        out["checks"].append(dict(name="GPU 分区", value="数据不足(%s)" % why, limit="", ok=None))
    gr = [out["rows"][k]["r"] for k in gpu if math.isfinite(out["rows"][k]["r"])]
    out["gpu_med"] = float(np.median(gr)) if gr else float("nan")

    # 4) Layout from heat (descriptive, not part of the verdict): how much each CPU cluster's probes warm per
    # watt of the other clusters. The pair that heats each other least sits at the two ends of the row.
    out["layout"] = None
    if m_sep and all(b in cols for b in ("S", "M0", "M1")) and sup and m0 and m1:
        grp = {"S": sup, "M0": m0, "M1": m1}
        C = {g: {b: tmean([Rm[kidx[k], BLOCKS.index(b)] for k in ks]) for b in BLOCKS if b in cols} for g, ks in grp.items()}
        mutual = {a + "-" + b: C[a][b] + C[b][a] for a, b in (("S", "M0"), ("S", "M1"), ("M0", "M1"))}
        ends = min(mutual, key=mutual.get)
        middle = ({"S", "M0", "M1"} - set(ends.split("-"))).pop()
        rest = sorted(v for k, v in mutual.items() if k != ends)
        e0, e1 = ends.split("-")
        cross = [C[a][b] for a in grp for b in grp if a != b]
        agree = True
        for ri in range(len(reps)):
            Cr = {g: {b: tmean([Rjk[ri, kidx[k], BLOCKS.index(b)] for k in ks]) for b in ("S", "M0", "M1")} for g, ks in grp.items()}
            mr = {a + "-" + b: Cr[a][b] + Cr[b][a] for a, b in (("S", "M0"), ("S", "M1"), ("M0", "M1"))}
            if all(math.isfinite(v) for v in mr.values()) and min(mr, key=mr.get) != ends:
                agree = False
        clear = bool(rest[0] > 2 * max(mutual[ends], 1e-6) and all(math.isfinite(v) and v > 0 for v in cross) and agree)
        out["layout"] = dict(C=C, mutual=mutual, order=[e0, middle, e1], clear=clear)
        mp = out.get("m_pairs")
        if mp and mp["paired"] and "G" in cols:
            a0 = np.array([Rm[kidx[k], 2] for k in mp["m0"]])   # M0 probes heated by M1
            g0 = np.array([Rm[kidx[k], 3] for k in mp["m0"]])
            g1 = np.array([Rm[kidx[k], 3] for k in mp["m1"]])
            ex = np.array([Rm[kidx[k1], 2] / Rm[kidx[k0], 1] - 1 for k0, k1 in zip(mp["m0"], mp["m1"])])
            ok = np.isfinite(a0) & np.isfinite(g0) & np.isfinite(g1) & np.isfinite(ex)
            if ok.sum() >= 8:
                facing = a0 > np.median(a0[ok])
                out["layout"].update(
                    gpu_corr=float(np.corrcoef(g0[ok], g1[ok])[0, 1]),
                    ex_facing=float(np.median(ex[ok & facing])), ex_rest=float(np.median(ex[ok & ~facing])))

    # Verdict.
    usable = [c for c in out["checks"] if c["ok"] is not None]
    strong = [c for c in usable if not c["name"].startswith("Super")]  # the symmetric comparisons
    if stopped:
        out["verdict"], out["why"] = "无法判断", "测试提前结束(%s),数据不完整" % stopped
    elif not solved:
        out["verdict"], out["why"] = "无法判断", "有效的加载不够,回归解不出来(每块的每瓦温升都算不出)"
    elif R["meta"]["options"]["cool"] < 12:
        # Three smoke runs (6 s cooling) gave M1/M0 of +4 %, +16 % and +24 %: without the tail fit the drop
        # still carries the heatsink's slow decay and leftovers from the previous load.
        out["verdict"], out["why"] = "无法判断", "冷却只记录了 %d 秒(冒烟测试),降温量不够准,这次的数字只用来检查程序能跑" % R["meta"]["options"]["cool"]
    elif not usable or len(valid) < 3:
        out["verdict"], out["why"] = "无法判断", "有效的加载次数不够"
    elif not strong and not out["flags"]:
        out["verdict"], out["why"] = "无法判断", "缺少 M0/M1 或 GPU 分区的对称比较(这次没跑对应的负载),只看 Super 簇下不了结论"
    elif math.isfinite(noise) and noise > NOISE_MAX:
        out["verdict"] = "无法判断"
        out["why"] = "轮间波动太大(相对波动中位数 %.0f%%,上限 %d%%),多半是测试时机器上有别的负载" % (noise * 100, NOISE_MAX * 100)
    elif out["flags"]:
        out["verdict"], out["why"] = "可疑", ";".join(out["flags"])
    else:
        out["verdict"], out["why"] = "均匀", "本该一致的地方之间没有超出阈值的差异"
    missing = [c["name"] for c in out["checks"] if c["ok"] is None]
    if missing and out["verdict"] != "无法判断":
        out["notes"].append("这几项没法检查:" + "、".join(missing))
    out["taus"] = {g: float(np.nanmedian([out["rows"][k]["tau"] for k in ks])) if ks else float("nan")
                   for g, ks in out["groups"].items()}
    return out, R


# ---------------------------------------------------------------- SVG / HTML

def esc(s):
    return html.escape(str(s), quote=True)


def fmt(x, nd=2):
    return "–" if x is None or not math.isfinite(x) else ("%." + str(nd) + "f") % x


def nice_ticks(lo, hi, n=5):
    if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
        return [lo]
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=10 * mag)
    first = math.ceil(lo / step) * step
    return [round(first + i * step, 10) for i in range(int((hi - first) / step) + 1)]


class Plot:
    def __init__(self, w, h, xlo, xhi, ylo, yhi, ml=52, mr=16, mt=14, mb=40):
        self.w, self.h, self.ml, self.mr, self.mt, self.mb = w, h, ml, mr, mt, mb
        self.xlo, self.xhi, self.ylo, self.yhi = xlo, xhi, ylo, yhi
        self.parts = []

    def X(self, x):
        return self.ml + (x - self.xlo) / (self.xhi - self.xlo) * (self.w - self.ml - self.mr)

    def Y(self, y):
        return self.mt + (self.yhi - y) / (self.yhi - self.ylo) * (self.h - self.mt - self.mb)

    def axes(self, xlabel, ylabel, xticks=None, yticks=None, xfmt=lambda v: "%g" % v, yfmt=lambda v: "%g" % v):
        p = self.parts
        for y in yticks or nice_ticks(self.ylo, self.yhi):
            if self.ylo <= y <= self.yhi:
                p.append('<line class="grid" x1="%.1f" x2="%.1f" y1="%.1f" y2="%.1f"/>' % (self.ml, self.w - self.mr, self.Y(y), self.Y(y)))
                p.append('<text class="tick" x="%.1f" y="%.1f" text-anchor="end">%s</text>' % (self.ml - 6, self.Y(y) + 4, esc(yfmt(y))))
        for x in xticks or nice_ticks(self.xlo, self.xhi, 8):
            if self.xlo <= x <= self.xhi:
                p.append('<text class="tick" x="%.1f" y="%.1f" text-anchor="middle">%s</text>' % (self.X(x), self.h - self.mb + 16, esc(xfmt(x))))
        p.append('<line class="axis" x1="%.1f" x2="%.1f" y1="%.1f" y2="%.1f"/>' % (self.ml, self.w - self.mr, self.h - self.mb, self.h - self.mb))
        p.append('<text class="atitle" x="%.1f" y="%.1f" text-anchor="middle">%s</text>' % ((self.ml + self.w - self.mr) / 2, self.h - 6, esc(xlabel)))
        p.append('<text class="atitle" transform="translate(12,%.1f) rotate(-90)" text-anchor="middle">%s</text>' % ((self.mt + self.h - self.mb) / 2, esc(ylabel)))

    def svg(self, extra_attr=""):
        return '<svg class="chart" viewBox="0 0 %d %d" width="100%%" role="img" %s>%s</svg>' % (self.w, self.h, extra_attr, "".join(self.parts))


SERIES = {"super": "s1", "m0": "s2", "m1": "s3", "gpu": "s4"}


def curve_panel(title, evs, groups, keys):
    """Group-median ΔT over time (mean over the events of one kind), with a 10–90 % band per group."""
    kidx = {k: i for i, k in enumerate(keys)}
    tt = sorted(set.intersection(*[set(e["curve_t"]) for e in evs]))
    data = {}
    for g, ks in groups.items():
        if not ks:
            continue
        cols = [kidx[k] for k in ks]
        meds, los, his = [], [], []
        for t in tt:
            vals = np.nanmean(np.array([e["curve"][e["curve_t"].index(t)][cols] for e in evs]), 0)
            vals = vals[np.isfinite(vals)]
            meds.append(float(np.median(vals)) if len(vals) else 0.0)
            los.append(float(np.percentile(vals, 10)) if len(vals) else 0.0)
            his.append(float(np.percentile(vals, 90)) if len(vals) else 0.0)
        data[g] = (meds, los, his)
    ymax = max(max(v[2]) for v in data.values())
    ymin = min(0, min(min(v[1]) for v in data.values()))
    P = Plot(800, 260, tt[0], tt[-1], ymin, ymax * 1.08)
    load = evs[0]["k1"] - evs[0]["k0"]
    P.parts.append('<rect class="loadband" x="%.1f" y="%.1f" width="%.1f" height="%.1f"/>' % (P.X(0), P.mt, P.X(load) - P.X(0), P.h - P.mt - P.mb))
    P.parts.append('<text class="tick" x="%.1f" y="%.1f">加载 %d s</text>' % (P.X(0) + 4, P.mt + 12, load))
    P.axes("时间(秒,0 = 开始加载)", "温升 ΔT(°C)")
    series_js = []
    for g, (med, lo, hi) in data.items():
        c = SERIES[g]
        pts = " ".join("%.1f,%.1f" % (P.X(t), P.Y(v)) for t, v in zip(tt, hi)) + " " + \
              " ".join("%.1f,%.1f" % (P.X(t), P.Y(v)) for t, v in reversed(list(zip(tt, lo))))
        P.parts.append('<polygon class="band %s" points="%s"/>' % (c, pts))
        P.parts.append('<polyline class="line %s" points="%s"/>' % (c, " ".join("%.1f,%.1f" % (P.X(t), P.Y(v)) for t, v in zip(tt, med))))
        series_js.append(dict(name=GROUP_NAME[g], cls=c, y=[round(v, 2) for v in med]))
    meta = dict(x=tt, x0=P.X(tt[0]), x1=P.X(tt[-1]), top=P.mt, bottom=P.h - P.mb, series=series_js, unit="°C", xname="t = %s s")
    legend = "".join('<span class="key"><i class="lk %s"></i>%s</span>' % (SERIES[g], esc(GROUP_NAME[g])) for g in data)
    return ('<figure class="panel"><figcaption>%s<span class="sub">%d 次的平均;线 = 组内中位数,浅色带 = 组内 10–90%%</span></figcaption>'
            '<div class="legend">%s</div><div class="lc" data-chart="%s">%s</div></figure>') % (
        esc(title), len(evs), legend, esc(json.dumps(meta)), P.svg())


def super_chart(res):
    cores = res["super_cores"]
    if not cores:
        return ""
    vals = [v["r"] for c in cores for v in c if math.isfinite(v["r"])]
    errs = [v["sd"] if math.isfinite(v["sd"]) else 0 for c in cores for v in c]
    ylo, yhi = 0, max(vals) * 1.15 + (max(errs) if errs else 0)
    n = len(cores)
    P = Plot(800, 260, 0.5, n + 0.5, ylo, yhi)
    P.axes("Super 核(键名顺序,每核 3 个探头)", "每瓦温升(°C/W)", xticks=list(range(1, n + 1)), xfmt=lambda v: "核 %d" % v)
    for p in range(3):
        cls = "s%d" % (p + 1)
        pts = []
        for c in range(n):
            v = cores[c][p]
            x = P.X(c + 1 + (p - 1) * 0.18)
            y = P.Y(v["r"])
            if math.isfinite(v["sd"]):
                P.parts.append('<line class="err" x1="%.1f" x2="%.1f" y1="%.1f" y2="%.1f"/>' % (x, x, P.Y(v["r"] - v["sd"]), P.Y(v["r"] + v["sd"])))
            pts.append((x, y))
            tip = "%s(核 %d · 探头 %d):%.3f °C/W%s,偏离同位置中位数 %+.0f%%" % (
                v["key"], c + 1, p + 1, v["r"], "" if not math.isfinite(v["sd"]) else " ± %.3f" % v["sd"], v.get("dev", float("nan")) * 100)
            P.parts.append('<circle class="dot %s%s" cx="%.1f" cy="%.1f" r="5" tabindex="0" data-tip="%s"/>' % (
                cls, " flagged" if v.get("flag") else "", x, y, esc(tip)))
            if v.get("flag"):
                P.parts.append('<text class="flagtxt" x="%.1f" y="%.1f" text-anchor="middle">⚠ %s</text>' % (x, y - 10, esc(v["key"])))
    legend = "".join('<span class="key"><i class="dk s%d"></i>第 %d 个探头</span>' % (p + 1, p + 1) for p in range(3))
    return ('<figure class="panel"><figcaption>Super 簇:%d 个核 × 3 个探头<span class="sub">竖线 = 轮间标准差。'
            '同一位置的探头应该大致相当,但各核在簇里的位置不同(有的挨着 M0,有的在簇的边上),本身就有差异</span></figcaption>'
            '<div class="legend">%s</div>%s</figure>') % (n, legend, P.svg())


def strip(P, x0, vals, cls="s1"):
    """Dots for one column of a strip plot, spread deterministically so they do not overlap."""
    for j, (v, k, tip) in enumerate(sorted(vals)):
        jit = ((j * 7) % 11 - 5) * 3.4
        P.parts.append('<circle class="dot %s" cx="%.1f" cy="%.1f" r="4.5" tabindex="0" data-tip="%s"/>' % (cls, x0 + jit, P.Y(v), esc(tip)))


def m_chart(res):
    mp = res["m_pairs"]
    if not mp:
        return ""
    cols = [("M0 簇", res["groups"]["m0"], mp["med0"]), ("M1 簇", res["groups"]["m1"], mp["med1"])]
    allv = [res["rows"][k]["r"] for _, ks, _ in cols for k in ks if math.isfinite(res["rows"][k]["r"])]
    P = Plot(800, 300, 0.4, 2.6, 0, max(allv) * 1.15)
    P.axes("", "每瓦温升(°C/W)", xticks=[1, 2], xfmt=lambda v: cols[int(v) - 1][0])
    x0, x1 = P.X(1), P.X(2)
    if mp["paired"]:
        for a, b in zip(mp["m0"], mp["m1"]):
            ra, rb = res["rows"][a]["r"], res["rows"][b]["r"]
            if math.isfinite(ra) and math.isfinite(rb):
                P.parts.append('<line class="pair" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>' % (x0 + 6, P.Y(ra), x1 - 6, P.Y(rb)))
                for x, k, v, other, cls in ((x0, a, ra, b, "s2"), (x1, b, rb, a, "s3")):
                    tip = "%s:%.3f °C/W(对应 %s,M1/M0 %+.0f%%)" % (k, v, other, (rb / ra - 1) * 100)
                    P.parts.append('<circle class="dot %s" cx="%.1f" cy="%.1f" r="4.5" tabindex="0" data-tip="%s"/>' % (cls, x, P.Y(v), esc(tip)))
    else:
        for i, (name, ks, _) in enumerate(cols):
            vals = [(res["rows"][k]["r"], k, "%s(%s):%.3f °C/W" % (k, name, res["rows"][k]["r"])) for k in ks if math.isfinite(res["rows"][k]["r"])]
            strip(P, P.X(i + 1), vals, "s2" if i == 0 else "s3")
    for i, (name, ks, med) in enumerate(cols):
        x = P.X(i + 1)
        P.parts.append('<line class="medbar" x1="%.1f" x2="%.1f" y1="%.1f" y2="%.1f"/>' % (x - 30, x + 30, P.Y(med), P.Y(med)))
        P.parts.append('<text class="vlab" x="%.1f" y="%.1f" text-anchor="%s">中位数 %.3f</text>' % (
            x - 36 if i == 0 else x + 36, P.Y(med) + 4, "end" if i == 0 else "start", med))
    if mp["paired"]:
        diffs = [res["rows"][b]["r"] / res["rows"][a]["r"] - 1 for a, b in zip(mp["m0"], mp["m1"])
                 if math.isfinite(res["rows"][a]["r"]) and math.isfinite(res["rows"][b]["r"])]
        up = sum(1 for x in diffs if x > 0.02)
        down = sum(1 for x in diffs if x < -0.02)
        sym_txt = "全核对称估计 %+.0f%%" % (mp["sym"] * 100) if math.isfinite(mp["sym"]) else "没有全核对称估计"
        if up > 0.75 * len(diffs):
            trend = "图里(回归估计)%d 对中有 %d 对往上斜,中位数 %+.0f%%;%s。也就是 M1 一侧整体偏热,而不是个别探头" % (
                len(diffs), up, mp["ratio"] * 100, sym_txt)
        elif down > 0.75 * len(diffs):
            trend = "图里(回归估计)%d 对中有 %d 对往下斜,中位数 %+.0f%%;%s。也就是 M0 一侧整体偏热,而不是个别探头" % (
                len(diffs), down, mp["ratio"] * 100, sym_txt)
        else:
            trend = "图里(回归估计)的线有上有下(%d 对往上、%d 对往下),两簇没有一致的高低;%s" % (up, down, sym_txt)
        sub = ("两个簇是同样的设计、镜像摆放。探头按键名顺序一一对应(两簇探头的高低起伏相关系数 r = %s),"
               "每条线连着两个簇里同一位置的探头。%s。") % (fmt(mp["corr"]), trend)
    else:
        sub = ("两个簇是同样的设计、镜像摆放,硅脂均匀时两列应该差不多高。探头之间对不上号"
               "(按键名配对的相关系数只有 %s),所以只比较中位数。") % fmt(mp["corr"])
    reps_txt = ";".join("第 %d 轮(单独加载:%s)%s" % (x["rep"], x["solo"], "%+.0f%%" % (x["ratio"] * 100) if math.isfinite(x["ratio"]) else "–")
                        for x in mp.get("per_rep", []))
    extra = '<p class="small">每轮的 M1/M0(回归):%s。只看全核负载的对称估计:%s。</p>' % (
        esc(reps_txt or "–"), esc("%+.0f%%" % (mp["sym"] * 100) if math.isfinite(mp["sym"]) else "–"))
    by_solo = {}
    for x in mp.get("per_rep", []):
        if math.isfinite(x["ratio"]) and x["solo"] in ("Super+M0", "Super+M1"):
            by_solo.setdefault(x["solo"], []).append(x["ratio"])
    if len(by_solo) == 2:
        a0, a1 = np.mean(by_solo["Super+M0"]), np.mean(by_solo["Super+M1"])
        if a0 - a1 > 0.08:  # the direction the explanation predicts: the cluster seen only in all-core loads comes out high
            extra += ('<p class="small">回归估计取决于这一轮哪个簇被单独加载过(单独加载 M0 的轮次 %+.0f%%、M1 的轮次 %+.0f%%):'
                      '只在全核负载里出现的那个簇会被算高。推测是全核时芯片更热、热阻略升高(硅的导热随温度下降),'
                      '多出来的部分都记到了那个簇头上。全核对称估计两边同温,不受这个影响,更可信;它保留了两簇之间约五分之一的互相加热,'
                      '所以数值比真实差异小一些。</p>') % (a0 * 100, a1 * 100)
        elif a1 - a0 > 0.08:
            extra += ('<p class="small">回归估计在不同轮次之间差得较多(单独加载 M0 的轮次 %+.0f%%、M1 的轮次 %+.0f%%),'
                      '原因不明;以全核对称估计为准。</p>') % (a0 * 100, a1 * 100)
    return '<figure class="panel"><figcaption>两个镜像的 M 簇<span class="sub">%s</span></figcaption>%s%s</figure>' % (esc(sub), P.svg(), extra)


def gpu_chart(res):
    parts = res["gpu_parts"]
    if not parts:
        return ""
    allv = [res["rows"][k]["r"] for p in parts for k in p["keys"] if math.isfinite(res["rows"][k]["r"])]
    if not allv:
        return ""
    hi = max(allv) * 1.12
    P = Plot(500, 280, 0.4, len(parts) + 0.6, 0, hi, mb=46)
    P.axes("", "每瓦温升(°C/W)", xticks=list(range(1, len(parts) + 1)), xfmt=lambda v: parts[int(v) - 1]["name"])
    for i, p in enumerate(parts):
        vals = sorted((res["rows"][k]["r"], k) for k in p["keys"] if math.isfinite(res["rows"][k]["r"]))
        x0 = P.X(i + 1)
        for j, (v, k) in enumerate(vals):
            jit = ((j * 7) % 11 - 5) * 3.2  # deterministic spread so dots don't sit on top of each other
            row = res["rows"][k]
            tip = "%s(%s):%.3f °C/W%s" % (k, p["name"], v, "" if not math.isfinite(row["sd"]) else " ± %.3f" % row["sd"])
            P.parts.append('<circle class="dot s1 small" cx="%.1f" cy="%.1f" r="4" tabindex="0" data-tip="%s"/>' % (x0 + jit, P.Y(v), esc(tip)))
        P.parts.append('<line class="medbar" x1="%.1f" x2="%.1f" y1="%.1f" y2="%.1f"/>' % (x0 - 26, x0 + 26, P.Y(p["r"]), P.Y(p["r"])))
        P.parts.append('<text class="vlab" x="%.1f" y="%.1f" text-anchor="start">%.3f</text>' % (x0 + 30, P.Y(p["r"]) + 4, p["r"]))
    strip = P.svg()
    pairs = {}
    for p in parts:
        if p.get("role"):
            pairs.setdefault(p["role"], []).append(p["letter"])
    pair_txt = ";".join("%s 是 %s" % ("·".join(v), k) for k, v in pairs.items())
    st = ["分区 %s 的共用读数和 %s 相差不超过 1/64 °C" % (p["letter"], p["standin"]) for p in parts if p.get("standin")]
    st_txt = ("(只加载 CPU 时,%s,所以配对用的「被 CPU 加热多少」其实是这些读数的)" % "、".join(st)) if st else ""
    nprobe = sum(len(p["keys"]) for p in parts)
    return ('<figure class="panel"><figcaption>GPU:%d 个分区<span class="sub">GPU 断电时每个分区只报一个共用读数,'
            '程序据此把 %d 个探头分成 %d 组,按键名顺序记作 A–D,%s。'
            '同一对的两个分区应该接近,两对之间也不该差太多。分区在 GPU 芯片上的具体位置测不出来(共用读数来自哪里不知道),'
            '所以这里不画位置图%s。分区内部的探头本来就差 2 倍左右(屏蔽掉的 GPU 核、缓存区域),只比较分区之间:'
            '横线 = 分区截尾均值(去掉两头各 20%%);探头一一对应的两个分区(按键名顺序,高低起伏相关系数 ≥ 0.7)'
            '逐个探头对比,对不上号的比截尾均值</span></figcaption><div>%s</div></figure>') % (
        len(parts), nprobe, len(parts),
        ("再按 CPU 负载把它们加热的多少配成两对(%s)" % pair_txt) if pair_txt else "这次没能按 CPU 负载把它们配成两对(见上面的检查)",
        st_txt, strip)


def tables(res):
    ev_rows = []
    for e in res["events"]:
        ev_rows.append("<tr><td>%d</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            e["rep"], esc(e["label"]), *[fmt(e["dp"][b], 1) for b in BLOCKS], fmt(e["tvd_max"], 1),
            "/".join(fmt(f, 0) for f in e["fan"]) or "–", "✓" if e["valid"] else "✗ " + esc(";".join(e["problems"]))))
    s_rows = []
    order = res["groups"]["super"] + res["groups"]["m0"] + res["groups"]["m1"] + res["groups"]["gpu"]
    for k in order:
        v = res["rows"][k]
        s_rows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            esc(k), esc(BLOCK_NAME[v["block"]]), fmt(v["r"], 3), fmt(v["sd"], 3),
            "–" if "dev" not in v else "%+.0f%%" % (v["dev"] * 100), fmt(v["tau"], 2), "⚠" if v.get("flag") else ""))
    al = "、".join("%s = %s" % (a, b) for a, b in sorted(res["alias"].items()) if a.startswith(("Tp", "Tm", "Tg")))
    return """
<details><summary>每次加载(功耗变化 ΔP 与有效性)</summary>
<table><thead><tr><th>轮</th><th>负载</th><th>ΔP Super</th><th>ΔP M0</th><th>ΔP M1</th><th>ΔP GPU</th><th>TVD 最高</th><th>风扇 rpm</th><th>有效</th></tr></thead>
<tbody>%s</tbody></table></details>
<details><summary>每个探头(自身模块的每瓦温升 R、轮间标准差、偏离、冷却时间常数 τ)</summary>
<p class="small">R 单位 °C/W(自身模块的每瓦温升);偏离只对 Super 探头计算,相对各核同位置探头的中位数。读数相同的重复键已去掉:%s</p>
<table><thead><tr><th>键</th><th>模块</th><th>R</th><th>标准差</th><th>偏离</th><th>τ (s)</th><th></th></tr></thead>
<tbody>%s</tbody></table></details>""" % ("".join(ev_rows), esc(al or "无"), "".join(s_rows))


def layout_section(res):
    L = res.get("layout")
    if not L:
        return ""
    C = L["C"]
    name = {"S": "Super", "M0": "M0", "M1": "M1", "G": "GPU"}
    srcs = [b for b in ("S", "M0", "M1", "G") if b in C["S"]]

    def cell(g, b):
        v = C[g].get(b, float("nan"))
        if g == "S" and b == "G":
            return "–"  # the GPU phase adds ~2 W of non-core power to the Super channel; not separable
        txt = fmt(v, 3) if math.isfinite(v) else "–"
        return "<b>%s</b>" % txt if g == b else txt
    rows = "".join("<tr><td>%s</td>%s</tr>" % (GROUP_NAME[{"S": "super", "M0": "m0", "M1": "m1"}[g]],
                                               "".join("<td>%s</td>" % cell(g, b) for b in srcs)) for g in ("S", "M0", "M1"))
    order = " – ".join(name[x] for x in L["order"])
    if L["clear"]:
        verdict = ("三个簇排成一行:<b>%s</b>,%s 在中间(两端的 %s 和 %s 几乎不互相加热)。温度分不出左右,镜像过来的排法同样成立。" %
                   (order, name[L["order"][1]], name[L["order"][0]], name[L["order"][2]]))
    else:
        verdict = "三个簇之间互相加热的差别不够明显(或者几轮之间对不上),推断不出排列。"
    g_note = ""
    if "G" in C["M0"]:
        g_note = "GPU 加载时 M0、M1 每瓦 GPU 功耗各被加热 %s、%s °C。" % (fmt(C["M0"]["G"], 3), fmt(C["M1"]["G"], 3))
    if math.isfinite(L.get("gpu_corr", float("nan"))):
        if L["gpu_corr"] >= 0.4:
            g_note += ("两个 M 簇里被 GPU 加热最多的是同一批位置的探头(按键名对应,相关系数 %s);两个簇又是镜像摆放,"
                       "所以 GPU 芯片在这一排的一条长边外,而不是在一端。" % fmt(L["gpu_corr"], 2))
        else:
            g_note += "两个 M 簇里被 GPU 加热的高低分布对不上(按键名对应,相关系数 %s)。" % fmt(L["gpu_corr"], 2)
        g_note += "M1 比 M0 多出来的每瓦温升:朝着另一个 M 簇的那一半探头中位数 %+.0f%%,另一半 %+.0f%%。" % (
            L["ex_facing"] * 100, L["ex_rest"] * 100)
    s_note = ("Super 那一行的 GPU 一格空着:GPU 阶段 Super 簇的功耗通道会多出约 2 W 非核心功耗,回归分不干净。"
              if "G" in srcs else "")
    return """<h2>从温度推断的布局</h2>
<p class="small">一块发热时,旁边的块也会被加热,离得越近热得越多。表里是快速降温中「被别的块加热」的部分,按每瓦算
(°C/W,每组探头的截尾均值;粗体是自己加热自己)。这一节只是描述,不参与判定。</p>
<table><thead><tr><th>探头 ↓ · 热源 →</th>%s</tr></thead><tbody>%s</tbody></table>
<p class="small">%s%s %s</p>""" % (
        "".join("<th>%s</th>" % name[b] for b in srcs), rows, verdict, g_note, s_note)


def compare_section(res, d):
    root = os.path.dirname(os.path.abspath(d))
    prev = []
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name, "summary.json")
        if name == res["run"] or "smoke" in name or not os.path.exists(p):
            continue
        try:
            s = json.load(open(p))
        except Exception:
            continue
        # Only finished runs with a verdict are a baseline (not smoke runs, aborted runs or test stubs).
        if s.get("run", "") < res["run"] and s.get("verdict") in ("均匀", "可疑") and \
                sum(v is not None for v in s.get("groups", {}).values()) >= 2:
            prev.append(s)
    if not prev:
        return ""
    s = prev[-1]
    cur = summary(res)

    def cell(key):
        a, b = s["groups"].get(key), cur["groups"].get(key)
        if a is None or b is None:
            return "–", "–", "–"
        return fmt(a, 3), fmt(b, 3), "%+.0f%%" % ((b / a - 1) * 100) if a else "–"
    rows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (GROUP_NAME[g], *cell(g)) for g in ("super", "m0", "m1", "gpu"))
    return """<h2>和上一次对比(%s,结论:%s)</h2>
<p class="small">各组每瓦温升的中位数。换过硅脂或清过灰之后,降低 = 散热变好。</p>
<table><thead><tr><th>组</th><th>上次</th><th>这次</th><th>变化</th></tr></thead><tbody>%s</tbody></table>""" % (
        esc(s["run"]), esc(s["verdict"]), rows)


def reference_section(res, d):
    """Reference runs shipped in <repo>/data/ from the same Mac model and GPU core count. One machine is not
    a population, so this lists numbers and draws no conclusion."""
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    m = res["meta"]
    if not os.path.isdir(root):
        return ""
    refs = []
    for name in sorted(os.listdir(root)):
        dd = os.path.join(root, name)
        if os.path.realpath(dd) == os.path.realpath(d):
            continue
        try:
            meta = json.load(open(os.path.join(dd, "meta.json")))
            s = json.load(open(os.path.join(dd, "summary.json")))
        except Exception:
            continue
        if meta.get("model") != m.get("model") or s.get("verdict") not in ("均匀", "可疑"):
            continue
        cores_a, cores_b = meta.get("gpu", {}).get("cores"), m.get("gpu", {}).get("cores")
        if cores_a and cores_b and cores_a != cores_b:
            continue
        refs.append((name, meta, s))
    if not refs:
        return ""
    cur = summary(res)
    out = []
    for name, meta, s in refs:
        def cell(key):
            a, b = s["groups"].get(key), cur["groups"].get(key)
            if a is None or b is None:
                return "–", "–", "–"
            return fmt(a, 3), fmt(b, 3), "%+.0f%%" % ((b / a - 1) * 100) if a else "–"
        rows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (GROUP_NAME[g], *cell(g))
                       for g in ("super", "m0", "m1", "gpu"))
        out.append("""<h2>和参考机对比(data/%s · %s · %s)</h2>
<p class="small">各组每瓦温升的中位数,参考机是作者的一台同型号 Mac(风扇:%s)。参考机只有一台,同型号的机器之间本来会差多少还不知道,
所以这里只列数字、不下结论;所有组都比参考机高出很多时,才值得怀疑整层硅脂(太厚、干了)或散热器没压好。</p>
<table><thead><tr><th>组</th><th>参考机</th><th>这台</th><th>差别</th></tr></thead><tbody>%s</tbody></table>""" % (
            esc(name), esc(meta.get("model", "")), esc(meta.get("chip") or meta.get("gpu", {}).get("name", "")),
            esc(meta.get("fan", {}).get("note", "")), rows))
    return "".join(out)


def summary(res):
    g = {}
    for name, ks in res["groups"].items():
        vals = [res["rows"][k]["r"] for k in ks if math.isfinite(res["rows"][k]["r"])]
        g[name] = float(np.median(vals)) if vals else None
    return dict(run=res["run"], verdict=res["verdict"], why=res["why"], flags=res["flags"], notes=res["notes"],
                groups=g, noise=res["noise"], checks=res["checks"],
                m_asym=res["m_pairs"]["ratio"] if res["m_pairs"] else None,
                sensors={k: {"block": v["block"], "r": v["r"], "sd": v["sd"], "tau": v["tau"]} for k, v in res["rows"].items()},
                gpu_parts={p["name"]: p["r"] for p in res["gpu_parts"]},
                rules=dict(drop_s=DROP_S, super_hi=SUPER_HI, m_asym=M_ASYM, gpu_lr=GPU_LR, gpu_nf=GPU_NF, k_sigma=K_SIGMA,
                           noise_max=NOISE_MAX))


CSS = """
:root{color-scheme:light dark}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.6 system-ui,-apple-system,"PingFang SC",sans-serif}
.viz-root{--page:#f9f9f9;--surface:#fff;--ink:#191919;--ink2:#666;--grid:#e7e7e7;--axis:#c2c2c2;--ring:rgba(11,11,11,.10);
 --s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--crit:#dc3c3d;--good:#0aac23;--warn:#fbb315}
@media (prefers-color-scheme:dark){.viz-root{--page:#0b0b0b;--surface:#181818;--ink:#efefef;--ink2:#9c9c9c;--grid:#303030;
 --axis:#474747;--ring:rgba(255,255,255,.10);--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05}}
.wrap{max-width:860px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:34px 0 10px}
.small,.sub{color:var(--ink2);font-size:13px}.sub{display:block;font-weight:400;margin-top:2px}
.plain{background:var(--surface);border:1px solid var(--ring);border-radius:12px;padding:14px 18px;margin:18px 0}
.plain p{margin:6px 0}
.hero{display:flex;gap:14px;align-items:center;margin:18px 0}
.badge{font-size:30px;font-weight:650;padding:6px 18px;border-radius:10px;background:var(--surface);border:1px solid var(--ring)}
.badge i{font-style:normal;margin-right:8px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px}
.tile{background:var(--surface);border:1px solid var(--ring);border-radius:10px;padding:10px 14px}
.tile .lab{color:var(--ink2);font-size:13px}.tile .val{font-size:18px;font-weight:600}
.tile .lim{color:var(--ink2);font-size:12px}
.panel{background:var(--surface);border:1px solid var(--ring);border-radius:12px;margin:14px 0;padding:12px 14px 6px}
figcaption{font-weight:600}
.legend{display:flex;flex-wrap:wrap;gap:4px 16px;margin:6px 0 2px;color:var(--ink2);font-size:13px}
.key{display:inline-flex;align-items:center;gap:6px}
.lk{display:inline-block;width:16px;height:2px;border-radius:1px}.dk{display:inline-block;width:9px;height:9px;border-radius:50%}
.lk.s1,.dk.s1{background:var(--s1)}.lk.s2,.dk.s2{background:var(--s2)}.lk.s3,.dk.s3{background:var(--s3)}.lk.s4,.dk.s4{background:var(--s4)}
.chart{display:block;overflow:visible}
.chart text{fill:var(--ink2);font-size:11px}.chart .atitle{font-size:12px}
.grid{stroke:var(--grid);stroke-width:1}.axis{stroke:var(--axis);stroke-width:1}
.ref{stroke:var(--axis);stroke-width:1}.ref2{stroke:var(--grid);stroke-width:1.5}
.loadband{fill:var(--ink);opacity:.035}
.line{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.band{stroke:none;opacity:.12}
.line.s1{stroke:var(--s1)}.line.s2{stroke:var(--s2)}.line.s3{stroke:var(--s3)}.line.s4{stroke:var(--s4)}
.band.s1{fill:var(--s1)}.band.s2{fill:var(--s2)}.band.s3{fill:var(--s3)}.band.s4{fill:var(--s4)}
.dot{stroke:var(--surface);stroke-width:2;cursor:default}.dot:focus{outline:none;stroke:var(--ink)}
.dot.s1{fill:var(--s1)}.dot.s2{fill:var(--s2)}.dot.s3{fill:var(--s3)}.dot.flagged{fill:var(--crit)}
.err{stroke:var(--axis);stroke-width:1.5}
.medbar{stroke:var(--ink);stroke-width:2;stroke-linecap:round}.pair{stroke:var(--ink2);stroke-width:1;opacity:.35}.chart .vlab{fill:var(--ink);font-size:11px}
.gpuwrap{display:grid;grid-template-columns:1.6fr 1fr;gap:10px;align-items:center}
@media (max-width:700px){.gpuwrap{grid-template-columns:1fr}}
.die{fill:none;stroke:var(--axis);stroke-width:1}.chart .dietxt{fill:var(--ink2);font-size:12px}.chart .dietitle{fill:var(--ink2);font-size:11px}
.chart .celltxt{fill:#fff;font-size:12px}.chart .celltxt.dark{fill:#0b0b0b}.chart .celltxt.big{font-size:16px;font-weight:650}
.chart .flagtxt{fill:var(--ink);font-size:11px;font-weight:600}
.xh{stroke:var(--ink2);stroke-width:1}
#tip{position:fixed;pointer-events:none;background:var(--surface);color:var(--ink);border:1px solid var(--ring);border-radius:8px;
 padding:6px 10px;font-size:13px;box-shadow:0 4px 14px rgba(0,0,0,.18);display:none;max-width:340px;z-index:9}
#tip b{font-weight:650}#tip .row{display:flex;gap:8px;align-items:center}
table{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:4px 8px;border-bottom:1px solid var(--grid)}th{color:var(--ink2);font-weight:500}
details{background:var(--surface);border:1px solid var(--ring);border-radius:10px;padding:8px 14px;margin:10px 0}
summary{cursor:pointer;font-weight:600}
ul{padding-left:20px}li{margin:4px 0}
.row2{display:grid;grid-template-columns:1fr;gap:0}
"""

JS = r"""
const tip=document.getElementById('tip');
function show(html,x,y){tip.replaceChildren();tip.append(html);tip.style.display='block';
 const r=tip.getBoundingClientRect();tip.style.left=Math.min(x+14,innerWidth-r.width-8)+'px';tip.style.top=Math.max(8,y-r.height-10)+'px';}
function hide(){tip.style.display='none';}
document.querySelectorAll('[data-tip]').forEach(el=>{
 const f=e=>{const d=document.createElement('div');d.textContent=el.dataset.tip;const b=el.getBoundingClientRect();
  show(d,e.clientX??b.right,e.clientY??b.top);};
 el.addEventListener('pointermove',f);el.addEventListener('focus',f);el.addEventListener('pointerleave',hide);el.addEventListener('blur',hide);});
document.querySelectorAll('.lc').forEach(box=>{
 const m=JSON.parse(box.dataset.chart),svg=box.querySelector('svg'),ns='http://www.w3.org/2000/svg';
 const xh=document.createElementNS(ns,'line');xh.setAttribute('class','xh');xh.setAttribute('y1',m.top);xh.setAttribute('y2',m.bottom);
 xh.style.display='none';svg.appendChild(xh);
 svg.addEventListener('pointermove',e=>{const pt=svg.createSVGPoint();pt.x=e.clientX;pt.y=e.clientY;
  const p=pt.matrixTransform(svg.getScreenCTM().inverse());const n=m.x.length-1;
  let i=Math.round((p.x-m.x0)/(m.x1-m.x0)*(m.x[n]-m.x[0])+m.x[0]-m.x[0]);i=Math.max(0,Math.min(n,i));
  const X=m.x0+(m.x[i]-m.x[0])/(m.x[n]-m.x[0])*(m.x1-m.x0);xh.setAttribute('x1',X);xh.setAttribute('x2',X);xh.style.display='';
  const d=document.createElement('div');const h=document.createElement('div');h.textContent='t = '+m.x[i]+' s';h.className='small';d.append(h);
  m.series.forEach(s=>{const r=document.createElement('div');r.className='row';const k=document.createElement('i');k.className='lk '+s.cls;
   const v=document.createElement('b');v.textContent=s.y[i].toFixed(1)+' '+m.unit;const nm=document.createElement('span');nm.className='small';
   nm.textContent=s.name;r.append(k,v,nm);d.append(r);});show(d,e.clientX,e.clientY);});
 svg.addEventListener('pointerleave',()=>{xh.style.display='none';hide();});});
"""


def render(res, R, d):
    m = res["meta"]
    ev = res["events"]
    icon = {"均匀": "✓", "可疑": "⚠", "无法判断": "?"}[res["verdict"]]
    # Plain-language summary (three sentences, no jargon).
    canon = ["Super", "Super+M0", "Super+M1", "全部 CPU", "GPU"]
    kinds = sorted({e["label"] for e in ev if e["valid"]}, key=lambda k: canon.index(k) if k in canon else 9)
    count = {k: sum(1 for e in ev if e["valid"] and e["label"] == k) for k in kinds}
    s1 = "分别只加载 %s,每次加载 %d 秒,分析了 %d 个片上温度探头。" % (
        "、".join("%s(%d 次)" % (k, count[k]) for k in kinds), m["options"]["load"],
        sum(len(v) for v in res["groups"].values()))
    ran = []
    for c in res["checks"]:
        if c["ok"] is None:
            continue
        lab = "Super 核的同位置探头" if c["name"].startswith("Super") else "两个镜像的 M 簇" if c["name"].startswith("M0") else "GPU 的分区"
        if lab not in ran:
            ran.append(lab)
    if res["verdict"] == "均匀":
        s2 = "做了的几项比较(%s)都没有超出阈值,没看到「某一块没涂到」的迹象。" % "、".join(ran)
    elif res["verdict"] == "可疑":
        s2 = "发现了超出阈值的差异:" + res["why"] + "。这可能是硅脂没盖到那块区域,也可能是芯片布局本身造成的,建议换个时间再跑一次确认。"
    else:
        s2 = "这次的数据下不了结论:" + res["why"] + "。"
    s3 = "注意:这个测试只能发现「局部」不均匀;硅脂整体太厚、太薄或干了它测不出来,而且芯片上盖着金属顶盖,轻微的不均匀会被摊平。"
    tiles = "".join('<div class="tile"><div class="lab">%s</div><div class="val">%s</div><div class="lim">阈值 %s · %s</div></div>' % (
        esc(c["name"]), esc(c["value"]), esc(c["limit"] or "–"),
        "通过" if c["ok"] else ("超出" if c["ok"] is False else "未检查")) for c in res["checks"])
    notes = "".join("<li>%s</li>" % esc(n) for n in res["notes"] + ["轮间相对波动中位数 %s" % ("%.1f%%" % (res["noise"] * 100) if math.isfinite(res["noise"]) else "–(只有 1 轮)")])
    # Curves by event kind.
    groups = res["groups"]
    by_kind = {}
    for e in ev:
        if e["valid"]:
            by_kind.setdefault(e["label"], []).append(e)
    order = ["Super", "Super+M0", "Super+M1", "全部 CPU", "GPU"]
    panels = "".join(curve_panel(k, by_kind[k], groups, res["keys"]) for k in sorted(by_kind, key=lambda k: order.index(k) if k in order else 9))
    taus = "、".join("%s %s s" % (GROUP_NAME[g], fmt(v, 2)) for g, v in res["taus"].items() if math.isfinite(v))
    cool = m["options"]["cool"]
    parts_b = []
    for g, lab in (("super", "Super"), ("m0", "M 簇"), ("gpu", "GPU")):
        tau = res["taus"].get(g, float("nan"))
        b = tail_bias(tau, cool) if cool >= 12 else float("nan")
        if math.isfinite(b):
            parts_b.append("%s τ≈%.2f s 偏小约 %.1f%%" % (lab, tau, b * 100))
    if cool < 12:
        bias_text = "这次冷却不到 12 秒,没用外推法(见上一条),每瓦温升里还混着散热器的慢降温,只能用来确认程序能跑。"
    elif parts_b:
        bias_text = ("外推法假设冷却第 7 秒后快速成分已经衰减完。按测得的冷却时间常数,每瓦温升因此整体偏小:%s;"
                     "同一类探头之间的比较几乎不受影响(分区之间时间常数不同,差别不到 1 个百分点)。" % "、".join(parts_b))
    else:
        bias_text = "外推法假设冷却第 7 秒后快速成分已经衰减完;同一类探头之间的比较几乎不受这个假设影响。"
    drop_text = ("「快速降温」= 停负载那一刻的温度 − 冷却第 7–%d 秒拟合直线外推回停负载时刻的值,这样散热器整体的慢降温和上一轮残留的漂移都被扣掉。" % cool
                 if cool >= 12 else
                 "这次冷却只记录了 %d 秒(不到 12 秒),「快速降温」用的是停后 %d 秒的降温减去加载前的基线漂移,散热器的慢降温扣得不干净。" % (cool, DROP_S))
    body = """
<div class="wrap">
<h1>硅脂均匀度测试 · %s</h1>
<div class="small">%s · %s · %s · 风扇:%s · 运行 %s</div>
<div class="hero"><div class="badge"><i>%s</i>%s</div><div>%s</div></div>
<div class="plain"><p>%s</p><p>%s</p><p>%s</p></div>
<div class="tiles">%s</div>
<ul class="small">%s</ul>
<h2>升温和降温曲线</h2>
<p class="small">每次都在 SMC 的 1 秒刷新节拍上开始和停止加载。读数对阶跃呈约 1.3 秒的一阶响应,所以前 2–3 秒是斜着上去的;
停下后几秒内快速掉下来的那部分(芯片 → 顶盖 → 硅脂 → 散热器这段)就是判定用的量,散热器整体的慢降温被扣掉了。冷却时间常数中位数:%s。</p>
%s
<h2>本该一致的探头之间比一比</h2>
<p class="small">纵轴是「每瓦温升」:停负载后的快速降温,对 Super / M0 / M1 / GPU 各自的功耗变化做线性回归得到的 °C/W。
同一块区域硅脂差,这里的数会变大。</p>
%s%s%s
%s
<h2>方法和局限</h2>
<ul class="small">
<li>负载:CPU 用每核 16 路 NEON FMA + 整数链的忙循环(user-initiated QoS;线程数等于 Super 簇核数时只落 Super 簇,再加一个 M 簇的核数时落 Super + 某一个 M 簇,等于全部核数时全核);GPU 用 Metal 的纯 FMA 计算内核,几乎不碰显存。</li>
<li>M0/M1 用两种方法估计:所有负载一起做回归;以及只看全核负载(两簇同时、同功率)的对称比较。只有两种都超出阈值、方向一致才算异常——冒烟测试里发现回归估计会偏向「只在全核负载里被单独测到」的那个簇。</li>
<li>%s</li>
<li>功耗来自 IOReport 的能耗计数器(PCPU / MCPU0 / MCPU1 / GPU Energy + AFR0):加载期间每秒功耗的中位数,减去加载前和冷却后段的中位数。</li>
<li>判定规则在跑完整测试之前写死:Super 同位置探头 +%d%%、M0/M1 相差 %d%%(两种估计都超)、GPU 同一对的两个分区相差 %d%%、GPU 两对分区之间相差 %d%%,并且都要超过 %g 倍轮间标准误。阈值是经验值,不是厂家标准。冒烟测试(每次 6 秒、各 1 轮)之后改过三处:GPU 从单个探头改成按分区比、M0/M1 加了对称估计、降温改成外推法。看过 2026-12-08 第一次完整测试的数据后,又改了四处数据处理(漏掉的 GPU 探头、抗后台突发的拟合、折刀误差、GPU 分区改用逐个探头对比或截尾均值),判定阈值没动,那次改前改后的结论都是「均匀」;关键数字与一次不看本程序代码的独立重算相差 1–3 个百分点。细节在 analyze.py 开头。</li>
<li>GPU 断电时每个分区的探头只报一个共用值,所以 GPU 加载前后程序会跑一个很轻的保活内核让 GPU 保持通电;分区内部探头本来就差很多,只在分区之间比较。</li>
<li>M5 Pro / M5 Max 是 CPU、GPU 两颗芯片并排封在一个金属顶盖下(Mac Studio 的拆机照片:ChargerLAB);拆机能碰到的是顶盖和散热器之间那层硅脂。顶盖会横向导热,所以这层硅脂的局部空洞反映到片上探头时已经被摊平,只有比较明显的缺陷才看得出来。</li>
<li>「整体」偏热偏冷单靠一台机器判断不了。同型号的机器会和仓库里 data/ 下的参考机列在一起对比(只列数字);把这次的 summary.json 留作基线,以后换硅脂、清灰之后再跑一次,报告会自动和上一次对比。</li>
<li>SMC 每秒只刷新一次,秒级以下的瞬态看不到;Super 探头三个一组对应一个核是根据数据和公开资料推断的。</li>
<li>%s</li>
</ul>
%s
</div><div id="tip" role="tooltip"></div>""" % (
        esc(res["run"]), esc(m.get("chip") or m.get("gpu", {}).get("name", "")), esc(m.get("model", "")), esc(m.get("os", "")),
        esc(m.get("fan", {}).get("note", "")),
        "%.0f 分钟" % (m.get("duration_s", 0) / 60), icon, esc(res["verdict"]), esc(res["why"]),
        esc(s1), esc(s2), esc(s3), tiles, notes, esc(taus or "–"), panels,
        super_chart(res), m_chart(res), gpu_chart(res),
        (layout_section(res) + compare_section(res, d) + reference_section(res, d)) if res["verdict"] != "无法判断" else "",
        esc(drop_text), SUPER_HI * 100, M_ASYM * 100, GPU_LR * 100, GPU_NF * 100, K_SIGMA, esc(bias_text), tables(res))
    return '<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">' \
           '<title>硅脂均匀度测试 %s</title><style>%s</style></head><body class="viz-root">%s<script>%s</script></body></html>' % (
               esc(res["run"]), CSS, body, JS)


def finite(x):
    """NaN/inf -> None, so summary.json stays strict JSON."""
    if isinstance(x, dict):
        return {k: finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [finite(v) for v in x]
    if isinstance(x, (float, np.floating)):
        return float(x) if math.isfinite(x) else None
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    return x


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print(__doc__)
        sys.exit(2)
    d = args[0]
    res, R = analyse(d)
    summ = json.dumps(finite(summary(res)), ensure_ascii=False, indent=1, allow_nan=False, default=lambda x: None)
    page = render(res, R, d)  # build everything first, so an error cannot leave an empty report behind
    path = os.path.join(d, "report.html")
    for name, text in (("summary.json", summ), ("report.html", page)):
        tmp = os.path.join(d, "." + name + ".tmp")
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, os.path.join(d, name))
    print("\n结论:%s —— %s" % (res["verdict"], res["why"]))
    for c in res["checks"]:
        print("  · %s:%s(阈值 %s)%s" % (c["name"], c["value"], c["limit"] or "–", "" if c["ok"] is None else (" 通过" if c["ok"] else " 超出")))
    for n in res["notes"]:
        print("  · " + n)
    print("报告:%s" % os.path.abspath(path))
    if "--no-open" not in sys.argv:
        subprocess.run(["open", "-a", "Safari", path])


if __name__ == "__main__":
    main()
