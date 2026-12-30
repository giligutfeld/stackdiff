#!/usr/bin/env python3
"""Check 'stackdiff library' figures against stack use painted and read back in QEMU."""

import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fuzz  # noqa: E402
from stackdiff.library import measure  # noqa: E402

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
}
SOURCE = r"""
#include <string.h>
#include <stdlib.h>
volatile float f = 3.7f, g = 1.3f; volatile double d = 3.7, e = -1.3; volatile int sink, n = 37, k = 5;
volatile unsigned long long u = 0x123456789abcdULL, v = 0x12345; volatile long long l = -0x123456789abcdLL, m = 777;
char buf[128], src[64] = "abcabcabcabcabcabcabcabcabcabcabcabcabc";
extern unsigned _stack_top;
%s
#define STUB(name) int name(void) { return -1; }
STUB(_write) STUB(_close) STUB(_read) STUB(_lseek) STUB(_fstat) STUB(_isatty) STUB(_kill) STUB(_getpid) STUB(_exit)
void *_sbrk(int x) { return (void *)-1; }
static void semi(int op, const void *arg) {
  register int r0 __asm("r0") = op; register const void *r1 __asm("r1") = arg;
  __asm volatile("bkpt 0xab" : "+r"(r0) : "r"(r1) : "memory"); }
__attribute__((noinline, naked)) unsigned measure(void (*fn)(void)) {
  __asm volatile("push {r4, lr}\n mov r1, sp\n ldr r2, =2048\n sub r1, r1, r2\n mov r4, r1\n ldr r3, =0xa5b6c7d8\n"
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
                                    check=True).stdout.strip() for n in (libc, "libgcc.a")]
            library = measure(paths)
            names = list(CALLS)
            with tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                bodies = "\n".join(f"void t{i}(void) {{ {CALLS[n]}; }}" for i, n in enumerate(names))
                (folder / "t.c").write_text(SOURCE % (bodies, ", ".join(f"t{i}" for i in range(len(names)))))
                (folder / "link.ld").write_text(fuzz.LINKER)
                subprocess.run([*base, "-w", "-fstack-usage", "-fcallgraph-info=su", "-nostartfiles", "-T", "link.ld",
                                "-c", "t.c"], cwd=folder, check=True)
                subprocess.run([*base, "-nostartfiles", "-nodefaultlibs", "-T", "link.ld", "t.o", *paths, paths[0],
                                "-o", "p.elf"], cwd=folder, check=True)
                machine = "mps2-an386" if cpu == "cortex-m4" else "mps2-an385"
                run = subprocess.run(["qemu-system-arm", "-M", machine, "-nographic", "-semihosting", "-kernel",
                                      "p.elf"], cwd=folder, capture_output=True, text=True, timeout=60)
                measured = [int(x) for x in (run.stdout + run.stderr).split() if x.isdigit()]
                frames = {f.name: f.frame for f in fuzz.load_build(folder).functions.values()}
                called = {f.name: {e.target.split("::")[1] for e in f.edges}
                          for f in fuzz.load_build(folder).functions.values()}
            row = []
            for i, name in enumerate(names):
                if name not in called[f"t{i}"]:
                    continue  # this CPU does it in hardware
                identity = library.exported[name]
                claimed = None if library._unknowns([identity]) else library.best[identity][0]
                actual = measured[i] - frames[f"t{i}"]
                wrong = claimed is not None and actual > claimed
                bad += wrong
                row.append(f"{name}={'?' if claimed is None else claimed}/{actual}{' WRONG' if wrong else ''}")
            print(cpu, libc, "(claimed/measured)", *row)
    print("wrong:", bad)
    return bad > 0


if __name__ == "__main__":
    sys.exit(main())
