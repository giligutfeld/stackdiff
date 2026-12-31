// Runs every t_* function on a stack of its own. The hardware stack limit of
// Armv8-M stops the chosen one if it needs more than the bytes it was given.
#include "host.h"

struct { unsigned chosen, bytes; } *const request = (void *)0x383F0000;
extern void (*const tests[])(void);
extern unsigned _stack_top;
static unsigned long long stack[1 << 15];

__attribute__((naked, noinline)) static void on_stack(void (*fn)(void), void *top, void *low) {
  __asm volatile(".syntax unified\n push {r4, lr}\n msr psplim, r2\n msr psp, r1\n mrs r4, control\n movs r3, #2\n orrs r3, r4\n"
                 " msr control, r3\n isb\n blx r0\n msr control, r4\n isb\n movs r0, #0\n"
                 " msr psplim, r0\n pop {r4, pc}");
}

static void Fault(void) {
  volatile unsigned *status = (void *)0xE000ED28;
  stop(*status & 1 << 20 ? "overflow\n" : "crash\n");
}

static void Reset(void) {
  volatile unsigned *access = (void *)0xE000ED88, *control = (void *)0xE000EF34;
  *access |= 0xF << 20;        // FPU on
  *control &= ~(3u << 30);     // without lazy stacking
  __asm volatile("dsb\n isb");
  char *top = (char *)(stack + (1 << 15));
  for (unsigned i = 0; tests[i] && i <= request->chosen; i++) {
    failed = 0;
    on_stack(tests[i], top, i == request->chosen ? top - request->bytes : (char *)stack);
    if (failed) stop("wrong result\n");
  }
  stop("ok\n");
}

__attribute__((section(".vectors"), used)) static void *const vectors[] = {
    &_stack_top, Reset, Fault, Fault, Fault, Fault, Fault};
