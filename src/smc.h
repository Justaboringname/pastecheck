// AppleSMC reader with cached key info: one IOConnect call per read (adapted from smc.c of fanctl (https://github.com/Justaboringname/fanctl)).
#pragma once
#include <stdint.h>

typedef struct {
    char name[5];
    uint32_t code;   // four-char key as big-endian u32
    uint32_t size;
    char type[5];    // "flt " for Apple Silicon temperatures
} smc_key;

int smc_open(void);
void smc_close(void);
int smc_count(uint32_t *n);
int smc_key_at(uint32_t i, char out[5]);
int smc_info(const char *name, smc_key *out);        // 0 ok, -1 no such key
int smc_read_flt(const smc_key *k, float *out);      // 0 ok; needs type "flt " and size 4
int smc_read_u8(const smc_key *k, uint8_t *out);
