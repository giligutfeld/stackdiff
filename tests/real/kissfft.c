// repo: mborgerding/kissfft de93ec32a1bed6360d6c37a71bea4d984394bb42
// sources: kiss_fft.c kiss_fftr.c
// include: .
// flags: -DFIXED_POINT=16
#include "real.h"
#include "kiss_fft.h"
#include "kiss_fftr.h"
static kiss_fft_cfg plan, odd; static kiss_fftr_cfg real; static kiss_fft_cpx in[128], out[128]; static kiss_fft_scalar line[128];
void t_plan(void) { for (int i = 0; i < 128; i++) in[i].r = line[i] = i % 16 * 1000; plan = kiss_fft_alloc(128, 0, 0, 0); odd = kiss_fft_alloc(105, 0, 0, 0); real = kiss_fftr_alloc(128, 0, 0, 0); check(plan && odd && real); }
void t_fft(void) { kiss_fft(plan, in, out); check(out[8].r || out[8].i); }
void t_fft_odd(void) { kiss_fft(odd, in, out); check(out[0].r); }
void t_fft_in_place(void) { kiss_fft(plan, in, in); check(in[0].r); }
void t_fftr(void) { kiss_fftr(real, line, out); check(out[8].r || out[8].i); }
