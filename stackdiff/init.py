"""A first stackdiff.toml, written from an existing build."""

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from textwrap import shorten

from . import StackDiffError
from .analyze import Analysis, Finding
from .build import Function
from .config import Assumption, Config
from .library import load
from .newlib import ASSERT

_UNKNOWNS = 25
_SITES = 40  # pointer calls one answer can sensibly cover
_CALLERS = 3  # how many make a function that never returns look like a failure handler
_FAILURE = re.compile(r"assert|panic|fatal|^abort|error_?handler", re.I)
_INTERRUPT = re.compile(r"(?:Handler|_IRQ|_isr|_ISR)$|^isr_|^ISR_")
_GROUPS = (  # title and how many to list
    ("The main stack", 1),
    ("Tasks: address used in code, never return", 40),
    ("Interrupt handlers", 15),
    ("Address used in code: callbacks, and tasks that can return", 15),
    ("Address used only in tables: mostly callbacks", 15),
    ("Used by nothing here: called from assembly, or unused", 10),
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
    found = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        with path.open("rb") as file:
            start = file.read(20)
        if start[:6] == b"\x7fELF\x01\x01" and start[16:20] == b"\x02\x00\x28\x00":
            found.setdefault(hashlib.sha256(path.read_bytes()).digest(), path)
    return list(found.values())


def _name(analysis: Analysis, function: Function) -> str:
    try:
        if any(f is function for f in analysis.build.find(function.label)):
            return function.label
    except StackDiffError:
        pass
    return f"{function.scope or function.file}:{function.base_name}"


def _merged(blocked: dict) -> dict[tuple[str, str], tuple[Function | None, str, int]]:
    """Ask once about the pointers of a file when several of its functions call through them."""
    callers: dict[str, list[tuple[str, str]]] = {}
    for (kind, name), (finding, _) in blocked.items():
        if kind == "indirect" and finding.function:
            callers.setdefault(finding.function.scope or finding.function.file, []).append((kind, name))
    result = {key: (finding.function, finding.unknown.detail, len(roots)) for key, (finding, roots) in blocked.items()}
    for file, keys in callers.items():
        sites = Counter(site for key in keys for site in blocked[key][0].sites)
        if (max(sites.values()) > 1 or len(keys) > 2) and len(sites) <= _SITES:
            places = sorted({re.sub(r"^.*[/\\]|:\d+$", "", site) for site in sites})
            places = ", ".join(places[:3]) + (f" and {len(places) - 3} more" if len(places) > 3 else "")
            affected = set().union(*(blocked[key][1] for key in keys))
            for key in keys:
                del result[key]
            result["indirect", f"{file}:*"] = None, f"at {places}, in {len(keys)} functions", len(affected)
    return result


def _failures(analysis: Analysis) -> list[tuple[int, Function]]:
    """Functions that look like they end the program, with how many functions call them."""
    build = analysis.build
    callers = Counter(e.target for f in build.functions.values() for e in f.edges if e.target != f.id)
    found = [(callers[f.id], f) for f in build.functions.values()
             if callers[f.id] >= _CALLERS and f.total is None and analysis.best[f.id][0]
             and (f.id in build.endless or _FAILURE.search(f.name))]
    names = {f.id for _, f in found}
    found = [(count, f) for count, f in found if not any(e.target in names - {f.id} for e in f.edges)]
    return sorted(found, key=lambda c: (-c[0], c[1].label))[:5]


def starter(root: str, libraries: list[str]) -> tuple[str, str]:
    """Return the text of the config and a one-line summary."""
    images = [] if libraries else [p.relative_to(root).as_posix() for p in _linked_images(Path(root))]
    config = Config(libraries=libraries or (images if len(images) == 1 else []))
    build = load(root, config)
    asserts = f"external::{ASSERT}" in build.functions or any(f.library for f in build.find(ASSERT))
    if asserts:
        config.assume[ASSERT] = Assumption(stack=0)
    analysis = Analysis(build, config)
    linker = analysis.build.linker
    roots = analysis.roots()
    # The table itself can come from assembly or a library; the linked image shows it either way.
    handlers = {name for sources in (linker.exported.values() if linker else ())
                for _, obj, _ in sources if obj.linked for name in obj.vectors}
    build.vectors.update(f.id for f in roots if f.name in handlers and f.binding != "local")
    if linker and any(obj.linked for sources in linker.exported.values() for _, obj, _ in sources):
        roots = [f for f in roots if f.name in linker.exported or f.name in linker.private] or roots
    roots += [s.function for s in build.symbols.get("main", []) if s.function not in roots and s.binding == "global"]
    if not roots:
        raise StackDiffError("found no function that nothing calls; list the entry points by hand")

    def group(function: Function) -> int:
        if function.name == "main":
            return 0
        if function.id in build.vectors or not build.vectors and _INTERRUPT.search(function.name):
            return 2
        if function.id in build.passed:
            return 1 if function.id in build.endless else 3
        return 4 if function.id in build.taken else 5

    roots.sort(key=lambda f: (group(f), -analysis.best[f.id][0], f.label))
    sizes = Counter(map(group, roots))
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
    complete, previous, listed = 0, None, 0
    for number, function in enumerate(roots):
        findings = analysis.unknowns([function.id])
        complete += not findings
        for finding in findings:
            blocked.setdefault((finding.unknown.kind, finding.unknown.function), (finding, set()))[1].add(number)
        if group(function) != previous:
            previous, listed = group(function), 0
            lines += [f"# --- {_GROUPS[previous][0]}", ""]
        listed += 1
        if listed > _GROUPS[previous][1]:
            if listed == sizes[previous]:
                lines += [f"# {listed - _GROUPS[previous][1]} more that need less are listed by 'stackdiff roots'.", ""]
            continue
        lines += ["[[entry]]", f"name = {_quoted(_name(analysis, function))}",
                  f"# budget = ?     # now {analysis.best[function.id][0]}{' + ?' if findings else ''}"]
        if previous == 2:
            lines.append("# overhead = 36  # exception frame if this stack is the one interrupted; 108 with FPU state")
        lines.append("")

    if failures := _failures(analysis):
        lines += ["# --- Possible failure handlers. If one only reports an error and stops, stack = 0 leaves it out",
                  "# of every total.", ""]
    for count, function in failures:
        findings = analysis.unknowns([function.id])
        lines += [f"# {count} callers, now {analysis.best[function.id][0]}{' + ?' if findings else ''}",
                  f"# [assume.{_quoted(_name(analysis, function))}]", "# stack = 0", ""]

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
        lines += [shorten(f"# {count} affected: {kind}{about}", 118, placeholder=" …") for count, kind, about, _ in answers]
        lines += [f"# [assume.{_quoted(table)}]",
                  *dict.fromkeys(f"# {answer}" for *_, answer in answers), ""]
    if len(ranked) > _UNKNOWNS:
        lines += [f"# {len(ranked) - _UNKNOWNS} more affect fewer entry points.", ""]
    summary = (f"{len(roots)} entry points, {complete} complete, {len(ranked)} functions with unknowns"
               + (f"; library functions measured from {', '.join(config.libraries)}" if config.libraries else ""))
    return "\n".join(lines), summary
