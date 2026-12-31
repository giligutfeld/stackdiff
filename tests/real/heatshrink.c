// repo: atomicobject/heatshrink 7d419e1fa4830d0b919b9b6a91fe2fb786cf3280
// sources: heatshrink_encoder.c heatshrink_decoder.c
// include: .
#include "real.h"
#include "heatshrink_encoder.h"
#include "heatshrink_decoder.h"
static uint8_t plain[600], small[900], back[700]; static size_t size;
void t_encode(void) {
  for (int i = 0; i < 600; i++) plain[i] = "abcdef"[i * i % 11 % 6];
  heatshrink_encoder *e = heatshrink_encoder_alloc(8, 4); size_t in = 0, n; size = 0;
  while (in < 600) { heatshrink_encoder_sink(e, plain + in, 600 - in, &n); in += n; if (in == 600) heatshrink_encoder_finish(e);
    while (heatshrink_encoder_poll(e, small + size, sizeof small - size, &n) == HSER_POLL_MORE) size += n; size += n; }
  while (heatshrink_encoder_finish(e) == HSER_FINISH_MORE) { heatshrink_encoder_poll(e, small + size, sizeof small - size, &n); size += n; }
  heatshrink_encoder_free(e); check(size > 10); }
void t_decode(void) {
  heatshrink_decoder *d = heatshrink_decoder_alloc(64, 8, 4); size_t in = 0, out = 0, n;
  while (in < size) { heatshrink_decoder_sink(d, small + in, size - in, &n); in += n;
    while (heatshrink_decoder_poll(d, back + out, sizeof back - out, &n) == HSDR_POLL_MORE) out += n; out += n; }
  heatshrink_decoder_free(d); check(!memcmp(plain, back, 600)); }
