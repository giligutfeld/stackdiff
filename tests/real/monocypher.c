// repo: LoupVaillant/Monocypher 00264d3760640524f3a542d5f14d514169ac4471
// sources: src/monocypher.c src/optional/monocypher-ed25519.c
// include: src src/optional
#include "real.h"
#include "monocypher.h"
#include "monocypher-ed25519.h"
static uint8_t key[32] = {1, 2, 3}, nonce[24], mac[16], text[200] = "attack at dawn", sealed[200], opened[200];
static uint8_t hash[64], other[32], shared[32], secret[64], public[32], signature[64];
static uint64_t work[8 * 128];

void t_chacha20(void) { crypto_chacha20_djb(sealed, text, 200, key, nonce, 0); }
void t_poly1305(void) { crypto_poly1305(mac, text, 200, key); }
void t_lock(void) { crypto_aead_lock(sealed, mac, key, nonce, 0, 0, text, 200); }
void t_unlock(void) { check(!crypto_aead_unlock(opened, mac, key, nonce, 0, 0, sealed, 200) && !memcmp(text, opened, 200)); }
void t_blake2b(void) { crypto_blake2b(hash, 64, text, 200); }
void t_sha512(void) { crypto_sha512(hash, text, 200); }
void t_x25519(void) { crypto_x25519_public_key(other, key); crypto_x25519(shared, key, other); }
void t_argon2(void) {
  crypto_argon2_config config = {CRYPTO_ARGON2_ID, 8, 1, 1};
  crypto_argon2_inputs inputs = {text, key, 14, 16};
  crypto_argon2(hash, 32, work, config, inputs, crypto_argon2_no_extras); }
void t_eddsa_key_pair(void) { uint8_t seed[32] = {7}; crypto_eddsa_key_pair(secret, public, seed); }
void t_eddsa_sign(void) { crypto_eddsa_sign(signature, secret, text, 200); }
void t_eddsa_check(void) { check(!crypto_eddsa_check(signature, public, text, 200)); }
void t_ed25519_sign(void) { uint8_t seed[32] = {9}; crypto_ed25519_key_pair(secret, public, seed); crypto_ed25519_sign(signature, secret, text, 200); }
void t_ed25519_check(void) { check(!crypto_ed25519_check(signature, public, text, 200)); }
void t_elligator(void) { uint8_t seed[32] = {5}; crypto_elligator_key_pair(hash, secret, seed); }
