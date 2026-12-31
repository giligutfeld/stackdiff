"""A first stackdiff.toml, written from an existing build."""

import json
import re
from collections import Counter
from pathlib import Path

from . import StackDiffError
from .analyze import Analysis, Finding
from .build import Function
from .config import Assumption, Config
from .library import load
from .newlib import ASSERT

_ENTRIES = 40
_UNKNOWNS = 25
_SITES = 12  # pointer calls one answer can sensibly cover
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


def _merged(blocked: dict) -> dict[tuple[str, str], tuple[Function | None, str, int]]:
    """Ask once about pointers whose calls were inlined into several functions of a file."""
    callers: dict[str, list[tuple[str, str]]] = {}
    for (kind, name), (finding, _) in blocked.items():
        if kind == "indirect" and finding.function:
            callers.setdefault(finding.function.scope or finding.function.file, []).append((kind, name))
    result = {key: (finding.function, finding.unknown.detail, len(roots)) for key, (finding, roots) in blocked.items()}
    for file, keys in callers.items():
        sites = Counter(site for key in keys for site in blocked[key][0].sites)
        if max(sites.values()) > 1 and len(sites) <= _SITES:
            places = sorted({re.sub(r"^.*[/\\]|:\d+$", "", site) for site in sites})
            places = ", ".join(places[:3]) + (f" and {len(places) - 3} more" if len(places) > 3 else "")
            affected = set().union(*(blocked[key][1] for key in keys))
            for key in keys:
                del result[key]
            result["indirect", f"{file}:*"] = None, f"at {places}, inlined into {len(keys)} functions", len(affected)
    return result


def starter(root: str, libraries: list[str]) -> tuple[str, str]:
    """Return the text of the config and a one-line summary."""
    images = [] if libraries else [p.relative_to(root).as_posix() for p in _linked_images(Path(root))]
    config = Config(libraries=libraries or (images if len(images) == 1 else []))
    build = load(root, config)
    asserts = f"external::{ASSERT}" in build.functions
    if asserts:
        config.assume[ASSERT] = Assumption(stack=0)
    analysis = Analysis(build, config)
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

    if asserts:
        lines += ["# A failed assertion ends the program, so the stack it needs to print its message is left out.",
                  "# Delete this to count it.", f"[assume.{ASSERT}]", "stack = 0", ""]
    lines += ["# Functions that nothing calls directly. Keep main, tasks and interrupt handlers, delete the rest,",
              "# and set each budget to the size of the stack it runs on.", ""]
    blocked: dict[tuple[str, str], tuple[Finding, set[int]]] = {}
    complete, previous = 0, None
    for number, function in enumerate(roots):
        findings = analysis.unknowns([function.id])
        complete += not findings
        for finding in findings:
            blocked.setdefault((finding.unknown.kind, finding.unknown.function), (finding, set()))[1].add(number)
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

    ranked: dict[str, list[tuple[int, str, str, str]]] = {}
    for (kind, name), (place, detail, count) in sorted(_merged(blocked).items(), key=lambda b: (-b[1][2], b[0])):
        if kind in _ANSWER:
            about = f" {detail}" if detail and kind != "external" and detail != name else ""
            table = name if kind == "external" or place is None else _name(analysis, place)
            answer = _ANSWER[kind]
            if kind == "assembly" and (moved := re.match(r"code moves SP by (\d+)", detail)):
                answer = f'frame = "measured"  # {moved[1]} bytes in the machine code; right unless the assembly calls something'
            ranked.setdefault(table, []).append((count, kind, about, answer))
    if ranked:
        lines += [f"# --- What makes totals incomplete, by how many of the {len(roots)} entry points it affects",
                  "# Uncomment what you know and replace every ?, most useful first. One answer can cover",
                  '# several functions: [assume."driver.c:*"] or [assume."spi_*"].', ""]
    for table, answers in list(ranked.items())[:_UNKNOWNS]:
        lines += [f"# {count} affected: {kind}{about}"[:118] for count, kind, about, _ in answers]
        lines += [f"# [assume.{_quoted(table)}]",
                  *dict.fromkeys(f"# {answer}" for *_, answer in answers), ""]
    if len(ranked) > _UNKNOWNS:
        lines += [f"# {len(ranked) - _UNKNOWNS} more affect fewer entry points.", ""]
    summary = (f"{len(roots)} entry points, {complete} complete, {len(ranked)} functions with unknowns"
               + (f"; library functions measured from {', '.join(config.libraries)}" if config.libraries else ""))
    return "\n".join(lines), summary
