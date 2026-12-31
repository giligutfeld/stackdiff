// Runs every t_* function on a stack of its own. The hardware stack limit of
// Armv8-M stops the chosen one if it needs more than the bytes it was given.
#include <string.h>
#include <sys/stat.h>

struct { unsigned chosen, bytes; } *const request = (void *)0x383F0000;
extern void (*const tests[])(void);
extern unsigned _stack_top;
static unsigned long long stack[1 << 15];
static int failed;

static void semi(int op, const void *arg) {
  register int r0 __asm("r0") = op;
  register const void *r1 __asm("r1") = arg;
  __asm volatile("bkpt 0xab" : "+r"(r0) : "r"(r1) : "memory");
}

static void stop(const char *text) {
  semi(4, text);
  semi(0x18, (void *)0x20026);
  for (;;) {}
}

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

void real_check(int ok) { failed |= !ok; }

static char heap[1 << 20], *used = heap;
void *_sbrk(int size) {
  if (used + size > heap + sizeof heap) return (void *)-1;
  char *was = used;
  used += size;
  return was;
}
int _write(int file, const char *data, int size) { return size; }
int _read(int file, char *data, int size) { return 0; }
int _close(int file) { return 0; }
int _isatty(int file) { return 1; }
int _lseek(int file, int offset, int from) { return 0; }
int _fstat(int file, struct stat *info) { info->st_mode = S_IFCHR; return 0; }
int _open(const char *name, int flags, int mode) { return -1; }
int _kill(int process, int signal) { return -1; }
int _getpid(void) { return 1; }
int _unlink(const char *name) { return -1; }
int _link(const char *from, const char *to) { return -1; }
int _gettimeofday(void *time, void *zone) { return -1; }
int _times(void *buffer) { return -1; }
void _exit(int code) { stop("exit\n"); }
void _init(void) {}
void _fini(void) {}

__attribute__((section(".vectors"), used)) static void *const vectors[] = {
    &_stack_top, Reset, Fault, Fault, Fault, Fault, Fault};
