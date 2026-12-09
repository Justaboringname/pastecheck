#include "pc.h"
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <arm_neon.h>
#include <ctype.h>
#include <libproc.h>
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <math.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

// ---------------------------------------------------------------- time

static double tick_s;

double pc_now(void) {
    if (tick_s == 0) {
        mach_timebase_info_data_t tb;
        mach_timebase_info(&tb);
        tick_s = (double)tb.numer / tb.denom / 1e9;
    }
    return mach_absolute_time() * tick_s;
}

void pc_sleep_until(double t) {
    pc_now();
    if (t <= pc_now()) return;
    mach_wait_until((uint64_t)(t / tick_s));
}

// ---------------------------------------------------------------- CPU topology / usage

static int prop_int(io_registry_entry_t e, CFStringRef key, int *out) {
    CFTypeRef v = IORegistryEntryCreateCFProperty(e, key, NULL, 0);
    int ok = 0;
    if (v && CFGetTypeID(v) == CFNumberGetTypeID()) ok = CFNumberGetValue(v, kCFNumberIntType, out);
    else if (v && CFGetTypeID(v) == CFDataGetTypeID() && CFDataGetLength(v) >= 4) {
        memcpy(out, CFDataGetBytePtr(v), 4);
        ok = 1;
    }
    if (v) CFRelease(v);
    return ok;
}

int pc_cpu_map(char type[PC_MAX_CPUS], int cluster[PC_MAX_CPUS]) {
    int n = 0;
    for (int i = 0; i < PC_MAX_CPUS; i++) { type[i] = '?'; cluster[i] = -1; }
    io_registry_entry_t cpus = IORegistryEntryFromPath(kIOMainPortDefault, "IODeviceTree:/cpus");
    io_iterator_t it;
    if (!cpus || IORegistryEntryGetChildIterator(cpus, kIODeviceTreePlane, &it)) return 0;
    io_object_t cpu;
    while ((cpu = IOIteratorNext(it))) {
        int id = -1, cl = -1;
        prop_int(cpu, CFSTR("logical-cpu-id"), &id);
        prop_int(cpu, CFSTR("logical-cluster-id"), &cl);
        CFTypeRef t = IORegistryEntryCreateCFProperty(cpu, CFSTR("cluster-type"), NULL, 0);
        if (id >= 0 && id < PC_MAX_CPUS) {
            if (t && CFGetTypeID(t) == CFDataGetTypeID() && CFDataGetLength(t) > 0) type[id] = (char)CFDataGetBytePtr(t)[0];
            cluster[id] = cl;
            if (id + 1 > n) n = id + 1;
        }
        if (t) CFRelease(t);
        IOObjectRelease(cpu);
    }
    IOObjectRelease(it);
    IOObjectRelease(cpus);
    return n;
}

static uint32_t prev_ticks[PC_MAX_CPUS][CPU_STATE_MAX];

int pc_cpu_busy(double busy[PC_MAX_CPUS]) {
    natural_t count;
    processor_info_array_t info;
    mach_msg_type_number_t len;
    if (host_processor_info(mach_host_self(), PROCESSOR_CPU_LOAD_INFO, &count, &info, &len)) return 0;
    processor_cpu_load_info_t load = (processor_cpu_load_info_t)info;
    int n = count > PC_MAX_CPUS ? PC_MAX_CPUS : (int)count;
    for (int i = 0; i < n; i++) {
        uint32_t d[CPU_STATE_MAX], sum = 0;
        for (int s = 0; s < CPU_STATE_MAX; s++) {
            d[s] = load[i].cpu_ticks[s] - prev_ticks[i][s];  // 32-bit counters, unsigned wrap is fine
            prev_ticks[i][s] = load[i].cpu_ticks[s];
            sum += d[s];
        }
        busy[i] = sum ? (double)(d[CPU_STATE_USER] + d[CPU_STATE_SYSTEM] + d[CPU_STATE_NICE]) / sum : NAN;
    }
    vm_deallocate(mach_task_self(), (vm_address_t)info, len * sizeof(integer_t));
    return n;
}

// ---------------------------------------------------------------- GPU core count

int pc_gpu_cores(void) {
    io_iterator_t it = 0;
    if (IOServiceGetMatchingServices(kIOMainPortDefault, IOServiceMatching("AGXAccelerator"), &it) != KERN_SUCCESS)
        return -1;
    int cores = -1;
    io_object_t o;
    while (cores <= 0 && (o = IOIteratorNext(it))) {
        CFTypeRef v = IORegistryEntryCreateCFProperty(o, CFSTR("gpu-core-count"), kCFAllocatorDefault, 0);
        if (v) {
            if (CFGetTypeID(v) == CFNumberGetTypeID()) CFNumberGetValue(v, kCFNumberIntType, &cores);
            CFRelease(v);
        }
        IOObjectRelease(o);
    }
    IOObjectRelease(it);
    return cores;
}

// ---------------------------------------------------------------- games

int pc_games_running(char *out, int outlen) {
    int cap = proc_listallpids(NULL, 0) + 64;
    int *pids = malloc(sizeof(int) * cap);
    if (!pids) return 0;
    int n = proc_listallpids(pids, sizeof(int) * cap);
    int found = 0;
    if (out && outlen) out[0] = 0;
    for (int i = 0; i < n && i < cap; i++) {
        char name[256] = {0};
        if (pids[i] <= 0 || proc_name(pids[i], name, sizeof name) <= 0) continue;
        // LeagueofLegends = an actual match (LeagueClient is only the lobby); MoSim in any spelling.
        if (!strcmp(name, "LeagueofLegends") || strcasestr(name, "mosim")) {
            found++;
            if (out) {
                char item[300];
                snprintf(item, sizeof item, "%s%s(%d)", out[0] ? " " : "", name, pids[i]);
                strlcat(out, item, outlen);
            }
        }
    }
    free(pids);
    return found;
}

// ---------------------------------------------------------------- CPU burners

#define MAX_BURN 64
static pthread_t burn_th[MAX_BURN];
static int burn_n;
static pthread_mutex_t burn_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t burn_cv = PTHREAD_COND_INITIALIZER;
static _Atomic int burn_mode;  // 0 parked, 1 burning
// Separate from burn_mode so that a go/pause racing a teardown can never cancel the exit (the sampler
// thread switches loads while the orchestrator may be tearing down after an abort).
static _Atomic int burn_exit;
static volatile float burn_sink;

static void *burn_worker(void *arg) {
    // 16 independent FMA chains (4 pipes x 4-cycle latency on the big cores) plus two integer chains.
    // a = a*m + c converges to c/(1-m) = 1.0, so no denormals or infinities ever appear.
    const float32x4_t m = vdupq_n_f32(0.9999f), c = vdupq_n_f32(1e-4f);
    float32x4_t a[16];
    for (int i = 0; i < 16; i++) a[i] = vdupq_n_f32(0.5f + 0.01f * i);
    uint64_t x = (uintptr_t)arg * 0x9E3779B97F4A7C15ull | 1, y = 0xD1B54A32D192ED03ull;
    for (;;) {
        if (atomic_load_explicit(&burn_exit, memory_order_acquire)) break;
        if (atomic_load_explicit(&burn_mode, memory_order_acquire) == 0) {
            pthread_mutex_lock(&burn_mu);
            while (atomic_load(&burn_mode) == 0 && !atomic_load(&burn_exit)) pthread_cond_wait(&burn_cv, &burn_mu);
            pthread_mutex_unlock(&burn_mu);
            continue;
        }
        for (int k = 0; k < 2048; k++) {
#pragma clang loop unroll(full)
            for (int i = 0; i < 16; i++) a[i] = vfmaq_f32(c, a[i], m);
            x = x * 6364136223846793005ull + 1442695040888963407ull;
            y = (y ^ (x >> 29)) * 0xBF58476D1CE4E5B9ull;
        }
    }
    float s = 0;
    for (int i = 0; i < 16; i++) s += vgetq_lane_f32(a[i], 0);
    burn_sink = s + (float)(x ^ y);
    return NULL;
}

int pc_burn_prepare(int nthreads, qos_class_t qos) {
    pc_burn_teardown();
    atomic_store(&burn_mode, 0);
    atomic_store(&burn_exit, 0);
    if (nthreads > MAX_BURN) nthreads = MAX_BURN;
    pthread_attr_t attr;
    pthread_attr_init(&attr);
    pthread_attr_set_qos_class_np(&attr, qos, 0);
    for (int i = 0; i < nthreads; i++) {
        if (pthread_create(&burn_th[i], &attr, burn_worker, (void *)(uintptr_t)(i + 1))) {
            pthread_attr_destroy(&attr);
            pc_burn_teardown();
            return -1;
        }
        burn_n = i + 1;
    }
    pthread_attr_destroy(&attr);
    return 0;
}

void pc_burn_go(void) {
    if (atomic_load(&burn_exit)) return;
    pthread_mutex_lock(&burn_mu);
    atomic_store(&burn_mode, 1);
    pthread_cond_broadcast(&burn_cv);
    pthread_mutex_unlock(&burn_mu);
}

void pc_burn_pause(void) { atomic_store(&burn_mode, 0); }

void pc_burn_teardown(void) {
    if (!burn_n) return;
    pthread_mutex_lock(&burn_mu);
    atomic_store(&burn_exit, 1);
    pthread_cond_broadcast(&burn_cv);
    pthread_mutex_unlock(&burn_mu);
    for (int i = 0; i < burn_n; i++) pthread_join(burn_th[i], NULL);
    burn_n = 0;
    atomic_store(&burn_mode, 0);  // burn_exit stays set until the next prepare, so a late go() is a no-op
}

// ---------------------------------------------------------------- IOReport

typedef struct IOReportSubscription *IOReportSubscriptionRef;
extern CFDictionaryRef IOReportCopyChannelsInGroup(CFStringRef, CFStringRef, uint64_t, uint64_t, uint64_t);
extern void IOReportMergeChannels(CFDictionaryRef, CFDictionaryRef, CFTypeRef);
extern IOReportSubscriptionRef IOReportCreateSubscription(void *, CFMutableDictionaryRef, CFMutableDictionaryRef *, uint64_t, CFTypeRef);
extern CFDictionaryRef IOReportCreateSamples(IOReportSubscriptionRef, CFMutableDictionaryRef, CFTypeRef);
extern CFDictionaryRef IOReportCreateSamplesDelta(CFDictionaryRef, CFDictionaryRef, CFTypeRef);
extern CFStringRef IOReportChannelGetGroup(CFDictionaryRef);
extern CFStringRef IOReportChannelGetSubGroup(CFDictionaryRef);
extern CFStringRef IOReportChannelGetChannelName(CFDictionaryRef);
extern CFStringRef IOReportChannelGetUnitLabel(CFDictionaryRef);
extern int64_t IOReportSimpleGetIntegerValue(CFDictionaryRef, int32_t);
extern int32_t IOReportStateGetCount(CFDictionaryRef);
extern CFStringRef IOReportStateGetNameForIndex(CFDictionaryRef, int32_t);
extern int64_t IOReportStateGetResidency(CFDictionaryRef, int32_t);

// IOReportElement: provider, channel, format/flags, mach timestamp, four 64-bit values (see xnu IOReportTypes.h).
typedef struct {
    uint64_t provider, channel;
    uint8_t format, reserved;
    uint16_t categories, nelements;
    int16_t element_idx;
    uint64_t stamp, values[4];
} raw_element;
_Static_assert(sizeof(raw_element) == 64, "IOReportElement layout");

static IOReportSubscriptionRef sub;
static CFMutableDictionaryRef sub_channels;
static CFDictionaryRef prev_sample;

static void cfs(CFStringRef s, char *buf, size_t n) {
    buf[0] = 0;
    if (s) CFStringGetCString(s, buf, (CFIndex)n, kCFStringEncodingUTF8);
}

// "PCPU", "MCPU0", "AFR0": prefix followed only by digits (possibly none).
static int prefix_digits(const char *name, const char *prefix) {
    size_t n = strlen(prefix);
    if (strncmp(name, prefix, n)) return 0;
    for (const char *p = name + n; *p; p++)
        if (!isdigit((unsigned char)*p)) return 0;
    return 1;
}

static int want_energy(const char *n) {
    if (!strcmp(n, "CPU Energy") || !strcmp(n, "GPU Energy")) return 1;
    const char *fam[] = {"PCPU", "MCPU", "GPU", "AFR", "DRAM", "ANE", "PCPM", "MCPM", "FAB", "DCS", "AMCC"};
    for (size_t i = 0; i < sizeof fam / sizeof *fam; i++)
        if (prefix_digits(n, fam[i])) return 1;
    // Per-core energy: PACC_<d> (super cores), MCPU<d>_<d> (performance cores); not *_SRAM or *DTL*.
    if (!strncmp(n, "PACC_", 5) && prefix_digits(n + 5, "")) return n[5] != 0;
    if (!strncmp(n, "MCPU", 4) && isdigit((unsigned char)n[4]) && n[5] == '_' && n[6] && prefix_digits(n + 6, "")) return 1;
    return 0;
}

static CFMutableDictionaryRef group_copy(CFStringRef group, CFStringRef subgroup, int energy_filter) {
    CFDictionaryRef all = IOReportCopyChannelsInGroup(group, subgroup, 0, 0, 0);
    if (!all) return NULL;
    CFMutableDictionaryRef copy = CFDictionaryCreateMutableCopy(NULL, 0, all);
    CFArrayRef chans = CFDictionaryGetValue(all, CFSTR("IOReportChannels"));
    if (energy_filter && chans) {
        CFMutableArrayRef kept = CFArrayCreateMutable(NULL, 0, &kCFTypeArrayCallBacks);
        for (CFIndex i = 0; i < CFArrayGetCount(chans); i++) {
            CFDictionaryRef ch = CFArrayGetValueAtIndex(chans, i);
            char name[64];
            cfs(IOReportChannelGetChannelName(ch), name, sizeof name);
            if (want_energy(name)) CFArrayAppendValue(kept, ch);
        }
        CFDictionarySetValue(copy, CFSTR("IOReportChannels"), kept);
        CFRelease(kept);
    }
    CFRelease(all);
    return copy;
}

int pc_power_open(void) {
    if (sub) return 0;
    CFMutableDictionaryRef want = group_copy(CFSTR("Energy Model"), NULL, 1);
    if (!want) return -1;
    CFMutableDictionaryRef cpu = group_copy(CFSTR("CPU Stats"), CFSTR("CPU Core Performance States"), 0);
    if (cpu) { IOReportMergeChannels(want, cpu, NULL); CFRelease(cpu); }
    CFMutableDictionaryRef gpu = group_copy(CFSTR("GPU Stats"), CFSTR("GPU Performance States"), 0);
    if (gpu) { IOReportMergeChannels(want, gpu, NULL); CFRelease(gpu); }
    sub = IOReportCreateSubscription(NULL, want, &sub_channels, 0, NULL);
    CFRelease(want);
    if (!sub) return -1;
    prev_sample = IOReportCreateSamples(sub, sub_channels, NULL);
    return prev_sample ? 0 : -1;
}

// Every channel name in IOReport's "Energy Model" group, unfiltered (for --check on unknown chips).
int pc_power_all_names(char *out, int outlen) {
    if (out && outlen) out[0] = 0;
    CFDictionaryRef all = IOReportCopyChannelsInGroup(CFSTR("Energy Model"), NULL, 0, 0, 0);
    if (!all) return 0;
    CFArrayRef chans = CFDictionaryGetValue(all, CFSTR("IOReportChannels"));
    int n = 0;
    for (CFIndex i = 0; chans && i < CFArrayGetCount(chans); i++) {
        char name[64];
        cfs(IOReportChannelGetChannelName(CFArrayGetValueAtIndex(chans, i)), name, sizeof name);
        if (out && outlen) {
            if (n) strlcat(out, ",", outlen);
            strlcat(out, name, outlen);
        }
        n++;
    }
    CFRelease(all);
    return n;
}

static double unit_j(CFDictionaryRef ch) {
    char u[16];
    cfs(IOReportChannelGetUnitLabel(ch), u, sizeof u);
    if (!strcmp(u, "J")) return 1;
    if (!strcmp(u, "mJ")) return 1e-3;
    if (!strcmp(u, "uJ")) return 1e-6;
    if (!strcmp(u, "nJ")) return 1e-9;
    return NAN;
}

static int inactive_state(const char *s) {
    return !strcasecmp(s, "IDLE") || !strcasecmp(s, "OFF") || !strcasecmp(s, "DOWN");
}

int pc_power_sample(pc_power *out) {
    memset(out, 0, sizeof(*out));
    if (!sub) return -1;
    CFDictionaryRef cur = IOReportCreateSamples(sub, sub_channels, NULL);
    if (!cur) return -1;
    pc_now();
    CFArrayRef chans = CFDictionaryGetValue(cur, CFSTR("IOReportChannels"));
    for (CFIndex i = 0; chans && i < CFArrayGetCount(chans) && out->n < PW_MAX; i++) {
        CFDictionaryRef ch = CFArrayGetValueAtIndex(chans, i);
        char group[64];
        cfs(IOReportChannelGetGroup(ch), group, sizeof group);
        if (strcmp(group, "Energy Model")) continue;
        int k = out->n++;
        cfs(IOReportChannelGetChannelName(ch), out->name[k], sizeof out->name[k]);
        out->joules[k] = NAN;
        out->stamp[k] = NAN;
        CFDataRef raw = CFDictionaryGetValue(ch, CFSTR("RawElements"));
        if (raw && CFGetTypeID(raw) == CFDataGetTypeID() && CFDataGetLength(raw) == sizeof(raw_element)) {
            raw_element e;
            memcpy(&e, CFDataGetBytePtr(raw), sizeof e);
            out->stamp[k] = e.stamp * tick_s;
        }
        out->joules[k] = (double)IOReportSimpleGetIntegerValue(ch, 0) * unit_j(ch);
    }
    CFDictionaryRef delta = prev_sample ? IOReportCreateSamplesDelta(prev_sample, cur, NULL) : NULL;
    CFArrayRef dch = delta ? CFDictionaryGetValue(delta, CFSTR("IOReportChannels")) : NULL;
    for (CFIndex i = 0; dch && i < CFArrayGetCount(dch) && out->ns < PW_MAX; i++) {
        CFDictionaryRef ch = CFArrayGetValueAtIndex(dch, i);
        char sg[64];
        cfs(IOReportChannelGetSubGroup(ch), sg, sizeof sg);
        if (strcmp(sg, "CPU Core Performance States") && strcmp(sg, "GPU Performance States")) continue;
        int k = out->ns++;
        cfs(IOReportChannelGetChannelName(ch), out->sname[k], sizeof out->sname[k]);
        int64_t total = 0, act = 0;
        double wsum = 0;
        int idx = 0;
        for (int s = 0; s < IOReportStateGetCount(ch); s++) {
            char sn[32];
            cfs(IOReportStateGetNameForIndex(ch, s), sn, sizeof sn);
            int64_t r = IOReportStateGetResidency(ch, s);
            total += r;
            if (inactive_state(sn)) continue;
            act += r;
            wsum += (double)idx * r;
            idx++;
        }
        out->nlevels[k] = idx;
        out->active[k] = total ? (double)act / total : NAN;
        out->level[k] = act ? wsum / act : NAN;
    }
    if (delta) CFRelease(delta);
    if (prev_sample) CFRelease(prev_sample);
    prev_sample = cur;
    return 0;
}

void pc_power_describe(void) {
    if (!sub || !prev_sample) return;
    CFArrayRef chans = CFDictionaryGetValue(prev_sample, CFSTR("IOReportChannels"));
    for (CFIndex i = 0; chans && i < CFArrayGetCount(chans); i++) {
        CFDictionaryRef ch = CFArrayGetValueAtIndex(chans, i);
        char g[64], sg[64], n[64], u[16];
        cfs(IOReportChannelGetGroup(ch), g, sizeof g);
        cfs(IOReportChannelGetSubGroup(ch), sg, sizeof sg);
        cfs(IOReportChannelGetChannelName(ch), n, sizeof n);
        cfs(IOReportChannelGetUnitLabel(ch), u, sizeof u);
        if (!strcmp(g, "Energy Model")) { printf("energy  %-14s %s\n", n, u); continue; }
        printf("states  %-30s %-10s:", sg, n);
        for (int s = 0; s < IOReportStateGetCount(ch); s++) {
            char sn[32];
            cfs(IOReportStateGetNameForIndex(ch, s), sn, sizeof sn);
            printf(" %s", sn);
        }
        printf("\n");
    }
}
