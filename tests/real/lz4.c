// repo: lz4/lz4 9ee3b8ac10430d2899160d578dc5c247abb5e5bd
// sources: lib/lz4.c lib/lz4hc.c lib/xxhash.c
// include: lib
#include "real.h"
#include "lz4.h"
#include "lz4hc.h"
#include "xxhash.h"
static char plain[3000], small[3200], back[3000]; static int size;
void t_compress(void) { for (int i = 0; i < 3000; i++) plain[i] = "stack usage "[i * i % 97 % 12]; size = LZ4_compress_default(plain, small, 3000, 3200); check(size > 0); }
void t_decompress(void) { check(LZ4_decompress_safe(small, back, size, 3000) == 3000 && !memcmp(plain, back, 3000)); }
void t_compress_high(void) { size = LZ4_compress_HC(plain, small, 3000, 3200, 9); check(size > 0); }
void t_compress_highest(void) { size = LZ4_compress_HC(plain, small, 3000, 3200, 12); check(size > 0); }
void t_decompress_partial(void) { check(LZ4_decompress_safe_partial(small, back, size, 100, 3000) >= 100); }
void t_xxh32(void) { check(XXH32(plain, 3000, 1)); }
void t_xxh64(void) { check(XXH64(plain, 3000, 1)); }
