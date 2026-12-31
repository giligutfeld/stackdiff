#!/usr/bin/env python3
"""Check whole FreeRTOS tasks: `init` on the image alone against what the tasks use in QEMU.

The tests of tests/real run as FreeRTOS tasks. A timer switches away from them at random
points, so that the kernel saves registers at every depth of their stacks. For each task, the
size that `init` finds must be the real one, and the use it predicts must not be below the
high-water mark. Needs arm-none-eabi-gcc and qemu-system-arm.

Usage: tests/freertos_check.py KERNEL SOURCES [-O2] [cm3|cm4f|cm33|cm33f ...] [NAME ...]
KERNEL is a checkout of FreeRTOS-Kernel; SOURCES is as in real_code.py.
"""

import json
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from real_code import HERE, LINKER, analyse, build

from stackdiff.init import starter

HANDLERS = "vPortSVCHandler", "xPortPendSVHandler", "xPortSysTickHandler"
V8 = "SVC_Handler", "PendSV_Handler", "SysTick_Handler"
FP = "-mfloat-abi=hard"
PORTS = {
    "cm3": ("mps2-an385", "ARM_CM3", ["-mcpu=cortex-m3"], 0x40000000, 8, HANDLERS),
    "cm4f": ("mps2-an386", "ARM_CM4F", ["-mcpu=cortex-m4", FP, "-mfpu=fpv4-sp-d16"], 0x40000000, 8, HANDLERS),
    "cm33": ("mps2-an505", "ARM_CM33_NTZ/non_secure", ["-mcpu=cortex-m33+nodsp"], 0x50000000, 3, V8),
    "cm33f": ("mps2-an505", "ARM_CM33_NTZ/non_secure", ["-mcpu=cortex-m33", FP, "-mfpu=fpv5-sp-d16"], 0x50000000, 3, V8),
}
LOW = LINKER.replace("0x10000000", "0").replace("0x38000000", "0x20000000").replace("0x383F0000", "0x203F0000")


def creator(names: list[str]) -> str:
    """A task for every test, which runs it once whenever it is told to."""
    lines = ['#include "FreeRTOS.h"', '#include "task.h"', "extern volatile unsigned interrupts, hits, go;",
             f"const unsigned tasks = {len(names)};"]
    for number, name in enumerate(names):
        lines.append(f"""void t_{name}(void);
static StackType_t stack_{name}[{16384 + number * 24}]; static StaticTask_t block_{name};
static void task_{name}(void *unused) {{
  for (;;) {{
    while (!go) {{}}
    unsigned start = interrupts;
    t_{name}();
    hits += interrupts - start;
    go = 0;
  }}
}}""")
    lines.append("void (*const all_tests[])(void) = {" + ", ".join(f"t_{name}" for name in names) + "};")
    lines.append("TaskHandle_t create(unsigned task, unsigned char **stack, unsigned *size) {\n  switch (task) {")
    for number, name in enumerate(names):
        lines.append(f"  case {number}: *stack = (void *)stack_{name}; *size = sizeof stack_{name}; return "
                     f'xTaskCreateStatic(task_{name}, "{name}", {16384 + number * 24}, 0, 1, stack_{name}, &block_{name});')
    return "\n".join([*lines, "  }\n  return 0;\n}\n"])


def measure(port: str, name: str, kernel: Path, sources: Path, level: str) -> list[dict]:
    machine, folder_name, cpu, timer, irq, handlers = PORTS[port]
    port_folder = kernel / "portable/GCC" / folder_name
    options = [f"-I{HERE / 'freertos'}", f"-I{HERE / 'real'}", f"-I{kernel / 'include'}", f"-I{port_folder}",
               f"-DTIMER_BASE={timer}", f"-DTIMER_IRQ={irq}", f"-DHARD_FLOAT={int(FP in cpu)}",
               *(f"-D{key}={value}" for key, value in zip(("SVC", "PENDSV", "SYSTICK"), handlers))]
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        text = (HERE / "real" / f"{name}.c").read_text()
        names = [line.split("(")[0][7:] for line in text.splitlines() if line.startswith("void t_")]
        (folder / "create.c").write_text(creator(names))
        kernel_files = [kernel / "tasks.c", kernel / "list.c", *sorted(port_folder.glob("port*.c")), folder / "create.c"]
        build(name, sources, [level, *cpu], folder, HERE / "freertos" / "runtime.c",
              LINKER if machine == "mps2-an505" else LOW, options=options, more=kernel_files)
        try:
            result = subprocess.run(["qemu-system-arm", "-M", machine, "-nographic", "-semihosting", "-icount", "shift=3",
                                     "-kernel", "p.elf"], cwd=folder, capture_output=True, text=True, timeout=1200)
            output = result.stdout + result.stderr
        except subprocess.TimeoutExpired as late:
            output = (late.stdout or b"").decode() + "timeout"
        lines = [line.split() for line in output.splitlines()]
        found = tomllib.loads(starter(str(folder), [])[0].replace("= ?", "= 0"))
        entries = {e["name"]: e for e in found["entry"]}
        analysis = analyse(name, folder)
        rows = []
        for number, test in enumerate(names):
            entry = entries.get(f"task_{test}", {})
            depth = analysis.depth(f"task_{test}", entry.get("overhead", 0), entry.get("fpu_overhead", 0))
            measured = lines[number] if number < len(lines) and len(lines[number]) == 3 else None
            rows.append({"port": port, "project": name, "test": test, "size": entry.get("budget"),
                         "predicted": depth.bytes, "complete": not depth.unknowns,
                         "real_size": int(measured[0]) if measured else None,
                         "note": {"F": " (test failed)", "n": " (never interrupted)"}.get(measured[2], "") if measured else "",
                         "measured": int(measured[1]) if measured else " ".join(lines[-1])})
        return rows


def main() -> int:
    level = next((a for a in sys.argv[1:] if a.startswith("-O")), "-Os")
    kernel, sources, *rest = [a for a in sys.argv[1:] if not a.startswith("-O")]
    ports = [a for a in rest if a in PORTS] or list(PORTS)
    names = [a for a in rest if a not in PORTS] or sorted(
        p.stem for p in (HERE / "real").glob("*.c") if p.stem != "runtime")
    rows = []
    for port in ports:
        for name in names:
            for row in measure(port, name, Path(kernel).resolve(), Path(sources).resolve(), level):
                measured = row["measured"]
                row["wrong"] = type(measured) is int and row["size"] is not None and (  # else: not found
                    row["size"] != row["real_size"] or row["complete"] and row["predicted"] < measured)
                rows.append(row)
                print(f"{port:6s}{name:12s} {row['test']:18s} size {row['size']} predicted {row['predicted']:6d}"
                      f"{'' if row['complete'] else ' + ?':4s} used {measured}{row['note']}" + (" WRONG" if row["wrong"] else ""), flush=True)
    ran = [r for r in rows if type(r["measured"]) is int]
    wrong = sum(r["wrong"] for r in rows)
    print(f"{len(rows)} tasks, {len(ran)} ran, {sum(r['size'] is not None for r in ran)} sizes found, "
          f"{sum(r['complete'] for r in ran)} predictions complete, wrong: {wrong}")
    if path := os.environ.get("TASKS_JSON"):
        Path(path).write_text(json.dumps(rows, indent=1))
    return wrong > 0


if __name__ == "__main__":
    sys.exit(main())
