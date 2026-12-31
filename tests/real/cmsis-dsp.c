// repo: ARM-software/CMSIS-DSP 6c27d38bd524ad829e20b2f95d6e792bea6b9b52
// also: cmsis6 ARM-software/CMSIS_6 960b9c3e22ab12bac4634b3ec39552fd6c89cb20
// sources: Source/BasicMathFunctions/BasicMathFunctions.c Source/CommonTables/CommonTables.c Source/ComplexMathFunctions/ComplexMathFunctions.c Source/FastMathFunctions/FastMathFunctions.c Source/FilteringFunctions/FilteringFunctions.c Source/MatrixFunctions/MatrixFunctions.c Source/StatisticsFunctions/StatisticsFunctions.c Source/SupportFunctions/SupportFunctions.c Source/TransformFunctions/TransformFunctions.c
// include: Include PrivateInclude ../cmsis6/CMSIS/Core/Include
// flags: -DARM_MATH_LOOPUNROLL
#include "real.h"
#include "arm_math.h"
static float a[256], b[256], c[256], room[400]; static q15_t s[256], filtered[256], spare[300]; static q31_t w[256], v[256];
void t_rfft(void) { arm_rfft_fast_instance_f32 f; arm_rfft_fast_init_f32(&f, 128); for (int i = 0; i < 128; i++) a[i] = i % 8; arm_rfft_fast_f32(&f, a, b, 0); check(b[0] > 400); }
void t_cfft_q15(void) { for (int i = 0; i < 128; i++) s[i] = i % 8 * 2000; arm_cfft_instance_q15 f; arm_cfft_init_q15(&f, 64); arm_cfft_q15(&f, s, 0, 1); check(s[0]); }
void t_cfft_q31(void) { for (int i = 0; i < 128; i++) w[i] = i % 8 << 26; arm_cfft_instance_q31 f; arm_cfft_init_q31(&f, 64); arm_cfft_q31(&f, w, 0, 1); check(w[0]); }
void t_fir(void) { arm_fir_instance_f32 f; float taps[8] = {.1, .2, .3, .4}; arm_fir_init_f32(&f, 8, taps, room, 64); arm_fir_f32(&f, a, c, 64); }
void t_biquad(void) { arm_biquad_casd_df1_inst_f32 f; float k[5] = {1, .5, .2, .1, .1}, state[4]; arm_biquad_cascade_df1_init_f32(&f, 1, k, state); arm_biquad_cascade_df1_f32(&f, a, c, 64); }
void t_conv_q15(void) { arm_conv_opt_q15(s, 64, s + 64, 32, filtered, spare, spare + 150); }
void t_inverse(void) { float m[16] = {4, 1, 0, 2, 1, 3, 1, 0, 0, 1, 5, 1, 2, 0, 1, 6}, r[16]; arm_matrix_instance_f32 x = {4, 4, m}, y = {4, 4, r}; check(arm_mat_inverse_f32(&x, &y) == ARM_MATH_SUCCESS); }
void t_multiply_q15(void) { q15_t r[16], t[16]; arm_matrix_instance_q15 x = {4, 4, s}, y = {4, 4, s + 16}, z = {4, 4, r}; check(!arm_mat_mult_q15(&x, &y, &z, t)); }
void t_statistics(void) { float r; uint32_t i; for (i = 0; i < 128; i++) a[i] = i % 8; arm_std_f32(a, 128, &r); arm_max_f32(a, 128, &r, &i); check(r == 7); }
void t_sin(void) { check(arm_sin_q31(1 << 29) > 1 << 30); check(arm_sin_f32(1.5f) > .9f); }
void t_sort(void) { arm_sort_instance_f32 f; arm_sort_init_f32(&f, ARM_SORT_QUICK, ARM_SORT_ASCENDING); arm_sort_f32(&f, a, c, 128); check(c[0] <= c[127]); }
