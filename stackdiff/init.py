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
from .config import IMAGE, Assumption, Config, Entry
from .elf import has_code
from .library import load
from .newlib import ASSERT, LARGE_ANGLES
from .stacks import EXCEPTION, task_stacks

_UNKNOWNS = 25
_SITES = 40  # pointer calls one answer can sensibly cover
_SHOWN = 12
_CALLERS = 3  # how many make a function that never returns look like a failure handler
_FAILURE = re.compile(r"assert|panic|fatal|^abort|error_?handler", re.I)
_INTERRUPT = re.compile(r"(?:Handler|_IRQ|_isr|_ISR)$|^isr_|^ISR_")
_GROUPS = (  # title and how many to list
    ("The main stack", 1),
    ("Tasks", 60),
    ("Interrupt handlers", 15),
    ("Address used in code: callbacks, and tasks created in ways not recognised here", 15),
    ("Address used only in tables: mostly callbacks", 15),
    ("Used by nothing here: called from assembly, or unused", 10),
)
_KINDS = (1, "task"), (2, "interrupt handler")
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
        if start[:6] == b"\x7fELF\x01\x01" and start[16:20] == b"\x02\x00\x28\x00" and has_code(data := path.read_bytes()):
            found.setdefault(hashlib.sha256(data).digest(), path)
    # Zephyr links more than once: zephyr_pre0.elf is not the final image.
    names = {path.with_suffix("") for path in found.values()}
    return [p for p in found.values()
            if not (early := re.match(r"(.+)_pre\d+$", p.stem)) or p.with_name(early[1]) not in names]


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


def _usage(rows: list[tuple[str, int, bool, int]], rare: dict[str, str]) -> str:
    """The tasks that come closest to the end of their stack. rare: which of them reach a function of LARGE_ANGLES."""
    rows = sorted(rows, key=lambda r: -r[1] / r[3])
    width = max(len(name) for name, *_ in rows[:_SHOWN])
    lines = [f"\n{len(rows)} tasks whose stack size was found, worst first:"]
    for name, need, unknown, size in rows[:_SHOWN]:
        state = "  over" if need > size else "  incomplete" if unknown else ""
        lines.append(f"  {name:{width}}  {need:6d}{' + ?' if unknown else '    '} of {size:6d}  {need * 100 // size:3d}%{state}"
                     + "  *" * (name in rare))
    if len(rows) > _SHOWN:
        lines.append(f"  and {len(rows) - _SHOWN} more")
    for function in sorted({rare[name] for name, *_ in rows[:_SHOWN] if name in rare}):
        lines.append(f"* includes {function}, which sin, cos and tan call only for angles above {LARGE_ANGLES[function]} radians;\n"
                     "  the file shows how to leave it out")
    return "\n".join(lines)


class _Survey:
    """What a build shows without any configuration."""

    def __init__(self, root: str, libraries: list[str]):
        self.images = [] if libraries else [p.relative_to(root).as_posix() for p in _linked_images(Path(root))]
        self.config = config = Config(libraries=libraries or (self.images if len(self.images) == 1 else []))
        self.build = build = load(root, config)
        self.asserts = [ASSERT] if f"external::{ASSERT}" in build.functions or any(f.library for f in build.find(ASSERT)) else []
        config.assume = {name: Assumption(stack=0) for name in self.asserts}
        self.analysis = analysis = Analysis(build, config)
        if own := [_name(analysis, f) for _, f in _failures(analysis) if "assert" in f.name.lower()]:
            self.asserts += dict.fromkeys(own)
            config.assume = {name: Assumption(stack=0) for name in self.asserts}
            self.analysis = analysis = Analysis(build, config)
        roots = analysis.roots()
        self.linked = list(build.linker.images.values()) if build.linker else []
        # The table itself can come from assembly or a library; the linked image shows it either way.
        handlers = {name for obj in self.linked for name in obj.vectors}
        build.vectors.update(f.id for f in roots if f.name in handlers and (
            f.binding != "local" or len(build.symbols.get(f.name, [])) == 1))
        self.tasks = task_stacks(build)
        if self.linked:
            linker = build.linker
            roots = [f for f in roots if f.name in linker.exported or f.name in linker.private] or roots
        roots += [s.function for s in build.symbols.get("main", []) if s.function not in roots and s.binding == "global"]
        roots += [f for f in build.functions.values() if f.id in self.tasks and f not in roots]
        if not roots:
            raise StackDiffError("found no function that nothing calls; list the entry points by hand")
        self.roots = sorted(roots, key=lambda f: (self.group(f), -analysis.best[f.id][0], f.label))

    def group(self, function: Function) -> int:
        """Index in _GROUPS."""
        build = self.build
        if function.name == "main":
            return 0
        if function.id in self.tasks:
            return 1
        if function.id in build.vectors or not build.vectors and _INTERRUPT.search(function.name):
            return 2
        if function.id in build.passed:
            return 1 if function.id in build.endless else 3
        return 4 if function.id in build.taken else 5


def automatic(root: str, libraries: list[str]) -> tuple[Config, Analysis]:
    """What to compare when there is no config: with a linked image, what it runs; else all that nothing calls."""
    survey = _Survey(root, libraries)
    config, analysis = survey.config, survey.analysis
    entries, count = {}, Counter()
    for function in survey.roots:
        group, name = survey.group(function), _name(analysis, function)
        if name not in entries and (group <= 2 or not survey.linked):
            entries[name] = Entry(name, IMAGE if function.id in survey.tasks else None)
            count[group] += 1
    config.entries, config.fail_on = list(entries.values()), []
    if survey.linked:
        parts = ["`main`"] * count[0] + [f"{count[n]} {what}{'s' * (count[n] > 1)}" for n, what in _KINDS if count[n]]
        covered = f"{' and '.join([', '.join(parts[:-1]), parts[-1]][len(parts) < 2:])} of `{config.libraries[0]}`"
    else:
        covered = f"the {len(entries)} functions that nothing here calls"
    config.origin = (f"There is no configuration, so this covers {covered}, and nothing fails the check. "
                     "`stackdiff init` writes a configuration to start from.")
    if len(survey.images) > 1:
        config.origin += f" Several linked images were found; `--library` chooses one, such as `{survey.images[0]}`."
    if survey.asserts:
        config.origin += (" A failed assertion ends the program, so its stack is not counted: "
                          + ", ".join(f"`{name}`" for name in survey.asserts) + ".")
    return config, analysis


def starter(root: str, libraries: list[str]) -> tuple[str, str]:
    """Return the text of the config and a one-line summary."""
    survey = _Survey(root, libraries)
    config, build, analysis, roots, tasks, group = (
        survey.config, survey.build, survey.analysis, survey.roots, survey.tasks, survey.group)
    fpu = any(obj.fpu for obj in survey.linked) or any(f.fpu for f in build.functions.values())
    main_stack = next((obj.main_stack for obj in survey.linked if obj.main_stack), None)
    named: dict[str, Function] = {}
    for function in roots:  # copies of an inline function share a name; the deepest comes first
        named.setdefault(_name(analysis, function), function)
    roots = list(named.values())
    sizes = Counter(map(group, roots))
    lines = ["# Written by 'stackdiff init'. Every value here is a starting point to review.", ""]
    if libraries:
        lines += ["# Library functions are measured from these. Relative paths start at each build directory.",
                  f"libraries = [{', '.join(_quoted(p) for p in libraries)}]", ""]
    elif len(survey.images) == 1:
        lines += ["# The linked image in each build directory: library functions are measured from it.",
                  f"libraries = [{_quoted(survey.images[0])}]", ""]
    elif survey.images:
        lines += ["# Several linked images were found. Name one to measure library functions.",
                  *(f"# libraries = [{_quoted(p)}]" for p in survey.images[:10]), ""]
    else:
        lines += ["# Name the linked ELF, or libc.a and libgcc.a, to measure library functions.",
                  '# libraries = ["firmware.elf"]', ""]

    if survey.asserts:
        lines += ["# A failed assertion ends the program, so the stack it needs to print its message is left out.",
                  "# Delete this to count it, for example if the program can continue."]
        for name in survey.asserts:
            lines += [f"[assume.{_quoted(name)}]", "stack = 0", ""]
    lines += ["# Functions that nothing calls directly. Keep main, tasks and interrupt handlers, delete the rest,",
              "# and set each budget to the size of the stack it runs on.", ""]
    if any(task.size for task in tasks.values()):
        lines += ['# budget = "image" is the size that each build itself gives the task, so it follows the code. It also adds',
                  "# what the RTOS saves on that stack when the task is preempted, unless there is an 'overhead'.", ""]
    blocked: dict[tuple[str, str], tuple[Finding, set[int]]] = {}
    complete, previous, listed = 0, None, 0
    usage: list[tuple[str, int, bool, int]] = []
    rare: dict[str, str] = {}
    for number, (name, function) in enumerate(named.items()):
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
        need, more = analysis.best[function.id][0], " + ?" if findings else ""
        lines += ["[[entry]]", f"name = {_quoted(name)}"]
        if task := tasks.get(function.id):
            size = task.size
            need += task.overhead + (task.fpu_overhead if analysis.fpu_user([function.id]) else 0)
            if size:
                lines.append(f'budget = "image"  # {size}, from {task.source}; now {need}{more}')
                usage.append((name, need, bool(findings), size))
                chain = {build.functions[key].name for key, *_ in analysis.best[function.id][1]}
                rare.update((name, deep) for deep in chain & LARGE_ANGLES.keys())
            else:
                lines += [f"# budget = ?     # {task.source} gets a size that is not a constant; now {need}{more}",
                          f"overhead = {task.overhead}  # the RTOS's own use of this stack, mostly registers saved when the task is preempted"]
                if task.fpu_overhead:
                    lines.append(f"fpu_overhead = {task.fpu_overhead}  # more registers, if something reached from here uses the FPU")
        else:
            lines.append(f"# budget = {main_stack if previous == 0 and main_stack else '?'}     # now {need}{more}")
        if previous == 0 and main_stack:
            lines[-1] += "; the linker script sets this size, and interrupts use the same stack"
        if previous == 2:
            lines.append(f"# overhead = {EXCEPTION[0]}  # exception frame, if interrupts can interrupt this one")
            if fpu:
                lines.append(f"# fpu_overhead = {EXCEPTION[1]}")
        lines.append("")

    failures = {}
    for count, function in _failures(analysis):
        failures.setdefault(_name(analysis, function), (count, function))
    if failures:
        lines += ["# --- Possible failure handlers. If one only reports an error and stops, stack = 0 leaves it out",
                  "# of every total.", ""]
    for name, (count, function) in failures.items():
        findings = analysis.unknowns([function.id])
        lines += [f"# {count} callers, now {analysis.best[function.id][0]}{' + ?' if findings else ''}",
                  f"# [assume.{_quoted(name)}]", "# stack = 0", ""]

    for name, angle in LARGE_ANGLES.items():
        if deep := next((f for f in build.find(name) if f.library), None):
            lines += [f"# --- sin, cos and tan call {name}, now {analysis.best[deep.id][0]}, only for angles above {angle}",
                      "# radians. Uncomment if yours are always smaller.", "",
                      f"# [assume.{name}]", "# stack = 0", ""]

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
    if usage:
        summary += _usage(usage, rare)
    if survey.asserts:
        summary += f"\nNot counted, because a failed assertion ends the program: {', '.join(survey.asserts)}"
    return "\n".join(lines), summary
