"""Prebuilt library functions, measured from their machine code.

Libraries ship without compiler stack data. The instructions that move SP can be
added up instead, unless a function does something that makes the sum meaningless;
then it stays unknown.
"""

from pathlib import Path

from . import StackDiffError
from .build import NO_DATA, Build, Edge, Function, Symbol, Unknown, load_build
from .config import Config
from .elf import Code, ObjectFile, parse_object
from .newlib import POINTERS


def _objects(path: Path):
    try:
        data = path.read_bytes()
    except OSError as error:
        raise StackDiffError(f"cannot read library {path}: {error.strerror}") from None
    if not data.startswith(b"!<arch>\n"):
        if (obj := parse_object(data, split_names=True)) is None:
            raise StackDiffError(f"{path} is neither a static library nor an ARM ELF file")
        yield obj
        return
    pos = 8
    while pos + 60 <= len(data):
        size = int(data[pos + 48 : pos + 58])
        if obj := parse_object(data[pos + 60 : pos + 60 + size]):
            yield obj
        pos += 60 + size + (size & 1)


def _reasons(code: Code, name: str) -> set[Unknown]:
    back = name == "longjmp"  # to a frame that is already counted
    checks = {
        "SP set from a register": code.register_adjust and not back,
        "pushes inside a loop": code.repeats,
        "accesses MSP/PSP": code.stack_switch,
        "jumps into other code": code.stray_jump,
        "runs past its end": code.runs_on and not code.falls_into,
    }
    found = {Unknown("assembly", name, detail) for detail, hit in checks.items() if hit}
    return found | ({Unknown("indirect", name, "library code")} if code.indirect and not back else set())


class Linker:
    """Adds library functions to a build when something needs them."""

    def __init__(self, build: Build, paths: list[Path]):
        self.build = build
        self.sources: dict[str, tuple[str, ObjectFile, Code]] = {}
        self.exported: dict[str, list[tuple[str, ObjectFile, Code]]] = {}
        self.private: dict[str, list[tuple[str, ObjectFile, Code]]] = {}
        for path in paths:
            for number, obj in enumerate(_objects(path)):
                for name, code in obj.functions.items():
                    table = self.private if code.binding == "local" else self.exported
                    table.setdefault(name.partition("@")[0], []).append((f"{path.name}:{number}", obj, code))
        # With link-time optimisation the build has already listed what only the image contains.
        self.listed: dict[tuple[str, str], Function] = {}
        for function in build.functions.values():
            if function.location or not any(u.detail == NO_DATA for u in function.unknowns):
                continue
            found = self.exported.get(function.name) or self.private.get(function.name, [])
            if len(found) == 1 and found[0][1].linked and not function.id.startswith("external::"):
                self.sources[function.id] = found[0]
                self.listed[found[0][0], found[0][2].name] = function
        self._pull([f for i, f in build.functions.items() if i.startswith("external::") or i in self.sources])
        self._follow_newlib()

    def add(self, name: str) -> list[Function]:
        """Find a function by name even if nothing calls it directly."""
        if name in self.exported:
            found = [self._defined(name)]
        else:
            found = [self._function(*source) for source in self.private.get(name, [])]
        self._pull(found)
        return found

    def _follow_newlib(self) -> None:
        followed: dict[str, tuple[Function, list[Function] | None]] = {}
        while waiting := [f for f in self.build.functions.values()
                          if f.library and f.name in POINTERS and f.id not in followed]:
            for function in waiting:
                pointer, linked = POINTERS[function.name], self.sources[function.id][1].linked
                found = {name: self.add(name) for name in (*pointer.targets, *pointer.optional)}
                # A linked image only has what can run. In an archive a missing target means
                # that this is not the newlib we know.
                known = [bool(found[name]) for name in pointer.targets]
                if not known or all(known) or (linked and any(known)):
                    followed[function.id] = function, [t for targets in found.values() for t in targets]
                else:
                    followed[function.id] = function, None
        for function, targets in followed.values():
            installers = POINTERS[function.name].installers
            if targets is None or any(self._used(name, function) for name in installers):
                continue
            function.unknowns = {u for u in function.unknowns if u.kind != "indirect"}
            present = {e.target for e in function.edges}
            function.edges += [Edge(t.id) for t in targets if t.id not in present]

    def _used(self, name: str, function: Function) -> bool:
        obj = self.sources[function.id][1]
        return f"external::{name}" in self.build.functions or (
            obj.linked and any(name in code.calls or name in code.jumps for code in obj.functions.values()))

    def _external(self, name: str) -> Function:
        identity = f"external::{name}"
        if identity not in self.build.functions:
            function = self.build.functions[identity] = Function(identity, name, name, "", 0, "global")
            function.unknowns.add(Unknown("external", name, NO_DATA))
        return self.build.functions[identity]

    def _function(self, unit: str, obj: ObjectFile, code: Code) -> Function:
        if listed := self.listed.get((unit, code.name)):
            return listed
        identity = f"{unit}::{code.name}"
        if identity not in self.build.functions:
            name = code.name.partition("@")[0]
            function = Function(identity, name, name, "", 0, code.binding)
            self.sources[identity] = unit, obj, code
            self.build.functions[identity] = function
        return self.build.functions[identity]

    def _pull(self, queue: list[Function]) -> None:
        for function in queue:
            if function.library:
                continue
            others = []
            if function.id not in self.sources:
                if not function.id.startswith("external::") or function.name not in self.exported:
                    continue
                self.sources[function.id], *others = self.exported[function.name]
            unit, obj, code = self.sources[function.id]
            function.library = function.location = function.path = unit.rpartition(":")[0]
            function.frame, function.fpu = code.pushed + code.realign, code.fpu
            function.unknowns = _reasons(code, function.name)
            if function.id.startswith("external::"):
                self.build.symbols.setdefault(function.name, []).append(Symbol("global", function))
            targets = [self._target(name, unit, obj)
                       for name in sorted({*code.calls, *code.jumps, code.falls_into if code.runs_on else ""} - {""})]
            function.edges = [Edge(t.id) for t in targets]
            for other in others:
                # Which definition gets linked depends on the command line: cover all.
                targets.append(self._function(*other))
                function.edges.append(Edge(targets[-1].id, tail=True))
            queue += targets

    def _target(self, name: str, unit: str, obj: ObjectFile) -> Function:
        code = obj.functions.get(name)
        if code and code.binding == "local":
            return self._function(unit, obj, code)
        return self._defined(name)

    def _defined(self, name: str) -> Function:
        for binding in "global", "weak":
            for symbol in self.build.symbols.get(name, []):
                if symbol.binding == binding:
                    return symbol.function
        return self._external(name)


def load(root: str | Path, config: Config) -> Build:
    """Load a build with everything its config says about libraries."""
    build = load_build(root, config.exclude)
    if config.libraries:
        build.linker = Linker(build, [Path(root, path) for path in config.libraries])
    return build
