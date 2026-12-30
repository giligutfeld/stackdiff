"""Worst-case stack depth over the linked call graph."""

from dataclasses import dataclass, field, replace

from . import StackDiffError
from .build import Build, Edge, Function, Unknown
from .config import Config

_SEARCH_LIMIT = 20_000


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


@dataclass
class Depth:
    bytes: int
    chain: list[Step]
    unknowns: list[Finding] = field(default_factory=list)


def apply_assumptions(build: Build, config: Config) -> tuple[dict[str, int], list[str]]:
    """Fold user-supplied facts into the graph; returns recursion limits by id."""
    limits, warnings = {}, []
    for name, fact in config.assume.items():
        functions = build.find(name)
        if not functions and (external := build.functions.get(f"external::{name}")):
            functions = [external]
        if not functions:
            warnings.append(f"assume '{name}' matches no function")
        for function in functions:
            if fact.stack is not None:
                function.total = fact.stack
                function.edges, function.unknowns = [], set()
            if fact.frame is not None:
                function.frame = fact.frame
                # Without a body, what the function calls stays unknown.
                known = {"dynamic", "assembly"} | (set() if function.id.startswith("external::") else {"external"})
                function.unknowns = {u for u in function.unknowns if u.kind not in known}
            if fact.calls is not None:
                function.unknowns = {u for u in function.unknowns if u.kind != "indirect"}
                for callee in fact.calls:
                    targets = build.find(callee)
                    if not targets:
                        raise StackDiffError(f"assume '{name}': callee '{callee}' not found")
                    function.edges += [Edge(t.id, False, "config") for t in targets]
            if fact.recursion is not None:
                limits[function.id] = fact.recursion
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
    def __init__(self, build: Build, config: Config):
        self.build = build
        self.limits, self.warnings = apply_assumptions(build, config)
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
        if limits:
            # Between two entries to limited functions, every other one runs at most once,
            # unless some cycle avoids the limited functions altogether.
            free = [i for i in group if i not in limits]
            fixed = sum(functions[i].frame * count for i, count in limits.items())
            other, rounds = sum(functions[i].frame for i in free), sum(limits.values())
            rest = max(
                (self.best[e.target] for i in group for e in functions[i].edges if e.target in self.best),
                key=lambda item: item[0], default=(0, []),
            )
            for member in group:
                own = fixed + other * (rounds + (member not in limits))
                self.best[member] = (own + rest[0], [(member, own, False), *rest[1]])
            for loop in _components({i: replace(functions[i], edges=[
                    e for e in functions[i].edges if e.target in free]) for i in free}):
                edges = [e for i in loop for e in functions[i].edges if e.target in loop]
                if not all(e.tail for e in edges):
                    self._mark_cycle(loop)
            return
        self._mark_cycle(group)
        for member in group:
            self.best[member] = self._simple_path(member, members, exits)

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

    def depth(self, name: str, overhead: int = 0) -> Depth | None:
        roots = self.build.find(name)
        if not roots:
            return None
        value, chain = max((self.best[r.id] for r in roots), key=lambda item: item[0])
        steps = [self._step(*item) for item in chain]
        if overhead:
            steps.insert(0, Step("(overhead)", "configured overhead", "", overhead))
        return Depth(value + overhead, steps, self._unknowns([r.id for r in roots]))

    def _step(self, identity: str, size: int, tail: bool) -> Step:
        function = self.build.functions[identity]
        return Step(function.key, function.label, function.path, size, tail)

    def _unknowns(self, roots: list[str]) -> list[Finding]:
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
                    found[same] = Finding(unknown, path[::-1], file, set())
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
        called = {e.target for f in self.build.functions.values() for e in f.edges if e.target != f.id}
        return [f for f in self.build.functions.values()
                if f.id not in called and not f.id.startswith("external::")]
