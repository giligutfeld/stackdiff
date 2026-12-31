// repo: eyalroz/printf 679bb5537b313a594454f7898bd3efe39f27fd1e
// sources: src/printf/printf.c
// include: src
#include "real.h"
#include "printf/printf.h"
static char out[200]; static int written; static void put(char c, void *to) { written++; }
void putchar_(char c) { written++; }
void t_integer(void) { snprintf_(out, 200, "%d %08x", -42, 0xbeef); check(!strcmp(out, "-42 0000beef")); }
void t_float(void) { snprintf_(out, 200, "%.3f %e", 3.14159, 12345.678); check(!strncmp(out, "3.142", 5)); }
void t_long(void) { snprintf_(out, 200, "%lld %s %p", 1234567890123LL, "text", out); check(!strncmp(out, "1234567890123 text", 18)); }
void t_console(void) { printf_("%5d|%-8s|%c", 7, "ab", 'x'); check(written); }
void t_callback(void) { written = 0; fctprintf(put, 0, "%g", 0.5); check(written); }
