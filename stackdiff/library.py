"""Measure prebuilt library functions from their machine code.

Libraries ship without compiler stack data. For straightforward functions the
instructions that move SP can simply be added up. The result is a suggestion the
user reviews and commits, never something the analysis assumes by itself.
"""

from pathlib import Path

from . import StackDiffError
from .analyze import Analysis
from .build import Build, Edge, Function, Unknown
from .config import Config
from .elf import Code, parse_object


def _members(path: Path):
    data = path.read_bytes()
    if not data.startswith(b"!<arch>\n"):
        raise StackDiffError(f"{path} is not a static library")
    pos = 8
    while pos + 60 <= len(data):
        size = int(data[pos + 48 : pos + 58])
        yield data[pos + 60 : pos + 60 + size]
        pos += 60 + size + (size & 1)


def _reasons(code: Code) -> set[Unknown]:
    checks = {
        "dynamic": code.register_adjust,
        "assembly": code.stack_switch or code.stray_jump,
        "indirect": code.indirect,
    }
    return {Unknown(kind, code.name) for kind, hit in checks.items() if hit}


def measure(archives: list[str]) -> Analysis:
    functions: dict[str, Function] = {}
    exported: dict[str, str] = {}
    pending = []
    for archive in archives:
        for number, member in enumerate(_members(Path(archive))):
            obj = parse_object(member)
            for name, code in obj.functions.items() if obj else ():
                function = Function(f"{archive}:{number}:{name}", name, name, "", code.pushed + code.realign, code.binding)
                function.unknowns = _reasons(code)
                functions[function.id] = function
                pending.append((function, code, f"{archive}:{number}:"))
                if code.binding != "local":
                    first = functions[exported.setdefault(name, function.id)]
                    if first is not function:
                        # Which definition gets linked depends on the command line: cover both.
                        first.edges.append(Edge(function.id, tail=True))
    for function, code, prefix in pending:
        for name in sorted({*code.calls, *code.jumps, code.falls_into} - {""}):
            target = prefix + name if prefix + name in functions else exported.get(name)
            if target:
                function.edges.append(Edge(target))
            else:
                function.unknowns.add(Unknown("external", name))
    build = Build(functions, {}, [], set(), True)
    analysis = Analysis(build, Config())
    analysis.exported = exported
    return analysis


def suggest(build: Build, archives: list[str]) -> str:
    library = measure(archives)
    wanted = sorted(i.removeprefix("external::") for i in build.functions if i.startswith("external::"))
    lines = ["# Estimated from library machine code by 'stackdiff library'. Review before use.",
             "# Repeat after changing the compiler or library version."]
    for name in wanted:
        identity = library.exported.get(name)
        if identity is None:
            lines.append(f"# {name}: not in these libraries")
        elif unknowns := library._unknowns([identity]):
            kinds = ", ".join(sorted({f"{f.unknown.kind} in {f.unknown.function}" for f in unknowns})[:3])
            lines.append(f"# {name}: cannot be measured ({kinds})")
        else:
            lines += [f'[assume."{name}"]', f"stack = {library.best[identity][0]}"]
    return "\n".join(lines)
