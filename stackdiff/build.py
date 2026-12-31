"""Load a build directory and link its per-file call graphs into one graph."""

import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Container

from . import StackDiffError
from .ci import INDIRECT, StackUsage, parse_ci
from .elf import ObjectFile, parse_object

_CLONE = re.compile(r"\.(constprop|isra|part|lto_priv|localalias|cold)(\.\d+)?$")


def strip_clone(name: str) -> str:
    """Drop the suffixes GCC adds when it specialises a function."""
    while (shorter := _CLONE.sub("", name)) != name:
        name = shorter
    return name


def _shorten_paths(functions: dict[str, "Function"]) -> None:
    """Make locations relative to the source tree, which differs between two checkouts."""
    folders = {
        f.location.rpartition("/")[0] for f in functions.values()
        if f.location.startswith("/") and not re.match(r"/usr/|.*/arm-none-eabi/", f.location)
    }
    common = os.path.commonpath(folders) if folders else ""
    prefix = common + "/" if len(common) > 1 else ""
    for function in functions.values():
        function.path = function.location.removeprefix(prefix)
        function.unknowns = {
            Unknown(u.kind, u.function, u.detail.removeprefix(prefix)) for u in function.unknowns
        }


def _separate_files(functions: dict[str, "Function"]) -> None:
    """Give statics of the same name in equally named files different keys."""
    groups: dict[str, list[Function]] = {}
    for function in functions.values():
        if function.binding != "global" and function.location:
            groups.setdefault(function.key, []).append(function)
    for group in groups.values():
        files = {re.sub(r":\d+:\d+$", "", f.path): [] for f in group}
        for function in group if len(files) > 1 else ():
            parts = re.sub(r":\d+:\d+$", "", function.path).split("/")
            size = 1
            while size < len(parts) and sum(
                    o.split("/")[-size:] == parts[-size:] for o in files) > 1:
                size += 1
            function.scope = "/".join(parts[-size:])


@dataclass(frozen=True, order=True)
class Unknown:
    kind: str  # recursion, indirect, dynamic, assembly, external, ambiguous, unverified
    function: str
    detail: str = ""


@dataclass
class Edge:
    target: str
    tail: bool = False
    site: str = ""


@dataclass
class Function:
    id: str
    name: str
    label: str
    location: str
    frame: int
    binding: str | None  # None when no object file was available to tell
    edges: list[Edge] = field(default_factory=list)
    unknowns: set[Unknown] = field(default_factory=set)
    path: str = ""  # location relative to the source tree
    scope: str = ""  # the file, with enough folders to tell it from others in this build
    total: int | None = None  # user-supplied depth that replaces the analysis
    library: str = ""  # library file this was measured from
    fpu: bool | None = None  # whether its machine code uses the FPU; None when that was not seen
    replaced: list[Edge] = field(default_factory=list)  # calls that total stands for
    opaque: bool = False  # ... which includes some to functions that are not known

    @property
    def file(self) -> str:
        path = re.sub(r":\d+:\d+$", "", self.location)
        return re.split(r"[/\\]", path)[-1]

    @property
    def base_name(self) -> str:
        return strip_clone(self.name)

    @property
    def key(self) -> str:
        """Identity that survives rebuilding in another directory."""
        if self.binding == "global":
            return self.base_name
        return f"{self.scope or self.file}:{self.base_name}"


@dataclass
class Symbol:
    """One name for a function. Aliases and folded bodies bind each name separately."""

    binding: str | None
    function: Function


@dataclass
class Build:
    functions: dict[str, Function]
    symbols: dict[str, list["Symbol"]]
    warnings: list[str]
    compilers: set[str]
    has_objects: bool
    taken: set[str] = field(default_factory=set)  # ids of functions used by address
    passed: set[str] = field(default_factory=set)  # ... in code, not only in tables
    vectors: set[str] = field(default_factory=set)  # the part of them in an interrupt vector table
    endless: set[str] = field(default_factory=set)  # ids of functions that never return
    replaced: set[str] = field(default_factory=set)  # names whose definitions here give way to one in the image
    linker: object = None  # library.Linker, when libraries were given

    def find(self, name: str) -> list[Function]:
        """Look up a user-written name: symbol, file.c:symbol or C++ signature."""
        found = _preferred(self.symbols.get(name, []))
        if not found:
            file, _, plain = name.rpartition(":")
            found = [s.function for s in self.symbols.get(plain, []) if file in (s.function.file, s.function.scope)]
        if not found:
            found = [
                f for f in self.functions.values()
                if name in (f.base_name, f.label) or name in {
                    f"{file}:{own}" for file in (f.file, f.scope) for own in (f.base_name, f.label)}
            ]
        places = {(f.binding == "global", f.key) for f in found}
        if len(places) > 1 and any(f.binding != "weak" for f in found):
            options = ", ".join(sorted({f"{f.scope or f.file}:{f.base_name}" for f in found}))
            raise StackDiffError(f"'{name}' matches several functions, use one of: {options}")
        return found

    def match(self, pattern: str) -> list[Function]:
        """Look up a name with * in it, such as spi_* or driver.c:*."""
        return [f for f in self.functions.values() if any(
            fnmatch.fnmatchcase(name, pattern)
            for name in (f.name, f.base_name, f.label, f"{f.file}:{f.base_name}", f"{f.scope}:{f.base_name}"))]


def _bound(candidates: list[Symbol], binding: str | None) -> list[Function]:
    return [s.function for s in candidates if s.binding == binding]


def _preferred(candidates: list[Symbol]) -> list[Function]:
    return _bound(candidates, "global") or _bound(candidates, "weak")


def _excluded(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


NO_DATA = "library or assembly"


def _define_leftovers(obj, names, orphans, unit, define, pending) -> None:
    """Register object symbols that the compiler's call graph does not mention."""
    done: dict[str, Function] = {}
    matched: set[str] = set()
    for name in names:
        code = obj.functions[name]
        representative = min([name, *obj.aliases[name]])
        function = done.get(representative)
        if function is None:
            # Identical code folding emits one body under another function's name.
            folded = [f for f in orphans if f.frame == code.pushed and not f.unknowns]
            if folded:
                twin = folded[0]
                matched.add(twin.id)
                function = Function(f"{unit}::{representative}", name, name, twin.location,
                                    twin.frame, code.binding)
            else:
                function = Function(f"{unit}::{representative}", name, name, "", 0, code.binding)
                source = unit.rsplit("/", 1)[-1]
                if obj.linked:
                    function.unknowns.add(Unknown("external", name, NO_DATA))
                elif obj.compiler and not orphans and len(names) == len(obj.functions):
                    detail = f"{source} was compiled without -fcallgraph-info=su"
                    function.unknowns.add(Unknown("external", name, detail))
                else:
                    function.unknowns.add(Unknown("assembly", name, f"defined in {source}"))
            done[representative] = function
            pending.append((None, unit, name, function, code, obj))
        define(function, unit, name, code.binding)
    for orphan in orphans:
        if orphan.id not in matched:
            orphan.unknowns.add(Unknown("unverified", "build", f"{orphan.name} is not in the object file"))


# Programs that CMake compiles with the project's flags to look at the compiler.
_PROBES = {"CompilerIdC", "CompilerIdCXX", "CMakeTmp", "CMakeScratch"}


def load_build(root: str | Path, exclude: list[str] | None = None, strong: Container[str] = ()) -> Build:
    """strong: what the linked image defines with a name that weak definitions give way to."""
    root = Path(root)
    if not root.is_dir():
        raise StackDiffError(f"build directory not found: {root}")
    ci_files, object_files = [], {}
    for folder, folders, names in os.walk(root):
        folders[:] = sorted(name for name in folders if name not in _PROBES)
        for name in sorted(names):
            path = Path(folder, name)
            relative = path.relative_to(root).as_posix()
            if _excluded(relative, exclude or []):
                continue
            if name.endswith(".ci"):
                ci_files.append((relative, path))
            elif name.endswith((".o", ".obj")):
                object_files[str(PurePosixPath(relative).with_suffix(""))] = path
    if not ci_files:
        raise StackDiffError(
            f"no .ci files in {root}; compile with -fstack-usage -fcallgraph-info=su (GCC 10+), and with LTO "
            "link with them too (GCC 10 also needs -save-temps there)"
        )

    functions: dict[str, Function] = {}
    symbols: dict[str, list[Symbol]] = {}
    local: dict[tuple[str, str], list[Symbol]] = {}
    warnings, compilers, pending = [], set(), []
    unmatched, stale = 0, []
    addresses: list[tuple[str, ObjectFile]] = []
    images: dict[str, tuple[ObjectFile | None, set[str], list[Function]]] = {}

    def define(function: Function, unit: str, name: str, binding: str | None) -> None:
        functions[function.id] = function
        symbol = Symbol(binding, function)
        symbols.setdefault(name, []).append(symbol)
        local.setdefault((unit, name), []).append(symbol)

    for relative, path in ci_files:
        unit_name = str(PurePosixPath(relative).with_suffix(""))
        unit = parse_ci(path.read_text("utf-8", "replace"))
        if unit.bad_lines:
            warnings.append(f"{relative}: ignored {len(unit.bad_lines)} unrecognised lines")
        usage = None
        obj = None
        lto = re.sub(r"\.ltrans\d*(\.ltrans)?$", "", relative.removesuffix(".ci"))
        if object_path := object_files.pop(unit_name, None):
            obj = parse_object(object_path.read_bytes())
        elif lto != unit_name and (root / lto).is_file():
            # LTO objects are temporary, but the linked image sits next to the .ci files.
            if lto not in images:
                images[lto] = (parse_object((root / lto).read_bytes()), set(), [])
            obj = images[lto][0]
        if obj is None:
            unmatched += 1
        elif obj.compiler:
            compilers.add(obj.compiler)
        if obj:
            addresses.append((unit_name, obj))

        defined = {t.rsplit(":", 1)[-1] for t, n in unit.nodes.items() if n.defined}
        leftovers = [n for n in obj.functions if not defined & {n, *obj.aliases[n]}] if obj and not obj.linked else []
        orphans: list[Function] = []
        for node in unit.nodes.values():
            if not node.defined or node.title == INDIRECT:
                continue
            scoped = ":" in node.title
            name = node.title.rsplit(":", 1)[-1]
            code = obj.functions.get(name) if obj else None
            if obj and not obj.linked and not code and not scoped:
                # GCC may fold away a static function, never a global one.
                stale.append(f"{name} ({relative})")
                continue
            binding = code.binding if code else None if scoped and not obj else "local" if scoped else "global"
            frame, qualifier = node.frame, node.qualifier
            if frame is None:
                if usage is None:
                    su = path.with_suffix(".su")
                    usage = StackUsage(su.read_text("utf-8", "replace") if su.exists() else "")
                frame, qualifier = usage.find(node)
            label = strip_clone(node.label)
            function = Function(
                f"{unit_name}::{node.title}", name, label, node.location, frame or 0, binding
            )
            if frame is None:
                function.unknowns.add(Unknown("external", label, "no stack data from compiler"))
            elif "dynamic" in qualifier and "bounded" not in qualifier:
                function.unknowns.add(Unknown("dynamic", label))
            elif code:
                if code.spilled and code.pushed == function.frame + code.spilled:
                    # GCC leaves these out for variadic functions and structs passed by value.
                    function.frame = code.pushed
                if code.pushed > function.frame:
                    detail = f"code moves SP by {code.pushed}, compiler reports {function.frame}"
                    function.unknowns.add(Unknown("assembly", label, detail))
                    function.frame = code.pushed
                elif code.register_adjust:
                    function.unknowns.add(Unknown("assembly", label, "SP set from a register"))
            if code:
                function.frame += code.realign
                function.fpu = code.fpu
            if obj is None:
                function.unknowns.add(Unknown("unverified", "build", "no object file to check for assembly"))
            if code and code.runs_on:
                function.unknowns.add(Unknown("assembly", label, "runs past its end"))
            if code and code.stack_switch:
                function.unknowns.add(Unknown("assembly", label, "accesses MSP/PSP"))
            define(function, unit_name, name, binding)
            for alias in obj.aliases[name] if code else ():
                if alias not in defined:
                    define(function, unit_name, alias, obj.functions[alias].binding)
            pending.append((unit, unit_name, node.title, function, code, obj))
            if obj and not code:
                orphans.append(function)
        if obj and obj.linked:
            images[lto][1].update(defined)
            images[lto][2].extend(orphans)
        else:
            _define_leftovers(obj, leftovers, orphans, unit_name, define, pending)

    others = [(stem, obj) for stem, path in object_files.items() if (obj := parse_object(path.read_bytes()))]
    # Kbuild-style makefiles leave partial links (ld -r) behind: copies of objects that are counted already.
    others.sort(key=lambda o: (len(o[1].functions), o[0].endswith("built-in"), o[0]))
    known = {(n, c.binding, c.pushed) for _, obj in addresses for n, c in obj.functions.items()}
    for stem, obj in others:
        contents = {(n, c.binding, c.pushed) for n, c in obj.functions.items()}
        if contents and contents <= known:
            continue
        known |= contents
        addresses.append((stem, obj))
        _define_leftovers(obj, list(obj.functions), [], stem, define, pending)

    for image, (obj, defined, orphans) in images.items():
        if obj:
            names = [n for n in obj.functions
                     if n not in symbols and not defined & {n, *obj.aliases[n]}]
            _define_leftovers(obj, names, orphans, image, define, pending)

    replaced = {name for name, found in symbols.items() if name in strong and all(s.binding == "weak" for s in found)}

    def resolve(name: str, unit: str) -> tuple[list[Function], bool]:
        here = local.get((unit, name), [])
        if found := _bound(here, "local") or _bound(here, "global"):
            return found, False
        everywhere = symbols.get(name, [])
        strong = _bound(everywhere, "global")
        if here and here[0].binding is None:
            return _bound(here, None) + strong, bool(strong)
        if everywhere and name in replaced:
            return [], False
        if chosen := _preferred(everywhere):
            return chosen, False
        # Without object files a weak definition looks exactly like a static one.
        guesses = _bound(everywhere, None)
        return guesses, bool(guesses)

    def connect(function: Function, name: str, unit: str, tail: bool, site: str) -> None:
        targets, ambiguous = resolve(name, unit)
        if ambiguous:
            function.unknowns.add(Unknown("ambiguous", name, "weak or static? no object file to tell"))
        if not targets:
            missing = f"external::{name}"
            if missing not in functions:
                functions[missing] = Function(missing, name, name, "", 0, "global")
                functions[missing].unknowns.add(Unknown("external", name, NO_DATA))
            targets = [functions[missing]]
        for target in targets:
            for edge in function.edges:
                if edge.target == target.id:
                    edge.tail &= tail
                    break
            else:
                function.edges.append(Edge(target.id, tail, site))

    taken, passed, vectors = ({f.id for unit_name, obj in addresses for name in getattr(obj, kind)
                       for f in resolve(name, unit_name)[0]} for kind in ("taken", "passed", "vectors"))

    outgoing: dict[int, dict[str, list[tuple[str, str]]]] = {}
    endless = {function.id for *_, function, code, _ in pending if code and code.endless}
    for unit, unit_name, title, function, code, obj in pending:
        listed, compiler_indirect = set(), False

        def same(name, obj=obj):
            """Every name the object file gives to this address."""
            return {name, *(obj.aliases.get(name, ()) if obj else ())}

        if unit is not None:
            if id(unit) not in outgoing:
                table = outgoing[id(unit)] = {}
                for source, target, site in unit.edges:
                    table.setdefault(source, []).append((target, site))
            for target, site in outgoing[id(unit)].get(title, []):
                if target == INDIRECT:
                    compiler_indirect = True
                    function.unknowns.add(Unknown("indirect", function.label, site))
                    continue
                name = target.rsplit(":", 1)[-1]
                listed |= same(name)
                tail = bool(code and same(name) & code.jumps and not same(name) & code.calls)
                connect(function, name, unit_name, tail, site)
        if code:
            seen = code.calls | code.jumps
            direct = {n.rsplit(":", 1)[-1] for n, _ in outgoing[id(unit)].get(title, [])} if unit else set()
            for name in sorted(seen - listed):
                if name not in listed:
                    listed |= same(name)
                    connect(function, name, unit_name, False, "object code")
            if code.runs_on and code.falls_into:
                connect(function, code.falls_into, unit_name, False, "object code")
            # GCC lists every call through a pointer, so a jump it does not list is a computed goto.
            computed_goto = unit is not None and code.own_labels and not code.register_call
            if code.indirect and not compiler_indirect and not computed_goto and all(same(n) & seen for n in direct):
                function.unknowns.add(Unknown("indirect", function.label, "object code"))

    for name, found in sorted(symbols.items()):
        strong = {f.id for f in _bound(found, "global")}
        if len(strong) > 1:
            where = ", ".join(sorted(i.split("::")[0] for i in strong))
            warnings.append(f"'{name}' is defined more than once ({where}); using the deepest")
    if stale:
        warnings.append(f"ignored stale .ci entries that are not in the object file: {', '.join(stale[:5])}"
                        + (f" and {len(stale) - 5} more" if len(stale) > 5 else ""))
    if unmatched:
        warnings.append(
            f"{unmatched} of {len(ci_files)} .ci files have no matching object file; inline "
            "assembly, naked functions and tail calls in them were not checked"
        )
    _shorten_paths(functions)
    _separate_files(functions)
    return Build(functions, symbols, warnings, compilers, unmatched < len(ci_files), taken, passed, vectors, endless, replaced)
