#!/usr/bin/env python3
"""Compare predictions with stack depth measured on an emulated Cortex-M.

Generates random C programs in which every call edge executes, runs them in
QEMU, and records the lowest SP seen. Needs arm-none-eabi-gcc and
qemu-system-arm. Usage: tests/fuzz.py [COUNT] [FIRST_SEED]
"""

import random
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from stackdiff.analyze import Analysis  # noqa: E402
from stackdiff.build import load_build  # noqa: E402
from stackdiff.config import parse_config  # noqa: E402
from stackdiff.diff import compare  # noqa: E402

RUNTIME = r"""
#include "fuzz.h"
volatile unsigned sp_min, sp_base; volatile int sink, zero;
extern unsigned _stack_top;
__attribute__((naked, noinline)) int launch(int (*fn)(int), int x) {
  __asm volatile("push {r4, lr}\n mov r2, r0\n mov r0, r1\n ldr r1, =sp_base\n mov r3, sp\n"
                 " str r3, [r1]\n ldr r1, =sp_min\n str r3, [r1]\n blx r2\n pop {r4, pc}\n .ltorg");
}
static void semi(int op, const void *arg) {
  register int r0 __asm("r0") = op; register const void *r1 __asm("r1") = arg;
  __asm volatile("bkpt 0xab" : "+r"(r0) : "r"(r1) : "memory");
}
int entry(int);
void Reset(void) {
  *(volatile unsigned *)0xE000ED88 = 0xF << 20;
  __asm volatile("dsb\n isb");
  launch(entry, 1);
  unsigned v = sp_base - sp_min; char out[12]; int i = 11; out[i] = 0;
  do { out[--i] = '0' + v % 10; v /= 10; } while (v);
  semi(4, out + i); semi(0x18, (void *)0x20026); for (;;) {}
}
__attribute__((section(".vectors"), used)) void *const vectors[] = {&_stack_top, Reset, Reset, Reset};
"""
HEADER = r"""
#pragma once
extern volatile unsigned sp_min; extern volatile int sink, zero;
#define NI __attribute__((noinline, noclone))
static inline __attribute__((always_inline)) void mark(void) {
  unsigned s; __asm volatile("mov %0, sp" : "=r"(s)); if (s < sp_min) sp_min = s;
}
"""
LINKER = """
ENTRY(Reset)
MEMORY
{
  FLASH (rx) : ORIGIN = 0x00000000, LENGTH = 256K
  RAM (rwx) : ORIGIN = 0x20000000, LENGTH = 256K
}
SECTIONS
{
  .text : { KEEP(*(.vectors)) *(.text*) *(.rodata*) } > FLASH
  .ARM.exidx : { *(.ARM.exidx*) } > FLASH
  .data : { *(.data*) } > RAM
  .bss : { *(.bss*) *(COMMON) } > RAM
  _stack_top = 0x20040000;
}
"""
CPUS = [["-mcpu=cortex-m0"], ["-mcpu=cortex-m3"], ["-mcpu=cortex-m4"],
        ["-mcpu=cortex-m4", "-mfloat-abi=hard", "-mfpu=fpv4-sp-d16"]]


def generate(rng: random.Random, bump: int | None):
    """Return ({file: source}, [(kind, function, value)]) with facts only the author knows."""
    plain = rng.random() < 0.4  # nothing needs assumptions, so the prediction must be exact
    count, units = rng.randint(4, 16), rng.randint(1, 4)
    bodies = {u: [] for u in range(units)}
    protos, config = [], []
    unit_of, static, level = {}, {}, {}
    for i in reversed(range(count)):
        unit_of[i] = rng.randrange(units) if i else 0
        static[i] = i > 0 and rng.random() < 0.3
    names = {i: f"f{i}" for i in range(count)}
    names[0] = "entry"
    # Give statics in different files the same name on purpose.
    taken = set()
    for i in range(1, count):
        if static[i] and (unit_of[i], "helper") not in taken and rng.random() < 0.6:
            names[i] = "helper"
            taken.add((unit_of[i], "helper"))
    calls = {0: []}
    for i in range(1, count):
        options = [p for p in range(i) if (not static[i] or unit_of[p] == unit_of[i])
                   and level.get(p, 0) < 7]
        if not options:
            static[i], names[i] = False, f"f{i}"
            options = [p for p in range(i) if level.get(p, 0) < 7]
        parents = rng.sample(options, min(len(options), rng.choice((1, 1, 2))))
        level[i] = 1 + max(level.get(p, 0) for p in parents)
        calls[i] = []
        for p in parents:
            calls[p].append(i)
    for i in reversed(range(count)):
        name, unit = names[i], unit_of[i]
        user = f"u{unit}.c:{name}"
        size = rng.choice((0, 0, 4, 12, 40, 130, 600)) + (64 if bump == i else 0)
        lines, kind = [], 1 if plain else rng.random()
        prefix = "static NI" if static[i] else "NI"
        if size:
            lines.append(f"volatile char b[{size}]; b[0] = x; b[{size - 1}] = x; x += b[0];")
        lines.append("mark();")
        if not plain and rng.random() < 0.15:
            lines.append("{ volatile float q = x; q = q * 1.5f; }")
        ordered = calls[i][:]
        rng.shuffle(ordered)
        tail = ordered and rng.random() < 0.5
        for number, c in enumerate(ordered):
            how = rng.random()
            if tail and number == len(ordered) - 1:
                lines.append(f"mark(); return {names[c]}(x);")
            elif how < 0.12 and not plain:
                lines.append(f"{{ int (*volatile p)(int) = {names[c]}; mark(); x += p(x); }}")
                config.append(("calls", user, f"u{unit_of[c]}.c:{names[c]}"))
            else:
                lines.append(f"mark(); x += {names[c]}(x);")
        if not tail:
            lines.append("mark(); sink = x; return x;")
        header = f"{prefix} int {name}(int x)"
        body = " ".join(lines)
        if i and kind < 0.06:
            n = rng.choice((8, 24, 64))
            body = f"volatile char v[zero + {n}]; v[0] = x; {body}"
            config.append(("dynamic", user, n))
        elif i and kind < 0.12:
            # A declared argument keeps the recursion from becoming a loop.
            body = f"static int left = 3; if (left-- > 0) {{ mark(); x += {name}(x); sink = x; }} left = 3; {body}"
            config.append(("recursion", user, 4))
        elif i and kind < 0.18:
            body = f'__asm volatile("sub sp, #32"); mark(); __asm volatile("add sp, #32"); {body}'
            config.append(("assembly", user, 32))
        protos.append((unit if static[i] else None, f"{header};"))
        if not static[i] and i and rng.random() < 0.15:
            other = rng.randrange(units)
            if other != unit:
                bodies[other].append(f"__attribute__((weak)) NI int {name}(int x) "
                                     "{ volatile char w[900]; w[0] = x; return w[0]; }")
        if not static[i] and i and rng.random() < 0.15:
            header = f"{prefix} int real_{name}(int x)"
            bodies[unit].append(f"{header} {{ {body} }}\nint {name}(int) __attribute__((alias(\"real_{name}\")));")
        else:
            bodies[unit].append(f"{header} {{ {body} }}")
    files = {}
    for u in range(units):
        visible = [p for where, p in protos if where is None or where == u]
        files[f"u{u}.c"] = "\n".join(['#include "fuzz.h"', *visible, *bodies[u]]) + "\n"
    return files, config


def compile_program(folder: Path, files: dict[str, str], flags: list[str], link: bool) -> None:
    folder.mkdir()
    for name, text in {**files, "runtime.c": RUNTIME, "fuzz.h": HEADER, "link.ld": LINKER}.items():
        (folder / name).write_text(text)
    for name in [*files, "runtime.c"]:
        extra = ["-fno-lto"] if name == "runtime.c" else []
        subprocess.run(["arm-none-eabi-gcc", *flags, *extra, "-mthumb", "-c", name, "-fstack-usage",
                        "-fcallgraph-info=su", "-ffreestanding"], cwd=folder, check=True)
    lto = "-flto" in flags
    if link or lto:
        subprocess.run(["arm-none-eabi-gcc", *flags, "-mthumb", "-nostartfiles", "-T", "link.ld",
                        *[f"{Path(n).stem}.o" for n in [*files, "runtime.c"]], "-lgcc", "-o", "p.elf",
                        *(["-fstack-usage", "-fcallgraph-info=su", "-save-temps"] if lto else [])],
                       cwd=folder, check=True)
    (folder / "runtime.ci").unlink()
    (folder / "runtime.o").unlink()


def assumptions(folder: Path, config: list) -> tuple[str, set[str]]:
    """Turn generator facts into config; also return what must be flagged without it."""
    build = load_build(folder)
    tables: dict[str, dict] = {}
    for kind, user, value in config:
        found = build.find(user) or build.find(user.replace(":", ":real_"))
        if not found:  # folded into an identical function
            continue
        target = found[0]
        name = f"{target.file}:{target.base_name}"
        table = tables.setdefault(name, {})
        if kind == "calls":
            callee = build.find(value) or build.find(value.replace(":", ":real_"))
            if not callee:
                tables["folded"] = {}
                continue
            table.setdefault("calls", []).append(f"{callee[0].file}:{callee[0].base_name}")
        elif kind == "recursion":
            table["recursion"] = value
        elif kind == "dynamic":
            table["frame"] = table.get("frame", target.frame) + (value + 15) // 8 * 8
        else:
            table["frame"] = table.get("frame", target.frame) + value
    text = '[[entry]]\nname = "entry"\n[assume."__aeabi_fmul"]\nstack = 32\n'
    text += '[assume."__aeabi_i2f"]\nstack = 32\n'
    if tables.pop("folded", None) is not None:
        text = "# folded\n" + text
    for name, table in tables.items():
        text += f'[assume."{name}"]\n' + "".join(
            f"{k} = {v if isinstance(v, int) else str(v).replace(chr(39), chr(34))}\n" for k, v in table.items())
    return text


def main() -> int:
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 50
    first = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    tally, failures = Counter(), 0
    for seed in range(first, first + count):
        rng = random.Random(seed)
        flags = [*rng.choice(CPUS), rng.choice(("-O0", "-Og", "-Os", "-O2", "-O3"))]
        flags += rng.choice(([], ["-ffunction-sections"]))
        flags += rng.choice(([], [], ["-flto"]))
        shape = rng.randrange(1 << 30)
        files, facts = generate(random.Random(shape), None)
        changed = rng.randrange(4)
        with tempfile.TemporaryDirectory() as temp:
            folder, head = Path(temp, "base"), Path(temp, "head")
            compile_program(folder, files, flags, True)
            machine = "mps2-an386" if "cortex-m4" in flags[0] else "mps2-an385"
            run = subprocess.run(["qemu-system-arm", "-M", machine, "-nographic", "-semihosting",
                                  "-kernel", "p.elf"], cwd=folder, capture_output=True, text=True, timeout=60)
            measured = int((run.stdout + run.stderr).strip().split()[-1])
            text = assumptions(folder, facts)
            config = parse_config(text)
            depth = Analysis(load_build(folder), config).depth("entry")
            # Withhold everything but the function-pointer targets, which make the rest reachable.
            only_calls = assumptions(folder, [f for f in facts if f[0] == "calls"])
            bare = Analysis(load_build(folder), parse_config(only_calls)).depth("entry")
            problems = []
            if measured > depth.bytes and not text.startswith("# folded"):
                problems.append(f"UNSOUND measured {measured} > predicted {depth.bytes}")
            if depth.unknowns and not text.startswith("# folded"):
                problems.append(f"unexpected unknowns {[f.unknown for f in depth.unknowns]}")
            wanted = {(k, u.split(":")[1]) for k, u, _ in facts if k != "calls"}
            flagged = {(f.unknown.kind, f.unknown.function.replace("real_", "")) for f in bare.unknowns}
            emitted = {f.base_name.replace("real_", "") for f in load_build(folder).functions.values()}
            wanted = {w for w in wanted if w[1] in emitted}  # identical functions get folded
            if missing := wanted - flagged:
                problems.append(f"not flagged: {missing}")
            if sum(s.bytes for s in depth.chain) != depth.bytes:
                problems.append("chain does not add up")
            files2, _ = generate(random.Random(shape), changed)
            compile_program(head, files2, flags, False)
            result = compare(folder, head, config).entries[0]
            if sum(c.delta for c in result.causes) != result.delta:
                problems.append("causes do not add up to delta")
            if not facts and "float" not in str(files) and measured != depth.bytes:
                problems.append("should have been exact")
            exact = measured == depth.bytes
            simple = not facts and "float" not in str(files)
            tally["exact" if exact else "over"] += 1
            tally["simple exact" if exact and simple else "simple over" if simple else "with assumptions"] += 1
            tally["largest overestimate"] = max(tally["largest overestimate"], depth.bytes - measured)
            if problems:
                print(f"seed {seed} {' '.join(flags)}: measured {measured} predicted {depth.bytes} {problems}")
            failures += bool(problems)
    print(dict(tally), f"failures: {failures}")
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
