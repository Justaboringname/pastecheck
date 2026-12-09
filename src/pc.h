// pastecheck C helpers: clocks, CPU topology/usage, game check, CPU burners, IOReport power.
#pragma once
#include <stdint.h>
#include <pthread/qos.h>

// ---- time (mach absolute, seconds) ----
double pc_now(void);
void pc_sleep_until(double t);

// ---- CPU topology and per-CPU busy fraction ----
#define PC_MAX_CPUS 64
int pc_cpu_map(char type[PC_MAX_CPUS], int cluster[PC_MAX_CPUS]);  // returns logical CPU count (IODeviceTree)
int pc_cpu_busy(double busy[PC_MAX_CPUS]);  // busy fraction per CPU since the previous call; returns count

// ---- GPU core count from the IORegistry (AGXAccelerator "gpu-core-count"); -1 if unknown ----
int pc_gpu_cores(void);

// ---- games (exact process names, no exec) ----
// Writes "name(pid) ..." of matching processes into out; returns how many matched.
int pc_games_running(char *out, int outlen);

// ---- CPU burners: threads park until pc_burn_go(), NEON FMA + integer chains while running ----
int pc_burn_prepare(int nthreads, qos_class_t qos);  // 0 ok
void pc_burn_go(void);
void pc_burn_pause(void);
void pc_burn_teardown(void);

// ---- IOReport: cumulative energy per channel (+ hardware stamp), perf-state residency per core/GPU ----
#define PW_MAX 80
typedef struct {
    int n;
    char name[PW_MAX][32];
    double joules[PW_MAX];   // cumulative energy, J (NAN if unreadable)
    double stamp[PW_MAX];    // hardware timestamp of that value, pc_now() timebase
    int ns;
    char sname[PW_MAX][32];  // perf-state channels (CPU cores, GPU)
    double active[PW_MAX];   // share of the interval spent in non-idle states (NAN on the first sample)
    double level[PW_MAX];    // residency-weighted mean index of the active states (0 = slowest)
    int nlevels[PW_MAX];     // number of active states, so level can be normalised
} pc_power;
int pc_power_open(void);
int pc_power_sample(pc_power *out);
// Comma-separated names of every "Energy Model" channel (unfiltered); returns the count.
int pc_power_all_names(char *out, int outlen);
// Debug: prints the state names of each perf-state channel.
void pc_power_describe(void);
