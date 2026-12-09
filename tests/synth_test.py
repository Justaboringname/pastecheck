#!/usr/bin/env python3
"""Known-answer test for analyze.py: builds a fake run with a linear thermal model and checks that the
analysis recovers the per-watt rises it was built with.

Model per sensor s:  T_s(t) = 30 + Σ_b R_sb · lag(P_b)(t) + H(t) + noise, quantised to 1/64 °C
  lag   = first-order response, τ = 1.3 s (what the SMC readings look like)
  H(t)  = shared heatsink, τ = 120 s, 0.15 °C/W of total power (carries heat from one phase into the next)
GPU probes report one shared value per partition while the GPU is off (as the real SMC does).

  python3 tests/synth_test.py      → prints recovered vs. true values, exits 1 on failure
"""
import json
import math
import os
import shutil
import sys
import tempfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import analyze  # noqa: E402

KEYS_S = ["Tp0%s" % c for c in "048CGKORUXadgjmpuy"]
KEYS_M0 = ["Tm0%s" % c for c in "048CGKORUXadgjmpu"] + ["Tm1E", "Tm1I"]
KEYS_M1 = ["Tm1%s" % c for c in "MQUYcgkosx"] + ["Tm2%s" % c for c in "159DHLPjn"]
KEYS_G = ["Tg%02d" % i for i in range(84)]
PARTS = [KEYS_G[0:24], KEYS_G[24:44], KEYS_G[44:64], KEYS_G[64:84]]


def build(m1_scale, gpu_far_scale, seed=1, super_probe=None, part=None, coup=None, reps=3, bad=()):
    """super_probe = (index into KEYS_S, factor on its Super rise); part = (partition index, factor on its GPU rise);
    coup = per-partition CPU couplings; reps = number of rounds; bad = phases whose loads are marked misplaced."""
    rng = np.random.default_rng(seed)
    keys = KEYS_S + KEYS_M0 + KEYS_M1 + KEYS_G
    R = {}
    for i, k in enumerate(KEYS_S):
        R[k] = dict(S=0.95 + 0.25 * (i % 3) / 2 + rng.normal(0, 0.04), M0=0.12, M1=0.05, G=0.03)
    for i, k in enumerate(KEYS_M0):
        base = 1.0 + 0.2 * math.sin(i) + rng.normal(0, 0.02)
        R[k] = dict(S=0.20, M0=base, M1=0.22, G=0.03)
        R[KEYS_M1[i]] = dict(S=0.06, M0=0.22, M1=base * m1_scale, G=0.03)
    # GPU partitions: near-left, near-right (coupled to S/M0 vs M1), far-left, far-right.
    coup = coup or [dict(S=0.12, M0=0.10, M1=0.03), dict(S=0.02, M0=0.03, M1=0.06),
                     dict(S=0.012, M0=0.03, M1=0.003), dict(S=0.002, M0=0.01, M1=0.03)]
    # Every partition gets the same spread of per-watt values (shuffled), so the partition medians are
    # equal by construction and the only near/far difference is gpu_far_scale.
    for p, ks in enumerate(PARTS):
        vals = rng.permutation(np.linspace(0.08, 0.20, len(ks)))
        for k, g in zip(ks, vals):
            R[k] = dict(G=g * (gpu_far_scale if p >= 2 else 1.0) * (part[1] if part and part[0] == p else 1.0), **coup[p])
    if super_probe:
        R[KEYS_S[super_probe[0]]]["S"] *= super_probe[1]
    # Timeline like the real program: S6, S6M (M0 then M1 then M0), ALL, GPU; settle 20 s, base 6, load 15, cool 15.
    P = {"S": 32.0, "M": 17.0, "G": 50.0}
    plan = []
    for rep, solo in ((1, "M0"), (2, "M1"), (3, "M0"))[:reps]:
        plan += [(rep, "S6", {"S": P["S"]}), (rep, "S6M", {"S": P["S"], solo: P["M"]}),
                 (rep, "ALL", {"S": P["S"] * 0.93, "M0": P["M"] * 0.9, "M1": P["M"] * 0.9}), (rep, "GPU", {"S": 2.4, "G": P["G"]})]
    seq, events, t = [], [], 0
    for rep, name, pw in plan:
        t += 20 + 6
        k0 = t
        events.append(dict(phase=name, rep=rep, k0=k0, k1=k0 + 15, placement_ok=name not in bad))
        seq.append((k0, k0 + 15, pw, name == "GPU"))
        t = k0 + 15 + 15
    n = t + 10
    dt = 0.05
    steps = int(n / dt)
    tt = np.arange(steps) * dt
    blocks = ["S", "M0", "M1", "G"]
    Pt = {b: np.full(steps, 0.3) for b in blocks}
    gpu_on = np.zeros(steps, bool)
    for k0, k1, pw, gpu in seq:
        on = (tt >= k0 + 0.003) & (tt < k1 + 0.003)
        for b, w in pw.items():
            Pt[b][on] = w
        if gpu:
            gpu_on |= (tt >= k0 - 14) & (tt < k1 + 15)  # keep-alive window
    a1 = math.exp(-dt / 1.3)
    a2 = math.exp(-dt / 120.0)
    lag = {b: np.zeros(steps) for b in blocks}
    H = np.zeros(steps)
    for i in range(1, steps):
        for b in blocks:
            lag[b][i] = a1 * lag[b][i - 1] + (1 - a1) * Pt[b][i]
        H[i] = a2 * H[i - 1] + (1 - a2) * 0.15 * sum(Pt[b][i] for b in blocks)
    ticks = np.arange(n)
    idx = (ticks / dt).astype(int)
    T = np.zeros((n, len(keys)))
    for j, k in enumerate(keys):
        T[:, j] = 30 + sum(R[k][b] * lag[b][idx] for b in blocks) + H[idx] + rng.normal(0, 0.02, n)
    T = np.round(T * 64) / 64
    for ks in PARTS:  # GPU off → one shared value per partition
        cols = [keys.index(k) for k in ks]
        off = ~gpu_on[idx]
        T[np.ix_(off, cols)] = np.round(T[np.ix_(off, cols)].mean(1, keepdims=True) * 64) / 64
    # Energy counters (J) with batch stamps ~1.07 s behind, GPU live.
    E = {b: np.cumsum(Pt[b]) * dt for b in blocks}
    return keys, T, events, E, idx, dt, R


def write_run(d, keys, T, events, E, idx, dt, meta_extra=None):
    names = {"S": "PCPU", "M0": "MCPU0", "M1": "MCPU1", "G": "GPU Energy"}
    with open(os.path.join(d, "frames.csv"), "w") as f:
        f.write("idx,t,t_read,phase,rep,seg," + ",".join(keys) + "," + ",".join("E:" + names[b] for b in names) + "," +
                ",".join("ES:" + names[b] for b in names) + "\n")
        for i in range(len(T)):
            row = [str(i), "%.4f" % i, "%.4f" % (i + 0.65), "x", "0", "x"] + ["%.4f" % v for v in T[i]]
            stamps = []
            for b in names:
                s = i + 0.65 if b == "G" else math.floor((i + 0.65 - 0.2) / 1.07) * 1.07 + 0.2
                stamps.append(s)
                row.append("%.5f" % E[b][min(len(E[b]) - 1, int(s / dt))])
            row += ["%.4f" % s for s in stamps]
            f.write(",".join(row) + "\n")
    json.dump([dict(key=k, group="A", initial=30.0, changes_in_3s=3) for k in keys], open(os.path.join(d, "sensors.json"), "w"))
    meta = dict(options=dict(load=15, cool=15, base=6), events=events, model="synthetic", os="", duration_s=0, fan={})
    meta.update(meta_extra or {})
    json.dump(meta, open(os.path.join(d, "meta.json"), "w"))


def check(m1_scale, gpu_far_scale, meta_extra=None, **kw):
    keys, T, events, E, idx, dt, R = build(m1_scale, gpu_far_scale, **kw)
    d = tempfile.mkdtemp(prefix="pastecheck-synth-")
    try:
        write_run(d, keys, T, events, E, idx, dt, meta_extra)
        res, Rrun = analyze.analyse(d)
        # The report and summary must render for every case (a rendering bug would otherwise only show up
        # after a real 14-minute run), and summary.json must be strict JSON.
        html_ = analyze.render(res, Rrun, d)
        assert html_.startswith("<!DOCTYPE html>") and "</html>" in html_
        json.dumps(analyze.finite(analyze.summary(res)), allow_nan=False)
        out = {c["name"]: c["value"] for c in res["checks"]}
        mp = res["m_pairs"]
        got_m = mp["ratio"] if mp else float("nan")
        got_sym = mp["sym"] if mp else float("nan")
        # "GPU 两对分区之间(C·D 对比 A·B)": the pair the CPU heats less vs the pair it heats more
        nf = next((c["value"] for c in res["checks"] if c["name"].startswith("GPU 两对分区之间")), "")
        got_nf = float(nf.split("%")[0]) / 100 if nf else float("nan")
        # true per-watt rise of the M probes is R[M0/M1] + the common heatsink share (identical for both)
        print("M1/M0 设定 %+.0f%%:回归 %+.1f%%,全核对称 %+.1f%%;GPU 远/近设定 %+.0f%%:%s;%s结论 %s" % (
            (m1_scale - 1) * 100, got_m * 100, got_sym * 100, (gpu_far_scale - 1) * 100,
            nf or "–", ("%s;" % kw) if kw else "", res["verdict"]))
        return got_m, got_sym, res, got_nf
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    ok = True
    m, s, res, nf = check(1.0, 1.0)
    ok &= abs(m) < 0.04 and abs(s) < 0.04 and res["verdict"] == "均匀" and abs(nf) < 0.04
    m, s, res, nf = check(1.15, 1.0)
    ok &= abs(m - 0.15) < 0.04 and s > 0.08
    m, s, res, nf = check(1.25, 1.0)
    ok &= res["verdict"] == "可疑"
    m, s, res, nf = check(1.0, 1.4)   # the far GPU pair 40 % warmer per watt → must be flagged
    ok &= abs(nf - 0.40) < 0.05 and res["verdict"] == "可疑"
    m, s, res, nf = check(1.0, 0.8)
    ok &= abs(nf + 0.20) < 0.05 and res["verdict"] == "均匀"
    m, s, res, nf = check(1.0, 1.0, super_probe=(5, 1.35))   # one Super probe (core 2, probe 3) 35 % hotter
    ok &= res["verdict"] == "可疑" and any("Super" in f for f in res["flags"])
    m, s, res, nf = check(1.0, 1.0, part=(0, 1.25))          # one GPU partition 25 % hotter per watt
    ok &= res["verdict"] == "可疑" and any("分区" in f for f in res["flags"])
    lay = res.get("layout") or {}
    ok &= lay.get("order") in (["S", "M0", "M1"], ["M1", "M0", "S"]) and lay.get("clear") is True
    # A full meta (CPU map, completion flag): the Super probe count matches 3 x 6 Super CPUs, verdict as usual.
    cmap = [dict(cpu=i, cluster="M0") for i in range(6)] + [dict(cpu=i, cluster="M1") for i in range(6, 12)] + \
        [dict(cpu=i, cluster="Super") for i in range(12, 18)]
    m, s, res, nf = check(1.0, 1.0, meta_extra=dict(cpu_map=cmap, finished=True, planned_events=12))
    ok &= res["verdict"] == "均匀" and any(c["name"].startswith("Super") and c["ok"] for c in res["checks"])
    # One round with the Super-only load lost: nothing can be solved, but the report must still render.
    m, s, res, nf = check(1.0, 1.0, reps=1, bad=("S6",))
    ok &= res["verdict"] == "无法判断"
    # No usable single-M load, and partition couplings whose Super-only ranking (A, C | B, D) disagrees with the
    # full ranking (A, B | C, D): the GPU partitions must not be paired wrongly.
    odd = [dict(S=0.12, M0=0.10, M1=0.03), dict(S=0.005, M0=0.08, M1=0.08),
           dict(S=0.03, M0=0.0, M1=0.0), dict(S=0.002, M0=0.01, M1=0.03)]
    m, s, res, nf = check(1.0, 1.0, coup=odd, bad=("S6M",))
    names = " ".join(c["name"] for c in res["checks"])
    ok &= "A·C" not in names and "B·D" not in names and "A·D" not in names and "B·C" not in names
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
