"""A first stackdiff.toml, written from an existing build."""

import json
import re
from pathlib import Path

from . import StackDiffError
from .analyze import Analysis
from .build import Function
from .config import Config
from .library import load

_ENTRIES = 40
_UNKNOWNS = 25
_INTERRUPT = re.compile(r"(?:Handler|_IRQ|_isr|_ISR)$|^isr_|^ISR_")
_GROUPS = (
    "# --- The main stack",
    "# --- Interrupt handlers",
    "# --- Used by address: tasks and callbacks",
    "# --- Used by nothing here: called from assembly, or unused",
)
_ANSWER = {
    "recursion": "recursion = ?   # most times it can be on the stack at once",
    "indirect": "calls = [\"?\"]   # every function the pointer can reach",
    "dynamic": "frame = ?       # largest frame in bytes, allocation included",
    "assembly": "frame = ?       # bytes it pushes itself; or stack = ? for it and everything it calls",
    "external": "stack = ?       # bytes for it and everything it calls",
}


def _quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _linked_images(root: Path) -> list[Path]:
    found = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        with path.open("rb") as file:
            start = file.read(20)
        if start[:6] == b"\x7fELF\x01\x01" and start[16:20] == b"\x02\x00\x28\x00":
            found.append(path)
    return found


def _name(analysis: Analysis, function: Function) -> str:
    try:
        analysis.build.find(function.label)
        return function.label
    except StackDiffError:
        return f"{function.scope or function.file}:{function.base_name}"


def starter(root: str, libraries: list[str]) -> tuple[str, str]:
    """Return the text of the config and a one-line summary."""
    images = [] if libraries else [p.relative_to(root).as_posix() for p in _linked_images(Path(root))]
    config = Config(libraries=libraries or (images if len(images) == 1 else []))
    analysis = Analysis(load(root, config), config)
    linker = analysis.build.linker
    roots = [f for f in analysis.roots()
             if len(images) != 1 or f.name in linker.exported or f.name in linker.private]
    if not roots:
        raise StackDiffError("found no function that nothing calls; list the entry points by hand")

    def group(function: Function) -> int:
        if function.name == "main":
            return 0
        if function.id in analysis.build.vectors or _INTERRUPT.search(function.name):
            return 1
        return 2 if function.id in analysis.build.taken else 3

    roots.sort(key=lambda f: (group(f), -analysis.best[f.id][0], f.label))
    lines = ["# Written by 'stackdiff init'. Every value here is a starting point to review.", ""]
    if libraries:
        lines += ["# Library functions are measured from these. Relative paths start at each build directory.",
                  f"libraries = [{', '.join(_quoted(p) for p in libraries)}]", ""]
    elif len(images) == 1:
        lines += ["# The linked image in each build directory: library functions are measured from it.",
                  f"libraries = [{_quoted(images[0])}]", ""]
    elif images:
        lines += ["# Several linked images were found. Name one to measure library functions.",
                  *(f"# libraries = [{_quoted(p)}]" for p in images[:10]), ""]
    else:
        lines += ["# Name the linked ELF, or libc.a and libgcc.a, to measure library functions.",
                  '# libraries = ["firmware.elf"]', ""]

    lines += ["# Functions that nothing calls directly. Keep main, tasks and interrupt handlers, delete the rest,",
              "# and set each budget to the size of the stack it runs on.", ""]
    blocked: dict[tuple[str, str], tuple[Function | None, str, int]] = {}
    complete, previous = 0, None
    for number, function in enumerate(roots):
        findings = analysis.unknowns([function.id])
        complete += not findings
        for finding in findings:
            key = finding.unknown.kind, finding.unknown.function
            place, _, count = blocked.get(key, (finding.function, "", 0))
            blocked[key] = place, finding.unknown.detail, count + 1
        if number >= _ENTRIES:
            continue
        if group(function) != previous:
            previous = group(function)
            lines += [_GROUPS[previous], ""]
        lines += ["[[entry]]", f"name = {_quoted(_name(analysis, function))}",
                  f"# budget = ?     # now {analysis.best[function.id][0]}{' + ?' if findings else ''}"]
        if previous == 1:
            lines.append("# overhead = 36  # exception frame if this stack is the one interrupted; 108 with FPU state")
        lines.append("")
    if len(roots) > _ENTRIES:
        lines += [f"# {len(roots) - _ENTRIES} more are listed by 'stackdiff roots'.", ""]

    ranked: dict[str, list[tuple[int, str, str]]] = {}
    for (kind, name), (place, detail, count) in sorted(blocked.items(), key=lambda b: (-b[1][2], b[0])):
        if kind in _ANSWER:
            about = f" {detail}" if detail and kind in ("indirect", "recursion") and detail != name else ""
            table = name if kind == "external" else _name(analysis, place)
            ranked.setdefault(table, []).append((count, kind, about))
    if ranked:
        lines += [f"# --- What makes totals incomplete, by how many of the {len(roots)} entry points it affects",
                  "# Uncomment what you know and replace every ?, most useful first.", ""]
    for table, answers in list(ranked.items())[:_UNKNOWNS]:
        lines += [f"# {count} affected: {kind}{about}"[:118] for count, kind, about in answers]
        lines += [f"# [assume.{_quoted(table)}]",
                  *dict.fromkeys(f"# {_ANSWER[kind]}" for _, kind, _ in answers), ""]
    if len(ranked) > _UNKNOWNS:
        lines += [f"# {len(ranked) - _UNKNOWNS} more affect fewer entry points.", ""]
    summary = (f"{len(roots)} entry points, {complete} complete, {len(ranked)} functions with unknowns"
               + (f"; library functions measured from {', '.join(config.libraries)}" if config.libraries else ""))
    return "\n".join(lines), summary
