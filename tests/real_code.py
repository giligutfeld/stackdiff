#!/usr/bin/env python3
"""Check predictions for open-source libraries against the stack they need in QEMU.

Each tests/real/*.c exercises one project. Every t_* function in it is an entry
point; the stack limit register of an emulated Cortex-M33 tells, to 8 bytes, how
much stack it needs. Needs arm-none-eabi-gcc and qemu-system-arm.

Usage: tests/real_code.py SOURCES [-v] [-O2] [-mcpu=cortex-m3] [NAME ...]
SOURCES holds one checkout per project; missing ones are cloned.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from stackdiff.analyze import Analysis  # noqa: E402
from stackdiff.config import parse_config  # noqa: E402
from stackdiff.library import load  # noqa: E402

LINKER = """ENTRY(tests)
MEMORY
{
  FLASH (rx) : ORIGIN = 0x10000000, LENGTH = 4M
  RAM (rwx) : ORIGIN = 0x38000000, LENGTH = 4M
}
SECTIONS
{
  .text : { KEEP(*(.vectors)) *(.text*) *(.rodata*) } > FLASH
  .ARM.extab : { *(.ARM.extab*) } > FLASH
  .ARM.exidx : { __exidx_start = .; *(.ARM.exidx*) __exidx_end = .; } > FLASH
  .data : { *(.data*) } > RAM
  .bss : { *(.bss*) *(COMMON) } > RAM
  _stack_top = 0x383F0000;
}
"""
SPACE = 1 << 18


def header(text: str, key: str) -> list[str]:
    found = re.search(rf"^// {key}:(.*)$", text, re.M)
    return found[1].split() if found else []


def checkout(name: str, sources: Path, repo: str, commit: str) -> Path:
    folder = sources / name
    if not folder.exists():
        for command in (["init", "-q", str(folder)],
                        ["-C", str(folder), "fetch", "-q", "--depth", "1", f"https://github.com/{repo}", commit],
                        ["-C", str(folder), "checkout", "-q", "FETCH_HEAD"]):
            subprocess.run(["git", *command], check=True)
    return folder


def run(folder: Path, chosen: int, size: int) -> str:
    """Give one test this many bytes of stack; the ones before it have plenty."""
    result = subprocess.run(
        ["qemu-system-arm", "-M", "mps2-an505", "-nographic", "-semihosting", "-kernel", "p.elf",
         "-device", f"loader,addr=0x383F0000,data={chosen},data-len=4",
         "-device", f"loader,addr=0x383F0004,data={size},data-len=4"],
        cwd=folder, capture_output=True, text=True, timeout=120)
    return (result.stdout + result.stderr).strip()


def needed(folder: Path, chosen: int) -> int | str:
    """Smallest stack, in steps of 8 bytes, that this test runs with."""
    if (outcome := run(folder, chosen, SPACE - 8)) != "ok":
        return outcome
    low, high, guess = -1, SPACE // 8 - 1, 32
    while high - low > 1:
        middle = guess if low < guess < high else (low + high) // 2
        if run(folder, chosen, middle * 8) == "ok":
            high = middle
        else:
            low = middle
        guess *= 4
    return high * 8


def build(name: str, sources: Path, flags: list[str], folder: Path, runtime: Path, linker: str,
          extra: dict[str, str] | None = None, options: list[str] | None = None, more: list[Path] | None = None) -> list[str]:
    """Link one project's tests with a runtime into folder/p.elf. extra: generated files. Returns the tests' names."""
    text = (HERE / "real" / f"{name}.c").read_text()
    root = checkout(name, sources, *header(text, "repo"))
    if also := header(text, "also"):
        checkout(*also[:1], sources, *also[1:])
    names = re.findall(r"^void t_(\w+)\(void\)", text, re.M)
    (folder / "link.ld").write_text(linker)
    for file, content in (extra or {}).items():
        (folder / file).write_text(content)
    without = header(text, "without")
    files = [f for pattern in header(text, "sources") for f in sorted(root.glob(pattern)) if f.name not in without]
    base = ["arm-none-eabi-gcc", "-mthumb", "-w", "-ffunction-sections", "-fstack-usage", "-fcallgraph-info=su", *flags]
    include = [*header(text, "flags"), *(f"-I{root / i}" for i in header(text, "include")), f"-I{HERE / 'real'}"]
    (folder / "tests.c").write_text("".join(f"void t_{n}(void);\n" for n in names)
                                    + f"void (*const tests[])(void) = {{{', '.join('t_' + n for n in names)}, 0}};\n")
    jobs = [(f, folder / f"{number}_{f.stem}.o", include) for number, f in enumerate(files)]
    jobs += [(HERE / "real" / f"{name}.c", folder / "test.o", include), (folder / "tests.c", folder / "tests.o", [])]
    # libc needs the runtime's _sbrk, which link-time optimisation would drop too early.
    jobs += [(runtime, folder / "runtime.o", [*(options or []), "-fno-lto"])]
    jobs += [(f, folder / f"{f.stem}_.o", options or []) for f in more or []]
    with ThreadPoolExecutor(os.cpu_count()) as pool:
        for done in pool.map(lambda job: subprocess.run([*base, *job[2], "-c", str(job[0]), "-o", str(job[1])],
                                                        capture_output=True, text=True), jobs):
            if done.returncode:
                raise SystemExit(f"{name}: {done.stderr[:1500]}")
    linked = subprocess.run([*base, "-nostartfiles", "-T", "link.ld", "-Wl,--gc-sections",
                             *(str(out) for _, out, _ in jobs), "-o", "p.elf", "-lm"],
                            cwd=folder, capture_output=True, text=True)
    if linked.returncode:
        raise SystemExit(f"{name}: {linked.stderr[:1500]}")
    return names


def analyse(name: str, folder: Path) -> Analysis:
    facts = HERE / "real" / f"{name}.toml"
    config = parse_config(facts.read_text() if facts.exists() else "")
    config.libraries = ["p.elf"]
    return Analysis(load(folder, config), config)


def measure(name: str, sources: Path, flags: list[str]) -> list[dict]:
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        names = build(name, sources, flags, folder, HERE / "real" / "runtime.c", LINKER)
        analysis = analyse(name, folder)
        rows = []
        with ThreadPoolExecutor(os.cpu_count()) as pool:
            for test, stack in zip(names, pool.map(lambda i: needed(folder, i), range(len(names)))):
                depth = analysis.depth(f"t_{test}")
                unknown = sorted({(f.unknown.kind, f.unknown.function, f.unknown.detail) for f in depth.unknowns})
                rows.append({"project": name, "test": test, "predicted": depth.bytes, "needed": stack, "unknown": unknown})
    return rows


def main() -> int:
    options = [a for a in sys.argv[1:] if a.startswith("-")]
    sources, *names = [a for a in sys.argv[1:] if not a.startswith("-")]
    verbose, options = "-v" in options, [o for o in options if o != "-v"]
    if not any(o.startswith("-O") for o in options):
        options.append("-Os")
    if not any(o.startswith("-mcpu") for o in options):
        options += ["-mcpu=cortex-m33", "-mfloat-abi=hard", "-mfpu=fpv5-sp-d16"]
    rows = []
    for name in names or sorted(p.stem for p in (HERE / "real").glob("*.c") if p.stem != "runtime"):
        for row in measure(name, Path(sources).resolve(), options):
            rows.append(row)
            stack, known = row["needed"], not row["unknown"]
            row["wrong"] = type(stack) is not int or (known and stack > (row["predicted"] + 7) // 8 * 8)
            print(f"{name:12s} {row['test']:18s} predicted {row['predicted']:6d}{'' if known else ' + ?':4s} needed {stack}"
                  + (" WRONG" if row["wrong"] else ""), flush=True)
            if verbose and row["unknown"]:
                print(*(f"    {kind} {function} {detail}" for kind, function, detail in row["unknown"]), sep="\n")
    complete = [r for r in rows if not r["unknown"] and not r["wrong"]]
    exact = sum(r["predicted"] <= r["needed"] for r in complete)
    print(f"{len(rows)} entry points, {len(complete)} complete, {exact} of them exact, wrong: {sum(r['wrong'] for r in rows)}")
    if path := os.environ.get("REAL_JSON"):
        Path(path).write_text(json.dumps({"flags": options, "rows": rows}, indent=1))
    return any(r["wrong"] for r in rows)


if __name__ == "__main__":
    sys.exit(main())
