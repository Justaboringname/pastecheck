#include "smc.h"
#include <IOKit/IOKitLib.h>
#include <string.h>

// Must match the kernel's SMCParamStruct (80 bytes).
typedef struct { char major, minor, build, reserved; uint16_t release; } SMCVers;
typedef struct { uint16_t version, length; uint32_t cpuPLimit, gpuPLimit, memPLimit; } SMCPLimit;
typedef struct { uint32_t dataSize, dataType; uint8_t dataAttributes; } SMCKeyInfo;
typedef struct {
    uint32_t key;
    SMCVers vers;
    SMCPLimit pLimitData;
    SMCKeyInfo keyInfo;
    uint8_t result, status, data8;
    uint32_t data32;
    uint8_t bytes[32];
} SMCParam;
_Static_assert(sizeof(SMCParam) == 80, "SMCParam layout");

enum { kSMCUserClient = 2, kCmdRead = 5, kCmdKeyAtIndex = 8, kCmdKeyInfo = 9 };

static io_connect_t conn;

static uint32_t k2u(const char *s) {
    return (uint32_t)(uint8_t)s[0] << 24 | (uint32_t)(uint8_t)s[1] << 16 | (uint32_t)(uint8_t)s[2] << 8 | (uint8_t)s[3];
}
static void u2k(uint32_t v, char *s) { s[0] = v >> 24; s[1] = v >> 16; s[2] = v >> 8; s[3] = v; s[4] = 0; }

static int call(SMCParam *in, SMCParam *out) {
    size_t n = sizeof(*out);
    kern_return_t kr = IOConnectCallStructMethod(conn, kSMCUserClient, in, sizeof(*in), out, &n);
    return kr != kIOReturnSuccess || out->result ? -1 : 0;
}

int smc_open(void) {
    io_service_t svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("AppleSMC"));
    if (!svc) return -1;
    kern_return_t kr = IOServiceOpen(svc, mach_task_self(), 0, &conn);
    IOObjectRelease(svc);
    return kr == kIOReturnSuccess ? 0 : -1;
}

void smc_close(void) {
    if (conn) IOServiceClose(conn);
    conn = 0;
}

int smc_info(const char *name, smc_key *out) {
    SMCParam in = {0}, res = {0};
    memset(out, 0, sizeof(*out));
    memcpy(out->name, name, 4);
    out->code = k2u(name);
    in.key = out->code;
    in.data8 = kCmdKeyInfo;
    if (call(&in, &res)) return -1;
    out->size = res.keyInfo.dataSize;
    u2k(res.keyInfo.dataType, out->type);
    return 0;
}

static int read_bytes(const smc_key *k, uint8_t out[32]) {
    SMCParam in = {0}, res = {0};
    in.key = k->code;
    in.keyInfo.dataSize = k->size;
    in.data8 = kCmdRead;
    if (call(&in, &res)) return -1;
    memcpy(out, res.bytes, 32);
    return 0;
}

int smc_read_flt(const smc_key *k, float *out) {
    uint8_t b[32];
    if (k->size != 4 || strcmp(k->type, "flt ") || read_bytes(k, b)) return -1;
    memcpy(out, b, 4);  // little-endian IEEE754 on Apple Silicon
    return 0;
}

int smc_read_u8(const smc_key *k, uint8_t *out) {
    uint8_t b[32];
    if (k->size != 1 || read_bytes(k, b)) return -1;
    *out = b[0];
    return 0;
}

int smc_count(uint32_t *n) {
    smc_key k;
    uint8_t b[32];
    if (smc_info("#KEY", &k) || read_bytes(&k, b)) return -1;
    *n = (uint32_t)b[0] << 24 | (uint32_t)b[1] << 16 | (uint32_t)b[2] << 8 | b[3];
    return 0;
}

int smc_key_at(uint32_t i, char out[5]) {
    SMCParam in = {0}, res = {0};
    in.data8 = kCmdKeyAtIndex;
    in.data32 = i;
    if (call(&in, &res)) return -1;
    u2k(res.key, out);
    return 0;
}
