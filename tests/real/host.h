// What the emulated programs need from outside: messages to QEMU and the system calls of newlib.
#include <string.h>
#include <sys/stat.h>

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
