"""Worst-case stack depth over the linked call graph."""

from dataclasses import dataclass, field, replace

from .build import Build, Edge, Function, Unknown
from .config import MEASURED, Config
from .library import IMAGE_CALL
from .newlib import AT_MOST_ONCE

_SEARCH_LIMIT = 20_000
_ROUND_LIMIT = 1_000
OVERHEAD = "interrupt or task switch"
_UNSEEN = "indirect", "external"  # unknowns that stand for code which may do anything
FPU = "FPU registers"  # step of a chain; its location is the function that uses them


@dataclass
class Step:
    key: str
    label: str
    location: str
    bytes: int
    tail: bool = False


@dataclass
class Finding:
    unknown: Unknown
    path: list[str]
    file: str
    sites: set[str]
    function: Function | None = None


@dataclass
class Depth:
    bytes: int
    chain: list[Step]
    unknowns: list[Finding] = field(default_factory=list)


def apply_assumptions(build: Build, config: Config, newer: Build | None = None) -> tuple[dict[str, int], list[str]]:
    """Fold user-supplied facts into the graph; returns recursion limits by id.

    newer: the build after this one. A callee that only it has cannot be called yet.
    """
    limits, warnings, missing = {}, [], {}
    for name in {*config.assume, *(c for fact in config.assume.values() for c in fact.calls or ())}:
        if build.linker and not build.find(name):
            build.linker.add(name)
    named, patterns = [], []
    for name, fact in config.assume.items():
        functions = build.find(name)
        if not functions and (external := build.functions.get(f"external::{name}")):
            functions = [external]
        (patterns if not functions and "*" in name else named).append((name, fact, functions))
    settled = {f.id for _, _, functions in named for f in functions}
    for name, fact, functions in named + patterns:
        pattern = not functions and "*" in name
        if pattern:  # a name of its own beats a pattern
            functions = [f for f in build.match(name) if f.id not in settled]
        if not functions:
            warnings.append(f"assume '{name}' matches no function")
        for function in functions:
            if fact.stack is not None:
                function.total = fact.stack
                function.opaque = any(u.kind in _UNSEEN for u in function.unknowns)
                function.replaced, function.edges, function.unknowns = function.edges, [], set()
            if fact.frame == MEASURED:
                # Nothing was measured if SP comes from a register or execution runs past the end.
                function.unknowns = {u for u in function.unknowns if not (
                    u.kind == "assembly" and u.detail.startswith(("code moves", "accesses")))}
            elif fact.frame is not None:
                function.frame = fact.frame
                # Without a body, what the function calls stays unknown.
                bodiless = function.id.startswith("external::") and not function.library
                known = {"dynamic", "assembly"} | (set() if bodiless else {"external"})
                function.unknowns = {u for u in function.unknowns if u.kind not in known}
            # A pattern's answer about pointers is for the functions that call through one.
            if fact.calls is not None and (not pattern or any(u.kind == "indirect" for u in function.unknowns)):
                function.unknowns = {u for u in function.unknowns if u.kind != "indirect"}
                function.edges = [e for e in function.edges if e.site != IMAGE_CALL]
                for callee in fact.calls:
                    targets = build.find(callee) or (
                        [f for f in build.match(callee) if f is not function] if "*" in callee else [])
                    if not targets and not (newer and (newer.find(callee) or "*" in callee and newer.match(callee))):
                        function.unknowns.add(Unknown("indirect", function.label, f"'{callee}' from the config is not in this build"))
                        missing[callee] = name
                    function.edges += [Edge(t.id, False, "config") for t in targets]
            if fact.recursion is not None:
                limits[function.id] = fact.recursion
    warnings += [f"assume '{name}': callee '{callee}' is not in this build; it may be misspelled, or inlined" for callee, name in missing.items()]
    return limits, warnings


def _components(functions: dict[str, Function]) -> list[list[str]]:
    """Tarjan's algorithm, iterative; callees come before their callers."""
    index, low, on_stack, stack, result = {}, {}, set(), [], []
    for root in functions:
        if root in index:
            continue
        work = [(root, iter(functions[root].edges))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        while work:
            node, edges = work[-1]
            for edge in edges:
                target = edge.target
                if target not in index:
                    index[target] = low[target] = len(index)
                    stack.append(target)
                    on_stack.add(target)
                    work.append((target, iter(functions[target].edges)))
                    break
                if target in on_stack:
                    low[node] = min(low[node], index[target])
            else:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[node])
                if low[node] == index[node]:
                    group = []
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        group.append(member)
                        if member == node:
                            break
                    result.append(group)
    return result


class Analysis:
    def __init__(self, build: Build, config: Config, newer: Build | None = None):
        self.build = build
        self.limits, self.warnings = apply_assumptions(build, config, newer)
        self.best: dict[str, tuple[int, list[tuple[str, int, bool]]]] = {}
        self.cycles: dict[str, str] = {}
        for group in _components(build.functions):
            self._solve(group)

    def _options(self, function: Function, best) -> tuple[int, list]:
        """Deepest of: the function alone, a call on top of it, a call replacing it."""
        value, chain = function.frame, [(function.id, function.frame, False)]
        for edge in function.edges:
            if edge.target not in best:
                continue
            below, rest = best[edge.target]
            own = 0 if edge.tail else function.frame
            if own + below > value:
                value, chain = own + below, [(function.id, own, edge.tail), *rest]
        return value, chain

    def _solve(self, group: list[str]) -> None:
        functions = self.build.functions
        members = set(group)
        inner = [(i, e) for i in group for e in functions[i].edges if e.target in members]
        if not inner:
            function = functions[group[0]]
            if function.total is not None:
                self.best[function.id] = (function.total, [(function.id, function.total, False)])
            else:
                self.best[function.id] = self._options(function, self.best)
            return
        exits = {i: self._options(functions[i], self.best) for i in group}
        if all(edge.tail for _, edge in inner):
            # A loop of tail calls reuses one frame, so it does not grow.
            deepest = max(exits.values(), key=lambda item: item[0])
            for member in group:
                self.best[member] = exits[member] if exits[member][0] == deepest[0] else (
                    deepest[0], [(member, 0, True), *deepest[1]])
            return
        limits = {i: self.limits[i] for i in group if i in self.limits}
        if all(functions[i].library for i in group):
            limits = {i: 1 for i in group if functions[i].name in AT_MOST_ONCE} | limits
        if limits:
            # Between two entries to limited functions, every other one runs at most once,
            # unless some cycle avoids the limited functions altogether.
            free = [i for i in group if i not in limits]
            loops = _components({i: replace(functions[i], edges=[
                e for e in functions[i].edges if e.target in free]) for i in free})
            if sum(limits.values()) <= _ROUND_LIMIT and all(
                    len(loop) == 1 and all(e.target != loop[0] for e in functions[loop[0]].edges) for loop in loops):
                self._bounded(limits, [loop[0] for loop in loops], exits)
                return
            fixed = sum(functions[i].frame * count for i, count in limits.items())
            other, rounds = sum(functions[i].frame for i in free), sum(limits.values())
            rest = max(
                (self.best[e.target] for i in group for e in functions[i].edges if e.target in self.best),
                key=lambda item: item[0], default=(0, []),
            )
            for member in group:
                own = fixed + other * (rounds + (member not in limits))
                self.best[member] = (own + rest[0], [(member, own, False), *rest[1]])
            for loop in loops:
                edges = [e for i in loop for e in functions[i].edges if e.target in loop]
                if not all(e.tail for e in edges):
                    self._mark_cycle(loop)
            return
        self._mark_cycle(group)
        for member in group:
            self.best[member] = self._simple_path(member, members, exits)

    def _bounded(self, limits: dict[str, int], free: list[str], exits: dict) -> None:
        """Deepest walk that enters limited functions at most as often as they allow together.

        free: the other functions of the cycle, callees first.
        """
        functions, rounds = self.build.functions, sum(limits.values())
        levels: list[dict[str, tuple[int, str]]] = []  # by entries left: bytes and the next function
        for left in range(rounds + 1):
            level: dict[str, tuple[int, str]] = {}
            for member in [*free, *limits]:
                best = exits[member][0], ""
                for target in {e.target for e in functions[member].edges if e.target in exits}:
                    if target not in limits:
                        below = level[target][0]
                    elif left:
                        below = levels[left - 1][target][0]
                    else:
                        continue
                    best = max(best, (functions[member].frame + below, target))
                level[member] = best
            levels.append(level)
        for start in exits:
            member, left, used = start, rounds - (start in limits), {}
            value = levels[left][start][0]
            while following := levels[left][member][1]:
                used[member] = used.get(member, 0) + functions[member].frame
                member, left = following, left - (following in limits)
            for step, size, _ in (rest := exits[member][1])[:1]:
                used[step] = used.get(step, 0) + size
            self.best[start] = value, [*((i, size, False) for i, size in used.items()), *rest[1:]]

    def _mark_cycle(self, group: list[str]) -> None:
        names = sorted({self.build.functions[i].label for i in group})
        text = " → ".join(names[:6]) + (" …" if len(names) > 6 else "")
        self.cycles.update(dict.fromkeys(group, text))

    def _simple_path(self, start: str, members: set[str], exits: dict) -> tuple[int, list]:
        """Deepest path that enters each function of a recursive group once."""
        functions = self.build.functions
        best = exits[start]
        prefix, visited, used, steps = [], {start}, 0, 0
        work = [(start, iter(functions[start].edges))]
        while work and steps < _SEARCH_LIMIT:
            node, edges = work[-1]
            for edge in edges:
                steps += 1
                if edge.target not in members or edge.target in visited:
                    continue
                own = 0 if edge.tail else functions[node].frame
                prefix.append((node, own, edge.tail))
                used += own
                value, chain = exits[edge.target]
                if used + value > best[0]:
                    best = (used + value, [*prefix, *chain])
                visited.add(edge.target)
                work.append((edge.target, iter(functions[edge.target].edges)))
                break
            else:
                work.pop()
                visited.discard(node)
                if prefix:
                    used -= prefix.pop()[1]
        return best

    def fpu_user(self, roots: list[str]) -> Function | None:
        """The nearest function that uses the FPU, or may do so for all we know.

        Unknown callees do not count, as they show in the result, unless the config gives a size that covers them.
        """
        queue = [(root, False) for root in roots]
        seen = set(queue)
        for identity, covered in queue:
            function = self.build.functions[identity]
            if function.total == 0:  # left out by the config
                continue
            covered |= function.total is not None
            unseen = function.opaque or any(u.kind in _UNSEEN for u in function.unknowns)
            if function.fpu or function.fpu is None and not function.unknowns or covered and unseen:
                return function
            for edge in function.edges + function.replaced:
                if (place := (edge.target, covered)) not in seen:
                    seen.add(place)
                    queue.append(place)
        return None

    def depth(self, name: str, overhead: int = 0, fpu_overhead: int = 0) -> Depth | None:
        roots = self.build.find(name)
        if not roots:
            return None
        value, chain = max((self.best[r.id] for r in roots), key=lambda item: item[0])
        steps = [self._step(*item) for item in chain]
        if fpu_overhead and (user := self.fpu_user([r.id for r in roots])):
            steps.insert(0, Step("(fpu)", FPU, user.label, fpu_overhead))
            value += fpu_overhead
        if overhead:
            steps.insert(0, Step("(overhead)", OVERHEAD, "", overhead))
        return Depth(value + overhead, steps, self.unknowns([r.id for r in roots]))

    def _step(self, identity: str, size: int, tail: bool) -> Step:
        function = self.build.functions[identity]
        return Step(function.key, function.label, function.path, size, tail)

    def unknowns(self, roots: list[str]) -> list[Finding]:
        functions = self.build.functions
        parent = {root: None for root in roots}
        queue, found, cycles = list(roots), {}, set()
        for identity in queue:
            unknowns = set(functions[identity].unknowns)
            if (cycle := self.cycles.get(identity)) and cycle not in cycles:
                cycles.add(cycle)
                unknowns.add(Unknown("recursion", functions[identity].label, cycle))
            for unknown in sorted(unknowns):
                file = "" if unknown.kind == "unverified" else functions[identity].file
                same = unknown.kind, unknown.function, file
                if same not in found:
                    path, at = [], identity
                    while at is not None:
                        path.append(functions[at].label)
                        at = parent[at]
                    found[same] = Finding(unknown, path[::-1], file, set(), functions[identity])
                found[same].sites.add(unknown.detail)
            for edge in functions[identity].edges:
                if edge.target not in parent:
                    parent[edge.target] = identity
                    queue.append(edge.target)
        return sorted(found.values(), key=lambda f: f.unknown)

    def reached(self, names: list[str]) -> set[str]:
        """Keys of every function reachable from the named entry points."""
        queue = [f.id for name in names for f in self.build.find(name)]
        seen = set(queue)
        for identity in queue:
            for edge in self.build.functions[identity].edges:
                if edge.target not in seen:
                    seen.add(edge.target)
                    queue.append(edge.target)
        return {self.build.functions[i].key for i in seen}

    def roots(self) -> list[Function]:
        """Functions nobody calls, without weak ones that another definition replaces."""
        called = {e.target for f in self.build.functions.values() for e in f.edges if e.target != f.id}
        replaced = {s.function.id for symbols in self.build.symbols.values() if any(s.binding == "global" for s in symbols)
                    for s in symbols if s.binding == "weak"}
        return [f for f in self.build.functions.values() if f.id not in called and f.id not in replaced
                and not f.library and not f.id.startswith("external::")]