// repo: kmackay/micro-ecc d42483dbe7ea4c569a9f80772337c4eb067c7332
// sources: uECC.c
// include: .
// flags: -fomit-frame-pointer
#include "real.h"
#include "uECC.h"
static uint8_t private[32], public[64], shared[32], hash[32] = "0123456789abcdef", signature[64], packed[33];
static int random_bytes(uint8_t *to, unsigned n) { static unsigned x = 7; while (n--) *to++ = x = x * 1103515245 + 12345 >> 3; return 1; }
void t_make_key(void) { uECC_set_rng(random_bytes); check(uECC_make_key(public, private, uECC_secp256r1())); }
void t_sign(void) { check(uECC_sign(private, hash, 32, signature, uECC_secp256r1())); }
void t_verify(void) { check(uECC_verify(public, hash, 32, signature, uECC_secp256r1())); }
void t_shared_secret(void) { check(uECC_shared_secret(public, private, shared, uECC_secp256r1())); }
void t_compress(void) { uECC_compress(public, packed, uECC_secp256r1()); uint8_t again[64]; uECC_decompress(packed, again, uECC_secp256r1()); check(!memcmp(again, public, 64)); }
void t_secp256k1(void) { uint8_t p[64], s[32]; check(uECC_make_key(p, s, uECC_secp256k1())); }
