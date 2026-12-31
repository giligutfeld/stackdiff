#!/usr/bin/env python3
"""Checks where calls through pointers go, against what an emulated Cortex-M does.

QEMU logs the registers at every call and jump through a register, which are found with objdump. Whatever
such a call reaches must be among the targets that stackdiff took from the machine code, if it claims to know them.

    python tests/callbacks_check.py [PROGRAMS] [SEED]              random programs that pass callbacks around
    python tests/callbacks_check.py --real SOURCES [FLAG] [NAME]   the open-source projects of real_code.py
"""

import random
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
from fuzz import CPUS, compile_program  # noqa: E402
from stackdiff.analyze import Analysis  # noqa: E402
from stackdiff.config import parse_config  # noqa: E402
from stackdiff.elf import parse_object  # noqa: E402
from stackdiff.library import load  # noqa: E402

LEVELS = ("-O0",), ("-Og",), ("-Os",), ("-O2",), ("-O3",), ("-Os", "-flto"), ("-O2", "-flto")
HEADER = """typedef struct drv drv; typedef int (*cb)(int); typedef int (*cb2)(const drv *);
struct drv { int id; cb out, in; const drv *next; };
extern cb hook; extern drv ram; extern volatile unsigned left;
/* Like mark(), which would look as if it gave away the address of the stack. */
static inline __attribute__((always_inline)) void look(void) {
  unsigned s; __asm volatile("mrs %0, msp" : "=r"(s)); if (s < sp_min) sp_min = s;
}
"""
_CONDITIONS = {
    "eq": lambda n, z, c, v: z, "ne": lambda n, z, c, v: not z, "cs": lambda n, z, c, v: c, "cc": lambda n, z, c, v: not c,
    "mi": lambda n, z, c, v: n, "pl": lambda n, z, c, v: not n, "vs": lambda n, z, c, v: v, "vc": lambda n, z, c, v: not v,
    "hi": lambda n, z, c, v: c and not z, "ls": lambda n, z, c, v: not c or z, "ge": lambda n, z, c, v: n == v,
    "lt": lambda n, z, c, v: n != v, "gt": lambda n, z, c, v: not z and n == v, "le": lambda n, z, c, v: z or n != v,
}


def generate(rng: random.Random) -> tuple[dict[str, str], bool]:
    """Sources, and whether it is certain where every call through a pointer goes."""
    units = rng.randint(1, 3)
    tame = rng.random() < 0.5  # every target follows from constants
    callbacks = [f"c{n}" for n in range(rng.randint(3, 7))]
    readers = [f"r{n}" for n in range(rng.randint(1, 2))]  # callbacks that are given a driver
    drivers = [f"d{n}" for n in range(rng.randint(1, 4))]
    forwarders = []
    protos = [f"NI int {n}(int);" for n in callbacks] + [f"NI int {n}(const drv *);" for n in readers]
    protos += [f"extern const drv {d};" for d in drivers]
    protos += ["NI const drv *get(void);", "NI cb pick(int);", "NI void set(drv *, cb);", "NI void set_in(cb *, cb);"]
    bodies: dict[int, list[str]] = defaultdict(list)

    def spend() -> str:
        size = rng.choice((0, 0, 4, 40, 130))
        return f"volatile char b[{size}]; b[0] = x; b[{size - 1}] = x; x += b[0]; " if size else ""

    for name in callbacks:
        bodies[rng.randrange(units)].append(f"NI int {name}(int x) {{ {spend()} look(); return sink = x + {rng.randrange(99)}; }}")
    for name in readers:
        use = rng.choice(("x = d->id;", "x = d->out(d->id);", "x = d->next ? d->next->in(1) : 2;"))
        if tame and rng.random() < 0.7:  # what is given to a callback cannot be told
            use = "x = d->id;"
        bodies[rng.randrange(units)].append(f"NI int {name}(const drv *d) {{ int x = 0; {spend()} look(); {use} return sink = x; }}")
    for number, name in enumerate(drivers):
        follow = f"&{rng.choice(drivers[:number])}" if number and rng.random() < 0.6 else "0"
        bodies[rng.randrange(units)].append(f"const drv {name} = {{ {number}, {rng.choice(callbacks)}, {rng.choice(callbacks)}, {follow} }};")
    bodies[rng.randrange(units)].append(f"NI const drv *get(void) {{ return &{rng.choice(drivers)}; }}")
    bodies[rng.randrange(units)].append(f"NI cb pick(int x) {{ return x > {rng.randrange(3)} ? {rng.choice(callbacks)} : {rng.choice(callbacks)}; }}")
    bodies[rng.randrange(units)].append("NI void set(drv *d, cb p) { d->out = p; sink = d->id; } NI void set_in(cb *d, cb p) { *d = p; }")
    bodies[0].append(f"cb hook = {rng.choice(callbacks)}; drv ram = {{ 1, {rng.choice(callbacks)}, {rng.choice(callbacks)}, 0 }};"
                     "volatile unsigned left;")

    def value(kind: str, own: dict[str, list[str]]) -> str:
        """An expression of this type: usually something this function was given."""
        given, roll = own.get(kind, []), rng.random()
        if kind == "int":
            return rng.choice(("x", "x + 1", "3", "sink"))
        if given and roll < 0.6:
            return rng.choice(given)
        if tame:
            if kind == "cb" and own.get("const drv *") and rng.random() < 0.5:
                return f"{rng.choice(own['const drv *'])}->out"
            return {"cb": rng.choice(callbacks), "cb2": rng.choice(readers), "const drv *": rng.choice([f"&{rng.choice(drivers)}"] * 3 + ["get()"])}[kind]
        if kind == "cb":
            options = [rng.choice(callbacks)] * 3 + ["hook", "ram.out", "local.out", "local.in"] + [f"(x & 1 ? {rng.choice(callbacks)} : {rng.choice(given or callbacks)})",
                                                     "hook", "ram.out", "pick(x)", f"((cb)((unsigned){rng.choice(callbacks)} + zero))"]
            options += [f"{rng.choice(own['const drv *'])}->{rng.choice(('out', 'in'))}"] * 4 if own.get("const drv *") else []
            return rng.choice(options)
        if kind == "cb2":
            return rng.choice(readers)
        return rng.choice([f"&{rng.choice(drivers)}"] * 6 + ["get()", "&ram", "&local", "&local"])

    def body(own: dict[str, list[str]], below: list) -> str:
        lines = [spend(), "look();"]
        if tame:
            pass
        elif rng.random() < 0.4:
            lines.append("drv local = ram;")
            lines.append(f"local.out = {value('cb', own)}; local.in = {value('cb', own)};")
            if rng.random() < 0.4:
                lines.append(f"if (x & 2) local.in = {value('cb', own)};")
            lines.append(rng.choice(("", "if (zero) sink = (int)&local;", f"set(&local, {value('cb', own)});",
                                     f"set_in(&local.in, {value('cb', own)});", f"if (x & 1) set(&local, {value('cb', own)});")))
            lines.append(rng.choice(("", "x += local.out(x);", "x += local.in(x);")))
        else:
            lines.append("drv local = ram;")
        for _ in range(rng.randint(1, 3)):
            roll = rng.random()
            if roll < 0.35 or not below:
                own_call = "(local.in == hook ? local.out : local.in)" if not tame and rng.random() < 0.2 else value("cb", own)
                call = f"{own_call}(x)" if roll < 0.28 else f"{value('cb2', own)}({value('const drv *', own)})"
            else:
                target, kinds = rng.choice(below)
                call = f"{target}({', '.join(value(k, own) for k in kinds)})"
            lines.append(rng.choice((f"x += {call};", f"x += {call};", f"if (x & {rng.choice((1, 2))}) x += {call};",
                                     f"for (int i = 0; i < 2; i++) x += {call};", f"x ^= {call}; look();")))
        if not tame and rng.random() < 0.4:
            lines.append(rng.choice((f"hook = {value('cb', own)};", f"ram.out = {value('cb', own)};", f"set(&ram, {value('cb', own)});",
                                     f"set_in(&hook, {value('cb', own)});")))
        if below and rng.random() < 0.4:
            target, kinds = rng.choice(below)
            lines.append(f"return {target}({', '.join(value(k, own).replace('&local', '&ram') for k in kinds)});")
        lines.append("return sink = x;")
        return " ".join(filter(None, lines))

    for number in range(rng.randint(2, 7)):
        kinds = ["int", rng.choice(("cb", "cb", "const drv *")), *rng.choices(("int", "cb", "const drv *", "cb2"), k=rng.randint(0, 4))]
        rng.shuffle(kinds)
        own: dict[str, list[str]] = defaultdict(list)
        parameters = []
        for place, kind in enumerate(kinds):
            name = "x" if kind == "int" and "x" not in own["int"] else f"p{place}"
            own[kind].append(name)
            parameters.append(f"{kind} {name}")
        name, unit = f"f{number}", rng.randrange(units)
        head = f"{rng.choice(('NI', 'NI', '__attribute__((noipa))', ''))} int {name}({', '.join(parameters)})"
        text = body(own, forwarders[-3:])
        if rng.random() < 0.15:  # recursion hands its arguments on
            again = ", ".join(rng.choice(own[k]) for k in kinds)
            text = f"if (left && left--) x += {name}({again}); {text}"
        protos.append(head + ";")
        bodies[unit].append(f"{head} {{ {text} }}")
        forwarders.append((name, kinds))
    calls = []
    for target, kinds in rng.sample(forwarders, rng.randint(1, len(forwarders))) + forwarders[-1:]:
        arguments = ", ".join(value(k, {}).replace("&local", "&ram") for k in kinds)
        if not tame and rng.random() < 0.3:  # someone else can call it with anything
            calls.append(f"{{ int (*volatile p)({', '.join(kinds)}) = {target}; left = 2; x += p({arguments}); }}")
        else:
            calls.append(f"left = 2; x += {target}({arguments});")
    bodies[0].append(f"int entry(int x) {{ look(); drv local = ram; for (int round = 0; round < 4; round++) {{ x = round; {' '.join(calls)} }} return x; }}")
    start = "\n".join(['#include "fuzz.h"', HEADER, *protos])
    return {f"u{unit}.c": start + "\n" + "\n".join(bodies[unit]) + "\n" for unit in range(units)}, tame


def sites(elf: Path) -> dict[int, tuple[str, str, int]]:
    """By address: the register of each call or jump through one, its condition, and the function it is in."""
    text = subprocess.run(["arm-none-eabi-objdump", "-d", str(elf)], capture_output=True, text=True, check=True).stdout
    found, function = {}, 0
    for line in text.splitlines():
        if match := re.match(r"([0-9a-f]+) <", line):
            function = int(match[1], 16)
        elif match := re.match(r"\s*([0-9a-f]+):\s+[0-9a-f ]+\tbl?x(\w\w)?(?:\.n)?\s+(r\d+|ip|sl|fp)", line):
            register = {"ip": "r12", "sl": "r10", "fp": "r11"}.get(match[3], match[3])
            found[int(match[1], 16)] = (f"R{int(register[1:]):02d}", match[2] or "", function)
    return found


def observed(folder: Path, elf: str, machine: str, places: dict[int, tuple[str, str, int]], more: list[str] = ()) -> tuple[dict[int, set[int]], str]:
    """By function address: what its calls through pointers reached. Also the program's output."""
    reached: dict[int, set[int]] = defaultdict(set)
    if not places:
        places = {0: ("R00", "", 0)}
    log = folder / f"trace{abs(hash(tuple(more)))}"
    run = subprocess.run(["qemu-system-arm", "-M", machine, "-nographic", "-semihosting", "-kernel", elf, *more,
                          "-accel", "tcg,one-insn-per-tb=on", "-d", "exec,cpu,nochain", "-D", str(log),
                          "-dfilter", ",".join(f"{a:#x}+1" for a in places)], cwd=folder, capture_output=True, text=True, timeout=900)
    site = None
    with log.open() as lines:
        for line in lines:
            if line.startswith("Trace"):
                site, registers = places.get(int(line.split("/")[1], 16)), {}
            elif line.startswith("R"):
                registers.update(re.findall(r"(R\d\d)=([0-9a-f]{8})", line))
            elif line.startswith("XPSR") and site:
                bits = int(line[5:13], 16)
                flags = [bool(bits >> n & 1) for n in (31, 30, 29, 28)]
                if not site[1] or _CONDITIONS[site[1]](*flags):
                    reached[site[2]].add(int(registers[site[0]], 16) & ~1)
    log.unlink()
    return reached, (run.stdout + run.stderr).strip()


def judge(elf: Path, reached: dict[int, set[int]], places: dict) -> tuple[Counter, list[str]]:
    obj, tally, wrong = parse_object(elf.read_bytes(), split_names=True), Counter(), []
    names = {address & ~1: label for label, address in obj.addresses.items()}
    for function in {f for _, _, f in places.values()}:
        if function not in names:
            continue
        targets = obj.image.targets(function)
        tally["functions"] += 1
        if targets is None:
            tally["unknown"] += 1
            continue
        tally["proven"] += 1
        targets = {t & ~1 for t in targets}
        if stray := reached.get(function, set()) - targets - {0}:
            wrong.append(f"{names[function]} reached {[names.get(t, hex(t)) for t in stray]}, not only {[names.get(t, hex(t)) for t in targets]}")
        elif function not in reached:
            tally["proven, did not run"] += 1
        else:
            tally["proven, all targets ran" if targets == reached[function] else "proven, some targets did not run"] += 1
    return tally, wrong


def program(seed: int, cpu: list[str], level: tuple[str, ...]) -> tuple[Counter, list[str]]:
    (files, tame), flags = generate(random.Random(seed)), [*cpu, *level, "-w"]
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp, "p")
        compile_program(folder, files, flags, True)
        places = sites(folder / "p.elf")
        machine = "mps2-an386" if "cortex-m4" in cpu[0] else "mps2-an385"
        reached, output = observed(folder, "p.elf", machine, places)
        tally, wrong = judge(folder / "p.elf", reached, places)
        config = parse_config('libraries = ["p.elf"]\n[[entry]]\nname = "entry"\n')
        depth = Analysis(load(folder, config), config).depth("entry")
        measured = int(output.split()[-1])
        kinds = {f.unknown.kind for f in depth.unknowns}
        tally["programs"] += 1
        tally["clear programs"] += tame
        tally["clear programs with an unknown callback"] += tame and "indirect" in kinds
        if not kinds:
            tally["complete programs"] += 1
            tally["exact programs"] += measured == depth.bytes
        if not kinds and measured > depth.bytes:
            wrong.append(f"needs {measured} bytes, not {depth.bytes}")
        if kinds - {"indirect", "recursion"}:
            wrong.append(f"unexpected unknowns {kinds}")
        return tally, wrong


def real(name: str, sources: Path, flags: list[str]) -> tuple[Counter, list[str]]:
    import real_code
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        names = real_code.build(name, sources, flags, folder, HERE / "real" / "runtime.c", real_code.LINKER)
        places, reached = sites(folder / "p.elf"), defaultdict(set)
        for chosen in range(len(names)):
            more = ["-device", f"loader,addr=0x383F0000,data={chosen},data-len=4",
                    "-device", f"loader,addr=0x383F0004,data={real_code.SPACE - 8},data-len=4"]
            for function, targets in observed(folder, "p.elf", "mps2-an505", places, more)[0].items():
                reached[function] |= targets
        return judge(folder / "p.elf", reached, places)


def main() -> int:
    if sys.argv[1:2] == ["--real"]:
        sources, *rest = sys.argv[2:]
        flags = [a for a in rest if a.startswith("-")] or ["-Os"]
        if not any(f.startswith("-mcpu") for f in flags):
            flags += ["-mcpu=cortex-m33", "-mfloat-abi=hard", "-mfpu=fpv5-sp-d16"]
        names = [a for a in rest if not a.startswith("-")] or sorted(p.stem for p in (HERE / "real").glob("*.c") if p.stem != "runtime")
        jobs = [(name, (lambda n=name: real(n, Path(sources).resolve(), flags))) for name in names]
    else:
        count, first = (int(a) for a in (*sys.argv[1:], *("50", "0")[len(sys.argv) - 1:]))
        jobs = [(f"seed {seed} {' '.join((*cpu, *level))}", (lambda s=seed, c=cpu, l=level: program(s, c, l)))
                for seed in range(first, first + count) for cpu in CPUS for level in LEVELS]
    total, failures = Counter(), 0
    with ThreadPoolExecutor(2) as pool:
        for (label, _), (tally, wrong) in zip(jobs, pool.map(lambda job: job[1](), jobs)):
            total += tally
            failures += len(wrong)
            for text in wrong:
                print(f"{label}: WRONG {text}", flush=True)
            if len(jobs) <= 40:
                print(label, dict(tally), flush=True)
    print(dict(total), f"wrong: {failures}")
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
