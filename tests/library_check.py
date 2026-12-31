#!/usr/bin/env python3
"""Check figures measured from library code against stack use painted and read back in QEMU."""

import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fuzz  # noqa: E402
from stackdiff.analyze import Analysis  # noqa: E402
from stackdiff.config import Config  # noqa: E402
from stackdiff.library import load  # noqa: E402

CALLS = {
    "memcpy": "memcpy(buf + 1, src, n)", "memmove": "memmove(buf + 3, buf, n)", "memset": "memset(buf, 7, n)",
    "memcmp": "sink = memcmp(buf, src, n)", "strlen": "sink = strlen(src)", "strcpy": "strcpy(buf, src)",
    "strncmp": "sink = strncmp(buf, src, n)", "strcspn": "sink = strcspn(src, \"z\")",
    "strspn": "sink = strspn(src, \"abc\")", "atoi": "sink = atoi(\"1234\")",
    "__aeabi_fmul": "f = f * g", "__aeabi_fadd": "f = f + g", "__aeabi_fdiv": "f = f / g",
    "__aeabi_dmul": "d = d * e", "__aeabi_dadd": "d = d + e", "__aeabi_ddiv": "d = d / e",
    "__aeabi_i2f": "f = n", "__aeabi_i2d": "d = n", "__aeabi_d2iz": "sink = d",
    "__aeabi_uldivmod": "u = u / v", "__aeabi_ldivmod": "l = l / m", "__aeabi_idiv": "sink = n / k",
    "__aeabi_uidiv": "sink = (unsigned)n / (unsigned)k", "__aeabi_idivmod": "sink = n % k",
    "__aeabi_lmul": "u = u * v", "strtol": "sink = strtol(\"-77\", 0, 10)",
    "strstr": "sink = (int)strstr(src, \"cabd\")", "strchr": "sink = (int)strchr(src, 'z')",
    "strcat": "buf[0] = 0; strcat(buf, src)", "strncpy": "strncpy(buf, src, n)", "memchr": "sink = (int)memchr(src, 'q', n)",
    "qsort": "qsort(buf, 60, 2, order)", "rand": "sink = rand()", "malloc": "sink = (int)malloc(n)",
    "strtod": "d = strtod(\"1.5e3\", 0)", "sprintf": "sprintf(buf, \"%d %s\", n, src)", "sin": "d = sin(d)",
    "pow": "d = pow(3.1, 2.2)", "sqrtf": "f = sqrtf(g)", "expf": "f = expf(g)", "mktime": "sink = mktime(&when)",
    "strtok": "strcpy(buf, src); sink = (int)strtok(buf, \"b\")", "abs": "sink = abs(n)",
    "snprintf": "snprintf(buf, 90, \"%f\", d)", "sscanf": "sscanf(\"12 ab\", \"%d %s\", &sink, buf)",
    "printf": "printf(\"%d %s %f\\n\", n, src, d)", "puts": "puts(src)", "fputs": "fputs(src, stderr)",
    "fwrite": "fwrite(src, 1, n, stdout)", "fflush": "putchar('x'); fflush(0)", "fgets": "fgets(buf, 20, stdin)",
    "scanf": "scanf(\"%d %f\", &sink, &f)", "fopen": "FILE *file = fopen(\"a\", \"r+\"); fseek(file, 9, 0); fclose(file)",
    "fprintf": "fprintf(stderr, \"%5.2f %x\", d, n)", "raise": "raise(9)", "mbtowc": "mbtowc(&wide, src, 3)",
    "wctomb": "wctomb(buf, wide)", "__assert_func": "if (!setjmp(out)) __assert_func(\"file\", 7, \"f\", src)",
    "abort": "if (!setjmp(out)) abort()", "exit": "if (!setjmp(out)) exit(0)", "perror": "perror(src)",
}
SOURCE = r"""
#include <string.h>
#include <stdlib.h>
#include <stdio.h>
#include <math.h>
#include <time.h>
#include <signal.h>
#include <setjmp.h>
#include <assert.h>
jmp_buf out; wchar_t wide = L'a';
struct tm when = {1, 2, 3, 4, 5, 99};
volatile float f = 3.7f, g = 1.3f; volatile double d = 3.7, e = -1.3; volatile int sink, n = 37, k = 5;
volatile unsigned long long u = 0x123456789abcdULL, v = 0x12345; volatile long long l = -0x123456789abcdLL, m = 777;
char buf[128], src[64] = "abcabcabcabcabcabcabcabcabcabcabcabcabc";
extern unsigned _stack_top;
__attribute__((noinline)) int order(const void *a, const void *b) { return *(short *)a - *(short *)b; }
%s
#define STUB(name) int name(void) { return -1; }
STUB(_close) STUB(_isatty) STUB(_kill) STUB(_getpid) STUB(_lseek)
int _open(const char *name, int flags, int mode) { return 3; }
int _write(int file, char *data, int size) { return size; }
int _read(int file, char *data, int size) { memset(data, '1', size); return size; }
int _fstat(int file, void *info) { memset(info, 0, 8); return 0; }
void _exit(int code) { longjmp(out, 1); }
void _init(void) {}
void _fini(void) {}
char heap[16384], *top = heap;
void *_sbrk(int x) { char *was = top; if (top + x > heap + sizeof heap) return (void *)-1; top += x; return was; }
static void semi(int op, const void *arg) {
  register int r0 __asm("r0") = op; register const void *r1 __asm("r1") = arg;
  __asm volatile("bkpt 0xab" : "+r"(r0) : "r"(r1) : "memory"); }
__attribute__((noinline, naked)) unsigned measure(void (*fn)(void)) {
  __asm volatile("push {r4, lr}\n mov r1, sp\n ldr r2, =12288\n sub r1, r1, r2\n mov r4, r1\n ldr r3, =0xa5b6c7d8\n"
    "1: str r3, [r1]\n add r1, #4\n cmp r1, sp\n bne 1b\n blx r0\n ldr r3, =0xa5b6c7d8\n mov r1, r4\n"
    "2: ldr r2, [r1]\n add r1, #4\n cmp r2, r3\n beq 2b\n sub r1, #4\n mov r0, sp\n sub r0, r0, r1\n pop {r4, pc}\n .ltorg"); }
void Reset(void) {
  static void (*const fns[])(void) = {%s};
  for (unsigned i = 0; i < sizeof fns / 4; i++) {
    unsigned x = measure(fns[i]); char out[12]; int j = 10; out[j] = '\n'; out[11] = 0;
    do { out[--j] = '0' + x %% 10; x /= 10; } while (x);
    semi(4, out + j); }
  semi(0x18, (void *)0x20026); for (;;) {} }
__attribute__((section(".vectors"), used)) void *const vectors[] = {&_stack_top, Reset, Reset, Reset};
"""


def main() -> int:
    bad = 0
    for cpu in ("cortex-m0", "cortex-m3", "cortex-m4"):
        for libc in ("libc.a", "libc_nano.a"):
            base = ["arm-none-eabi-gcc", f"-mcpu={cpu}", "-mthumb", "-Os", "-fno-builtin"]
            paths = [subprocess.run([*base, f"-print-file-name={n}"], capture_output=True, text=True,
                                    check=True).stdout.strip() for n in (libc, "libgcc.a", "libm.a")]
            names = list(CALLS)
            with tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                bodies = "\n".join(f"void t{i}(void) {{ {CALLS[n]}; }}" for i, n in enumerate(names))
                (folder / "t.c").write_text(SOURCE % (bodies, ", ".join(f"t{i}" for i in range(len(names)))))
                (folder / "link.ld").write_text(fuzz.LINKER)
                subprocess.run([*base, "-w", "-fstack-usage", "-fcallgraph-info=su", "-nostartfiles", "-T", "link.ld",
                                "-c", "t.c"], cwd=folder, check=True)
                subprocess.run([*base, "-nostartfiles", "-nodefaultlibs", "-T", "link.ld", "-u", "_printf_float",
                                "-u", "_scanf_float", "-Wl,--defsym=__exidx_start=0,--defsym=__exidx_end=0", "t.o", *paths, *paths,
                                "-o", "p.elf"], cwd=folder, check=True)
                machine = "mps2-an386" if cpu == "cortex-m4" else "mps2-an385"
                run = subprocess.run(["qemu-system-arm", "-M", machine, "-nographic", "-semihosting", "-kernel",
                                      "p.elf"], cwd=folder, capture_output=True, text=True, timeout=60)
                measured = [int(x) for x in (run.stdout + run.stderr).split() if x.isdigit()]
                builds = {"archives": load(folder, Config(libraries=paths)),
                          "linked": load(folder, Config(libraries=["p.elf"]))}
            for kind, build in builds.items():
                called = {f.name: {e.target.split("::")[1] for e in f.edges} for f in build.functions.values()}
                analysis = Analysis(build, Config())
                row = []
                for i, name in enumerate(names):
                    if name not in called[f"t{i}"]:
                        continue  # this CPU does it in hardware
                    depth = analysis.depth(f"t{i}")
                    kinds = {u.unknown.kind for u in depth.unknowns}
                    wrong = measured[i] > depth.bytes and not kinds
                    bad += wrong
                    if "-v" in sys.argv and kinds:
                        print(cpu, libc, kind, name, *{f"{u.unknown.kind}:{u.unknown.function}:{u.unknown.detail}"
                                                       for u in depth.unknowns}, sep="\n    ")
                    row.append(f"{name}={depth.bytes}{'+?' if kinds else ''}/{measured[i]}{' WRONG' if wrong else ''}")
                print(cpu, libc, kind, "(predicted/measured)", *row)
    print("wrong:", bad)
    return bad > 0


if __name__ == "__main__":
    sys.exit(main())
