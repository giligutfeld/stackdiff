// repo: intel/tinycrypt cf24c907a61c01bc2c4e1ee0ae24457c27a840a2
// sources: lib/source/*.c
// include: lib/include
#include "real.h"
#include <tinycrypt/sha256.h>
#include <tinycrypt/hmac.h>
#include <tinycrypt/aes.h>
#include <tinycrypt/ccm_mode.h>
#include <tinycrypt/cbc_mode.h>
#include <tinycrypt/ctr_prng.h>
#include <tinycrypt/hmac_prng.h>
#include <tinycrypt/ecc.h>
#include <tinycrypt/ecc_dh.h>
#include <tinycrypt/ecc_dsa.h>
static uint8_t key[32] = {1, 2, 3}, text[64] = "sixteen byte blocks", out[128], back[64], digest[32], public[64], private[32], signature[64];
static struct tc_aes_key_sched_struct schedule; static struct tc_sha256_state_struct sha; static struct tc_hmac_state_struct mac; static struct tc_ccm_mode_struct ccm;
int default_CSPRNG(uint8_t *to, unsigned n) { static unsigned x = 7; while (n--) *to++ = x = x * 1103515245 + 12345 >> 3; return 1; }
void t_sha256(void) { tc_sha256_init(&sha); tc_sha256_update(&sha, text, 64); check(tc_sha256_final(digest, &sha)); }
void t_hmac(void) { tc_hmac_set_key(&mac, key, 32); tc_hmac_init(&mac); tc_hmac_update(&mac, text, 64); check(tc_hmac_final(digest, 32, &mac)); }
void t_aes(void) { tc_aes128_set_encrypt_key(&schedule, key); check(tc_aes_encrypt(out, text, &schedule)); }
void t_aes_decrypt(void) { tc_aes128_set_decrypt_key(&schedule, key); tc_aes_decrypt(back, out, &schedule); check(!memcmp(back, text, 16)); }
void t_cbc(void) { tc_aes128_set_encrypt_key(&schedule, key); check(tc_cbc_mode_encrypt(out, 80, text, 64, key, &schedule)); }
void t_ccm(void) { tc_ccm_config(&ccm, &schedule, key, 13, 16); check(tc_ccm_generation_encryption(out, 80, 0, 0, text, 64, &ccm)); }
void t_ccm_open(void) { check(tc_ccm_decryption_verification(back, 64, 0, 0, out, 80, &ccm) && !memcmp(back, text, 64)); }
void t_ctr_prng(void) { static TCCtrPrng_t state; tc_ctr_prng_init(&state, text, 48, 0, 0); check(tc_ctr_prng_generate(&state, 0, 0, out, 64) == 1); }
void t_hmac_prng(void) { static struct tc_hmac_prng_struct state; tc_hmac_prng_init(&state, text, 32); tc_hmac_prng_reseed(&state, text, 32, 0, 0); check(tc_hmac_prng_generate(out, 32, &state) == 1); }
void t_make_key(void) { uECC_set_rng(default_CSPRNG); check(uECC_make_key(public, private, uECC_secp256r1())); }
void t_sign(void) { check(uECC_sign(private, digest, 32, signature, uECC_secp256r1())); }
void t_verify(void) { check(uECC_verify(public, digest, 32, signature, uECC_secp256r1())); }
