#include "sampler.h"
#include "pc.h"
#include "smc.h"
#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

// SMC facts measured on Mac17,14 / macOS 27.2: every die temperature key (Tp*, Tg*, Tm*, Ts*, TH*,
// TVD*) changes once per second, all at the same instant ("tick A"); PSTR, the PMIC die keys and Tf*
// change half a second later ("tick B"); fan rpm updates ~5 Hz. Values are quantised to 1/64 °C.
// So: lock onto tick A, switch loads right at it (in this thread), and read every key once per second
// at tick + 0.65 s, when both tick groups hold fresh values.
//
// Tick tracking: the sentinels (tick-A keys that change every second) are polled from 60 ms before
// to 120 ms after the predicted tick; a change seen there re-anchors the schedule. A review of the
// first version found 5 of 116 ticks missed (no change seen in the window, schedule unaffected); a miss
// is now recorded (tick_ok = 0), the schedule keeps the predicted time, and an armed switch runs at the
// predicted tick + 4 ms instead of waiting for the window to close. Changes before the window are not
// used for timing: the TVD* sentinels are firmware estimates and may update off the tick.

#define MAX_KEYS 512
#define MAX_SENT 3
#define READ_OFFSET 0.65
#define WIN_EARLY 0.06     // start polling this long before the predicted tick
#define WIN_LATE 0.12      // give up this long after it
#define FIRE_LATE 0.004    // run an armed switch at the predicted tick + 4 ms if the tick was not seen
#define DIE_LIMIT_C 98.0   // abort if any CPU core / GPU die key exceeds this (PASTECHECK_DIE_LIMIT overrides, for tests)
#define TVD_LIMIT_C 97.0   // or a firmware hotspot estimate (TVD*) exceeds this

static smc_key keys[MAX_KEYS];
static int nkeys;
static char group[MAX_KEYS];
static int nchange[MAX_KEYS];
static float initial[MAX_KEYS];
static int is_die[MAX_KEYS], is_tvd[MAX_KEYS], fan_idx[MAX_KEYS];
static int sent[MAX_SENT], nsent;

static FILE *csv;
static int ncpu;
static int npw, nps;                 // energy / perf-state channel counts fixed by the header
static char pw_names[PW_MAX][32], ps_names[PW_MAX][32];

static pthread_t th;
static int started;
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
static long tick_idx = -1;
static char st_phase[32] = "init", st_seg[16] = "idle";
static int st_rep;
// Snapshot for the frame of the latest tick: label of the interval that ended there, plus tick info.
static char fr_phase[32] = "init", fr_seg[16] = "idle", fr_switch[16];
static int fr_rep, fr_tick_ok;
static double fr_switch_ms = NAN;
static _Atomic int stop_flag, dead;
// Armed action: taken by run_armed() at the tick, label applied by publish_tick().
static void (*armed_fn)(void);
static int armed, busy;
static char armed_phase[32], armed_seg[16];
static int armed_rep;
// Taken at this tick: the action and its label move together, so a label never switches without its
// action having run (sp_arm landing between run_armed and publish_tick simply waits for the next tick).
static int pend;
static char pend_phase[32], pend_seg[16];
static int pend_rep;
static long act_tick = -1;
static void (*emergency_fn)(void);
static double t0 = NAN;

static long lf_idx = -1;
static double lf_mean = NAN, lf_max = NAN, lf_tvd = NAN, lf_busy[PC_MAX_CPUS], lf_fan[4] = {NAN, NAN, NAN, NAN};
static char abort_reason[256];
static double die_limit = DIE_LIMIT_C;

// ---------------------------------------------------------------- setup

static int starts(const char *s, const char *p) { return !strncmp(s, p, strlen(p)); }

static void enumerate(void) {
    uint32_t n = 0;
    if (smc_count(&n)) return;
    for (uint32_t i = 0; i < n && nkeys < MAX_KEYS; i++) {
        char name[5];
        if (smc_key_at(i, name)) continue;
        int extra = !strcmp(name, "PSTR") || !strcmp(name, "F0Ac") || !strcmp(name, "F1Ac");
        if (name[0] != 'T' && !extra) continue;
        smc_key k;
        float v;
        if (smc_info(name, &k) || smc_read_flt(&k, &v) || !isfinite(v)) continue;
        // Drop absent sensors (0), counters/sizes that happen to be floats, and the -9199 placeholder.
        if (!extra && (v < 10 || v > 130)) continue;
        int j = nkeys++;
        keys[j] = k;
        initial[j] = v;
        // CPU cores (Super Tp*, Performance Tm*) and GPU (Tg*): the keys the safety limit watches.
        is_die[j] = starts(name, "Tp") || starts(name, "Tm") || starts(name, "Tg");
        is_tvd[j] = starts(name, "TVD");
        fan_idx[j] = !strcmp(name, "F0Ac") ? 0 : !strcmp(name, "F1Ac") ? 1 : -1;
    }
}

// Reads every key for ~3.2 s and records when each one changes, relative to the die tick.
static void classify(void) {
    enum { MAXCH = 16 };
    static double when[MAX_KEYS][MAXCH];
    static float last[MAX_KEYS];
    double ticks[16];
    int nt = 0;
    for (int j = 0; j < nkeys; j++) smc_read_flt(&keys[j], &last[j]);
    double end = pc_now() + 3.2;
    while (pc_now() < end) {
        double sweep_t = pc_now();
        int die_changed = 0;
        for (int j = 0; j < nkeys; j++) {
            float v;
            if (smc_read_flt(&keys[j], &v) || v == last[j]) continue;
            last[j] = v;
            if (nchange[j] < MAXCH) when[j][nchange[j]] = sweep_t;
            nchange[j]++;
            if (is_die[j] || is_tvd[j]) die_changed = 1;
        }
        if (die_changed && (nt == 0 || sweep_t - ticks[nt - 1] > 0.3) && nt < 16) ticks[nt++] = sweep_t;
    }
    for (int j = 0; j < nkeys; j++) {
        group[j] = '?';
        if (fan_idx[j] >= 0 || nchange[j] > 5) { group[j] = 'F'; continue; }
        int na = 0, nb = 0, cnt = nchange[j] < MAXCH ? nchange[j] : MAXCH;
        for (int c = 0; c < cnt; c++) {
            double best = 9;  // offset since the latest die tick at or before this change
            for (int t = 0; t < nt; t++) {
                double off = when[j][c] - ticks[t];
                if (off >= -0.05 && off < best) best = off;
            }
            if (best < 0.2) na++;
            else if (best > 0.3 && best < 0.75) nb++;
        }
        if (na > nb && na) group[j] = 'A';
        else if (nb > na) group[j] = 'B';
    }
    // Sentinels: tick-A keys that changed at every tick (the TVD* estimates are noisy enough), TVD first.
    for (int pass = 0; pass < 2 && nsent < MAX_SENT; pass++)
        for (int j = 0; j < nkeys && nsent < MAX_SENT; j++)
            if (group[j] == 'A' && nchange[j] >= 2 && (pass ? !is_tvd[j] : is_tvd[j])) sent[nsent++] = j;
}

static void write_sensors_json(const char *dir) {
    char path[1100];
    snprintf(path, sizeof path, "%s/sensors.json", dir);
    FILE *f = fopen(path, "w");
    if (!f) return;
    fprintf(f, "[\n");
    for (int j = 0; j < nkeys; j++)
        fprintf(f, "  {\"key\": \"%s\", \"group\": \"%c\", \"initial\": %.4f, \"changes_in_3s\": %d}%s\n", keys[j].name,
                group[j], initial[j], nchange[j], j + 1 < nkeys ? "," : "");
    fprintf(f, "]\n");
    fclose(f);
}

static int has_channel(const pc_power *p, const char *name) {
    for (int i = 0; i < p->n; i++)
        if (!strcmp(p->name[i], name)) return 1;
    return 0;
}

static double stamp_of(const pc_power *p, const char *name) {
    for (int i = 0; i < p->n; i++)
        if (!strcmp(p->name[i], name)) return p->stamp[i];
    return NAN;
}

static pc_power probe_p1, probe_p2;

int sp_probe(const char *dir) {
    const char *lim = getenv("PASTECHECK_DIE_LIMIT");  // test hook: exercise the over-temperature path
    if (lim && atof(lim) > 30 && atof(lim) < DIE_LIMIT_C) die_limit = atof(lim);
    if (smc_open()) return -1;
    enumerate();
    if (nkeys < 10) return -2;
    if (pc_power_open()) return -4;
    pc_power_sample(&probe_p1);
    classify();  // ~3.2 s, long enough for the ~1.07 s PMGR energy batches to advance
    write_sensors_json(dir);
    pc_power_sample(&probe_p2);  // also carries the perf-state deltas and their names
    npw = probe_p2.n;
    for (int i = 0; i < npw; i++) strlcpy(pw_names[i], probe_p2.name[i], 32);
    nps = probe_p2.ns;
    for (int i = 0; i < nps; i++) strlcpy(ps_names[i], probe_p2.sname[i], 32);
    if (nsent == 0) return -3;
    double s1 = stamp_of(&probe_p1, "PCPU"), s2 = stamp_of(&probe_p2, "PCPU");
    if (!has_channel(&probe_p1, "PCPU") && !has_channel(&probe_p2, "PCPU")) return -7;  // no such channel on this chip
    if (!(isfinite(s1) && isfinite(s2) && s2 > s1 + 0.5)) return -6;
    return 0;
}

int sp_probe_nkeys(void) { return nkeys; }
int sp_probe_nchannels(void) { return npw; }
const char *sp_probe_channel(int i, double *advanced_s) {
    if (i < 0 || i >= npw) return "";
    if (advanced_s) *advanced_s = stamp_of(&probe_p2, pw_names[i]) - stamp_of(&probe_p1, pw_names[i]);
    return pw_names[i];
}
int sp_probe_npstates(void) { return nps; }
const char *sp_probe_pstate(int i) { return i >= 0 && i < nps ? ps_names[i] : ""; }

int sp_init(const char *dir) {
    int rc = sp_probe(dir);
    if (rc) return rc;
    double busy_now[PC_MAX_CPUS];
    ncpu = pc_cpu_busy(busy_now);
    char path[1100];
    snprintf(path, sizeof path, "%s/frames.csv", dir);
    csv = fopen(path, "w");
    if (!csv) return -5;
    // tick_ok: the tick was seen (1) or only predicted (0); switch / switch_ms: the armed action that ran
    // at this tick and when, relative to the tick (negative = ran before the tick was seen).
    fprintf(csv, "idx,t,t_read,phase,rep,seg,tick_ok,switch,switch_ms");
    for (int j = 0; j < nkeys; j++) fprintf(csv, ",%s", keys[j].name);
    for (int i = 0; i < npw; i++) fprintf(csv, ",E:%s", pw_names[i]);
    for (int i = 0; i < npw; i++) fprintf(csv, ",ES:%s", pw_names[i]);
    for (int i = 0; i < ncpu; i++) fprintf(csv, ",busy%d", i);
    for (int i = 0; i < nps; i++) fprintf(csv, ",act:%s", ps_names[i]);
    for (int i = 0; i < nps; i++) fprintf(csv, ",lvl:%s", ps_names[i]);
    fprintf(csv, "\n");
    fflush(csv);
    return 0;
}

// ---------------------------------------------------------------- tick tracking

static void read_sentinels(float *v) {
    for (int s = 0; s < nsent; s++)
        if (smc_read_flt(&keys[sent[s]], &v[s])) v[s] = NAN;
}

// A failed read is no information, not a change.
static int changed(const float *a, const float *b) {
    for (int s = 0; s < nsent; s++)
        if (isfinite(a[s]) && isfinite(b[s]) && a[s] != b[s]) return 1;
    return 0;
}

// Takes the armed action and its label for this tick and runs the action. Returns when it ran (NAN if
// nothing ran). Safe to call twice per tick: the second call finds nothing.
static double run_armed(void) {
    void (*fn)(void) = NULL;
    pthread_mutex_lock(&mu);
    if (armed && abort_reason[0]) {  // after an emergency stop nothing armed may start a load again
        armed = 0;
        armed_fn = NULL;
    }
    if (armed && !pend) {
        fn = armed_fn;
        pend = 1;
        strlcpy(pend_phase, armed_phase, sizeof pend_phase);
        strlcpy(pend_seg, armed_seg, sizeof pend_seg);
        pend_rep = armed_rep;
        armed = 0;
        armed_fn = NULL;
        if (fn) busy = 1;
    }
    pthread_mutex_unlock(&mu);
    if (!fn) return NAN;
    double at = pc_now();
    fn();
    pthread_mutex_lock(&mu);
    busy = 0;
    pthread_cond_broadcast(&cv);
    pthread_mutex_unlock(&mu);
    return at;
}

// Snapshots the label of the interval that just ended, applies the armed label, wakes the orchestrator.
static void publish_tick(double t, int detected, double ran_at) {
    pthread_mutex_lock(&mu);
    strlcpy(fr_phase, st_phase, sizeof fr_phase);
    strlcpy(fr_seg, st_seg, sizeof fr_seg);
    fr_rep = st_rep;
    fr_tick_ok = detected;
    fr_switch[0] = 0;
    fr_switch_ms = NAN;
    tick_idx++;
    if (pend) {
        if (isfinite(ran_at)) {
            strlcpy(fr_switch, pend_seg, sizeof fr_switch);
            fr_switch_ms = (ran_at - t) * 1000;
            act_tick = tick_idx;
        }
        strlcpy(st_phase, pend_phase, sizeof st_phase);
        strlcpy(st_seg, pend_seg, sizeof st_seg);
        st_rep = pend_rep;
        pend = 0;
    }
    pthread_cond_broadcast(&cv);
    pthread_mutex_unlock(&mu);
}

// ---------------------------------------------------------------- frames

static void read_frame(long idx, double t_tick) {
    static float v[MAX_KEYS];
    double t_read = pc_now();
    int bad = 0;
    for (int j = 0; j < nkeys; j++)
        if (smc_read_flt(&keys[j], &v[j])) { v[j] = NAN; bad++; }
    pc_power p;
    pc_power_sample(&p);
    double busy_now[PC_MAX_CPUS];
    int nb = pc_cpu_busy(busy_now);

    char phase[32], seg[16], sw[16];
    int rep, tick_ok;
    double sw_ms;
    pthread_mutex_lock(&mu);
    strlcpy(phase, fr_phase, sizeof phase);
    strlcpy(seg, fr_seg, sizeof seg);
    strlcpy(sw, fr_switch, sizeof sw);
    rep = fr_rep;
    tick_ok = fr_tick_ok;
    sw_ms = fr_switch_ms;
    pthread_mutex_unlock(&mu);

    fprintf(csv, "%ld,%.4f,%.4f,%s,%d,%s,%d,%s,", idx, t_tick - t0, t_read - t0, phase, rep, seg, tick_ok, sw);
    if (isfinite(sw_ms)) fprintf(csv, "%.1f", sw_ms);
    for (int j = 0; j < nkeys; j++) fprintf(csv, ",%.4f", v[j]);
    for (int i = 0; i < npw; i++) {
        int ok = i < p.n && !strcmp(p.name[i], pw_names[i]);
        fprintf(csv, ",%.5f", ok ? p.joules[i] : NAN);
    }
    for (int i = 0; i < npw; i++) {
        int ok = i < p.n && !strcmp(p.name[i], pw_names[i]);
        fprintf(csv, ",%.4f", ok ? p.stamp[i] - t0 : NAN);
    }
    for (int i = 0; i < ncpu; i++) fprintf(csv, ",%.3f", i < nb ? busy_now[i] : NAN);
    for (int i = 0; i < nps; i++) {
        int ok = i < p.ns && !strcmp(p.sname[i], ps_names[i]);
        fprintf(csv, ",%.4f", ok ? p.active[i] : NAN);
    }
    for (int i = 0; i < nps; i++) {
        int ok = i < p.ns && !strcmp(p.sname[i], ps_names[i]);
        fprintf(csv, ",%.4f", ok && p.nlevels[i] > 1 ? p.level[i] / (p.nlevels[i] - 1) : NAN);
    }
    fprintf(csv, "\n");
    fflush(csv);

    double sum = 0, mx = -1e9, tv = -1e9;
    int cnt = 0;
    double fan[4] = {NAN, NAN, NAN, NAN};
    for (int j = 0; j < nkeys; j++) {
        if (isnan(v[j])) continue;
        if (is_die[j]) { sum += v[j]; cnt++; if (v[j] > mx) mx = v[j]; }
        if (is_tvd[j] && v[j] > tv) tv = v[j];
        if (fan_idx[j] >= 0) fan[fan_idx[j]] = v[j];
    }
    static int bad_frames;
    bad_frames = bad > nkeys / 2 ? bad_frames + 1 : 0;
    int newly = 0;
    void (*em)(void) = NULL;
    pthread_mutex_lock(&mu);
    lf_idx = idx;
    lf_mean = cnt ? sum / cnt : NAN;
    lf_max = cnt ? mx : NAN;
    lf_tvd = tv > -1e8 ? tv : NAN;
    for (int i = 0; i < PC_MAX_CPUS; i++) lf_busy[i] = i < nb ? busy_now[i] : NAN;
    for (int i = 0; i < 4; i++) lf_fan[i] = fan[i];
    if (!abort_reason[0]) {
        if (cnt && mx > die_limit)
            snprintf(abort_reason, sizeof abort_reason, "core/GPU sensor %.1f °C > %.0f °C", mx, die_limit);
        else if (tv > TVD_LIMIT_C)
            snprintf(abort_reason, sizeof abort_reason, "TVD hotspot estimate %.1f °C > %.0f °C", tv, TVD_LIMIT_C);
        else if (bad_frames >= 3)
            snprintf(abort_reason, sizeof abort_reason, "SMC reads failing (%d of %d keys)", bad, nkeys);
        newly = abort_reason[0] != 0;
        em = emergency_fn;
    }
    pthread_mutex_unlock(&mu);
    if (newly && em) em();  // stop the loads now, not at the orchestrator's next tick
}

static void *loop(void *arg) {
    (void)arg;
    pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
    // Initial lock: wait up to 3 s for the first sentinel change.
    float before[MAX_SENT], cur[MAX_SENT];
    read_sentinels(before);
    double t = NAN, deadline = pc_now() + 3.0;
    while (pc_now() < deadline && !stop_flag) {
        double now = pc_now();
        read_sentinels(cur);
        if (changed(before, cur)) { t = now; break; }
        pc_sleep_until(now + 0.002);
    }
    if (isnan(t)) {
        pthread_mutex_lock(&mu);
        if (!abort_reason[0]) snprintf(abort_reason, sizeof abort_reason, "could not lock onto the SMC 1 Hz tick");
        pthread_mutex_unlock(&mu);
        atomic_store(&dead, 1);
        pthread_cond_broadcast(&cv);
        return NULL;
    }
    t0 = t;
    publish_tick(t, 1, run_armed());
    while (!stop_flag) {
        long idx;
        pthread_mutex_lock(&mu);
        idx = tick_idx;
        pthread_mutex_unlock(&mu);
        pc_sleep_until(t + READ_OFFSET);
        read_frame(idx, t);
        if (stop_flag) break;
        double pred = t + 1.0;
        pc_sleep_until(pred - WIN_EARLY);
        read_sentinels(before);
        int detected = 0;
        double nt = NAN, ran = NAN;
        while (!stop_flag) {
            double now = pc_now();
            read_sentinels(cur);
            if (changed(before, cur)) { nt = now; detected = 1; break; }
            if (isnan(ran) && now >= pred + FIRE_LATE) ran = run_armed();  // keep the switch on schedule
            if (now >= pred + WIN_LATE) break;
            pc_sleep_until(now + 0.003);
        }
        if (stop_flag) break;
        if (!detected) nt = pred;
        if (isnan(ran)) ran = run_armed();
        t = nt;
        publish_tick(t, detected, ran);
    }
    atomic_store(&dead, 1);
    pthread_cond_broadcast(&cv);
    return NULL;
}

int sp_start(void) {
    if (started) return 0;
    if (pthread_create(&th, NULL, loop, NULL)) return -1;
    started = 1;
    return 0;
}

void sp_stop(void) {
    atomic_store(&stop_flag, 1);
    if (started) {
        pthread_join(th, NULL);
        started = 0;
    }
    if (csv) { fclose(csv); csv = NULL; }
}

long sp_wait_tick(double timeout_s) {
    double deadline = pc_now() + timeout_s;
    pthread_mutex_lock(&mu);
    long start = tick_idx;
    while (tick_idx == start && !stop_flag && !dead && pc_now() < deadline) {
        struct timespec ts;
        clock_gettime(CLOCK_REALTIME, &ts);
        ts.tv_nsec += 100000000;  // wake every 0.1 s to notice a stop request
        if (ts.tv_nsec >= 1000000000) { ts.tv_sec++; ts.tv_nsec -= 1000000000; }
        pthread_cond_timedwait(&cv, &mu, &ts);
    }
    long r = tick_idx != start && !stop_flag ? tick_idx : -1;
    pthread_mutex_unlock(&mu);
    return r;
}

void sp_set_state(const char *phase, int rep, const char *seg) {
    pthread_mutex_lock(&mu);
    strlcpy(st_phase, phase, sizeof st_phase);
    strlcpy(st_seg, seg, sizeof st_seg);
    st_rep = rep;
    pthread_mutex_unlock(&mu);
}

void sp_arm(void (*fn)(void), const char *phase, int rep, const char *seg) {
    pthread_mutex_lock(&mu);
    armed_fn = fn;
    strlcpy(armed_phase, phase, sizeof armed_phase);
    strlcpy(armed_seg, seg, sizeof armed_seg);
    armed_rep = rep;
    armed = 1;
    pthread_mutex_unlock(&mu);
}

void sp_cancel(void) {
    pthread_mutex_lock(&mu);
    armed = 0;
    armed_fn = NULL;
    while (busy) pthread_cond_wait(&cv, &mu);
    pthread_mutex_unlock(&mu);
}

void sp_set_emergency(void (*fn)(void)) {
    pthread_mutex_lock(&mu);
    emergency_fn = fn;
    pthread_mutex_unlock(&mu);
}

void sp_request_stop(void) { atomic_store(&stop_flag, 1); }
int sp_stop_requested(void) { return atomic_load(&stop_flag); }

#define GETTER(type, fn, expr)                \
    type fn {                                 \
        pthread_mutex_lock(&mu);              \
        type r = expr;                        \
        pthread_mutex_unlock(&mu);            \
        return r;                             \
    }
GETTER(long, sp_last_frame(void), lf_idx)
GETTER(long, sp_last_act_tick(void), act_tick)
GETTER(double, sp_last_die_mean(void), lf_mean)
GETTER(double, sp_last_die_max(void), lf_max)
GETTER(double, sp_last_tvd_max(void), lf_tvd)
GETTER(double, sp_last_busy(int cpu), cpu >= 0 && cpu < PC_MAX_CPUS ? lf_busy[cpu] : NAN)
GETTER(double, sp_last_fan(int i), i >= 0 && i < 4 ? lf_fan[i] : NAN)

const char *sp_abort_reason(void) {
    static char copy[256];
    pthread_mutex_lock(&mu);
    strlcpy(copy, abort_reason, sizeof copy);
    pthread_mutex_unlock(&mu);
    return copy;
}

double sp_t0(void) { return t0; }
