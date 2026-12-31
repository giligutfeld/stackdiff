// repo: madler/zlib 3a4e51569cbdf19726935cd308e69d395d051935
// sources: adler32.c crc32.c compress.c uncompr.c deflate.c inflate.c inffast.c inftrees.c trees.c zutil.c infback.c
// include: .
// flags: -DMAX_WBITS=12 -DMAX_MEM_LEVEL=5
#include "real.h"
#include "zlib.h"
static unsigned char plain[5000], small[6000], back[5000]; static uLongf size = 6000, length = 5000;
void t_crc32(void) { for (int i = 0; i < 5000; i++) plain[i] = "deflate me"[i * i % 71 % 10]; check(crc32(0, plain, 5000)); }
void t_adler32(void) { check(adler32(1, plain, 5000)); }
void t_compress(void) { check(compress2(small, &size, plain, 5000, 9) == Z_OK); }
void t_uncompress(void) { check(uncompress(back, &length, small, size) == Z_OK && !memcmp(plain, back, 5000)); }
void t_compress_fast(void) { size = 6000; check(compress2(small, &size, plain, 5000, 1) == Z_OK); }
void t_store(void) { size = 6000; check(compress2(small, &size, plain, 5000, 0) == Z_OK); }
