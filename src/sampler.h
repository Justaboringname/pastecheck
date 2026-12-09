// Frame sampler: locks onto the SMC's 1 Hz die-sensor tick and writes one CSV row per tick.
#pragma once
#include <stdint.h>

// Enumerates sensors, classifies each key's update tick (~3 s), writes <dir>/sensors.json and checks that
// the CPU energy counters advance. Applies no load. 0 on success; -1 SMC unavailable, -2 too few keys,
// -3 no die tick found, -4 IOReport unavailable, -6 the CPU energy counters are frozen (on Mac17,14 /
// macOS 27.2 they only advance while a root powermetrics samples cpu_power), -7 no "PCPU" energy channel.
int sp_probe(const char *dir);
// After sp_probe (also when it failed after enumerating): what it saw, for `pastecheck --check`.
int sp_probe_nkeys(void);
int sp_probe_nchannels(void);                                // energy channels kept by the IOReport filter
const char *sp_probe_channel(int i, double *advanced_s);     // name; *advanced_s = stamp advance over ~3 s
int sp_probe_npstates(void);
const char *sp_probe_pstate(int i);
// sp_probe, then opens <dir>/frames.csv and writes its header. Same return codes, -5 = CSV not writable.
int sp_init(const char *dir);
int sp_start(void);   // starts the sampler thread
void sp_stop(void);   // stops it, closes files (safe to call twice)

// Blocks until the next die tick. Returns the tick index, or -1 if stop was requested / the sampler died.
long sp_wait_tick(double timeout_s);
// Label for the interval that starts at the tick just returned by sp_wait_tick (takes effect now).
void sp_set_state(const char *phase, int rep, const char *seg);
// At the next tick the sampler thread itself calls fn (if not NULL) and switches the label to
// phase/rep/seg for the interval that begins there. Loads are switched in the sampler thread, not by
// the orchestrator, so a busy machine cannot delay the switch (with all six Super cores burning, a
// default-QoS orchestrator thread was observed to stop loads 0.1–0.35 s late). If the tick is not seen
// by 4 ms after its predicted time, fn runs then anyway; the CSV records each switch (act, act_ms).
void sp_arm(void (*fn)(void), const char *phase, int rep, const char *seg);
// Drops an armed action and waits until an action that is already running has returned.
void sp_cancel(void);
long sp_last_act_tick(void);  // tick index at which the latest armed action ran, -1 if none yet
// Called once, from the sampler thread, the moment an over-temperature reading is seen.
void sp_set_emergency(void (*fn)(void));

void sp_request_stop(void);   // async-signal-safe
int sp_stop_requested(void);

// Latest completed frame (read ~0.65 s after its tick).
long sp_last_frame(void);           // tick index of the latest frame, -1 if none
double sp_last_die_mean(void);      // mean of the core die keys (Tp*, Tm*, Tg*)
double sp_last_die_max(void);
double sp_last_tvd_max(void);
double sp_last_busy(int cpu);       // per-CPU busy fraction over that frame's second
double sp_last_fan(int i);          // F<i>Ac rpm, NAN if absent
const char *sp_abort_reason(void);  // "" while fine; set on over-temperature or sensor failure
double sp_t0(void);                 // pc_now() at the first tick (CSV times are relative to it)
