"""Compare two analysed builds."""

from collections import Counter
from dataclasses import dataclass, field

from . import StackDiffError
from .analyze import FPU, Analysis, Depth, Finding
from .config import IMAGE, Config, Entry
from .library import load
from .newlib import ASSERT
from .stacks import TaskStack, task_stacks


@dataclass
class Cause:
    label: str
    location: str
    before: int | None  # None: not on the deepest chain
    after: int | None
    replaces: str = ""  # function of equal size that left the chain, usually a rename

    @property
    def delta(self) -> int:
        return (self.after or 0) - (self.before or 0)


@dataclass
class EntryDiff:
    entry: Entry
    base: Depth | None
    head: Depth | None
    base_budget: int | None = None  # differs from the other when a change gives a task another stack
    budget: int | None = None
    causes: list[Cause] = field(default_factory=list)
    new_unknowns: list[Finding] = field(default_factory=list)
    resolved_unknowns: list[Finding] = field(default_factory=list)
    moved_unknowns: list[Finding] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def delta(self) -> int | None:
        return self.head.bytes - self.base.bytes if self.base and self.head else None

    @property
    def over_budget(self) -> bool:
        return bool(self.head and self.budget is not None and self.head.bytes > self.budget)

    @property
    def resized(self) -> bool:
        return None not in (self.base_budget, self.budget) and self.base_budget != self.budget

    @property
    def status(self) -> str:
        if self.head is None:
            return "missing"
        if self.over_budget:
            return "over-budget"
        if self.base is None:
            return "new"
        if self.delta > 0:
            return "grew"
        if self.new_unknowns:
            return "new-unknown"
        return "shrank" if self.delta < 0 else "resized" if self.resized else "unchanged"


@dataclass
class Report:
    entries: list[EntryDiff]
    warnings: list[str]
    uncovered: list[Cause] = field(default_factory=list)
    single: bool = False
    measured: int = 0  # library functions in the totals, sized from machine code
    origin: str = ""  # where the entries come from, when there is no config file

    @property
    def failed(self) -> bool:
        return any(entry.problems for entry in self.entries)


def _causes(base: Depth, head: Depth) -> list[Cause]:
    before, after, info = Counter(), Counter(), {}
    for step in base.chain:
        before[step.key] += step.bytes
        info[step.key] = step
    for step in head.chain:
        after[step.key] += step.bytes
        info[step.key] = step
    causes = [
        Cause(step.label, step.location, before.get(key), after.get(key))
        for key, step in info.items()
        if before.get(key, 0) != after.get(key, 0)
    ]
    causes.sort(key=lambda c: (-c.delta, c.label))
    for joined in [c for c in causes if c.before is None and c.label != FPU]:
        for left in causes:
            if left.label != FPU and left.after is None and left.before == joined.after:
                joined.before, joined.replaces = left.before, left.label
                causes.remove(left)
                break
    return causes


def _identity(finding: Finding) -> tuple[str, str, str]:
    return finding.unknown.kind, finding.unknown.function, finding.file


def _split_unknowns(before: Depth, after: Depth) -> tuple[list, list, list]:
    """Classify unknowns as new, gone, or merely moved.

    Inlining and renaming change which function an unknown is reported in. An
    unknown under a new name is only new when its file has more of that kind.
    """
    old = {_identity(f): len(f.sites) for f in before.unknowns}
    current = {_identity(f) for f in after.unknowns}

    def tally(depth: Depth) -> Counter:
        count, seen = Counter(), set()
        for finding in depth.unknowns:
            group = finding.unknown.kind, finding.file
            items = finding.sites if finding.unknown.kind == "indirect" else {finding.unknown.function}
            count[group] += len({(group, i) for i in items} - seen)
            seen |= {(group, i) for i in items}
        return count

    was, now = tally(before), tally(after)
    fresh, moved = [], []
    for finding in after.unknowns:
        group = finding.unknown.kind, finding.file
        if _identity(finding) in old:
            if finding.unknown.kind == "indirect" and len(finding.sites) > old[_identity(finding)] \
                    and now[group] > was[group]:
                fresh.append(finding)
        else:
            same = finding.unknown.kind != "external" and now[group] <= was[group]
            (moved if same else fresh).append(finding)
    gone = [f for f in before.unknowns if _identity(f) not in current]
    return fresh, gone[len(moved):], moved


def _uncovered(base: Analysis, head: Analysis, names: list[str]) -> list[Cause]:
    """Frames that changed in code no entry point reaches."""
    before, after = {}, {}
    for frames, analysis in ((before, base), (after, head)):
        for function in analysis.build.functions.values():
            if function.library:
                continue
            frames[function.key] = max(function.frame, frames.get(function.key, (0,))[0]), function
    reached = head.reached(names)
    changed = [
        Cause(function.label, function.path, before[key][0], frame)
        for key, (frame, function) in after.items()
        if key in before and key not in reached and frame > before[key][0]
    ]
    return sorted(changed, key=lambda c: (-c.delta, c.label))


def _measure(entry: Entry, analysis: Analysis, stacks: dict[str, TaskStack]) -> tuple[Depth | None, int | None]:
    """How deep an entry point goes in one build, and the budget it has there."""
    budget, overhead, fpu_overhead = entry.budget, entry.overhead, entry.fpu_overhead
    if budget == IMAGE:
        budget = None
        if stack := next((stacks[f.id] for f in analysis.build.find(entry.name) if f.id in stacks), None):
            budget = stack.size
            overhead = stack.overhead if overhead is None else overhead
            fpu_overhead = stack.fpu_overhead if fpu_overhead is None else fpu_overhead
    return analysis.depth(entry.name, overhead or 0, fpu_overhead or 0), budget


def compare(base_dir, head_dir, config: Config, head: Analysis | None = None) -> Report:
    """head: what head_dir gives with this config, if that is known already."""
    if not config.entries:
        raise StackDiffError("the config has no [[entry]]; run 'stackdiff roots BUILD' for candidates")
    head = head or Analysis(load(head_dir, config), config)
    base = Analysis(load(base_dir, config), config, newer=head.build) if base_dir is not None else None
    warnings = [*head.build.warnings, *head.warnings]
    if base:
        warnings += [f"base: {w}" for w in base.build.warnings if w not in warnings]
        compilers = base.build.compilers, head.build.compilers
        if all(compilers) and compilers[0] != compilers[1]:
            warnings.append("base and head were built with different compilers; "
                            "differences may not come from this change")
        if base.build.has_objects != head.build.has_objects:
            warnings.append("only one build has object files, so the two are not measured alike")

    results = []
    stacks = [task_stacks(a.build) if a and any(e.budget == IMAGE for e in config.entries) else {} for a in (base, head)]
    for entry in config.entries:
        after, budget = _measure(entry, head, stacks[1])
        before, base_budget = _measure(entry, base, stacks[0]) if base else (None, None)
        if after is None and before is None:
            raise StackDiffError(f"entry '{entry.name}' not found in the build")
        result = EntryDiff(entry, before, after, base_budget, budget if after else base_budget)
        if before and after:
            result.causes = _causes(before, after)
            (result.new_unknowns, result.resolved_unknowns,
             result.moved_unknowns) = _split_unknowns(before, after)
        elif base and after:
            result.new_unknowns = after.unknowns
        if after is None:
            result.problems.append("entry point disappeared, so its budget is no longer checked")
        elif entry.budget == IMAGE and budget is None:
            if base_budget is not None and "budget" in config.fail_on:
                result.problems.append("the size of its stack is no longer found in the image, so its budget is not checked")
            else:
                warnings.append(f"the size of the stack of '{entry.name}' was not found in the image, so its budget is not "
                                "checked; to check it, write the number in the config")
        if result.over_budget and "budget" in config.fail_on:
            already = before and base_budget is not None and before.bytes - base_budget
            result.problems.append(f"{after.bytes - budget} bytes over budget" + (
                f"; {already} over before this change" if (already or 0) > 0 else ""))
        if (result.delta or 0) > config.growth_bytes and "growth" in config.fail_on:
            result.problems.append(f"grew by {result.delta} bytes")
        if "unknown" in config.fail_on and (result.new_unknowns or (base is None and after.unknowns)):
            result.problems.append("has unknown stack usage")
        results.append(result)
    names = [e.name for e in config.entries]
    uncovered = _uncovered(base, head, names) if base else []
    failing = sum(1 for r in results if r.head and any(s.label == ASSERT for s in r.head.chain))
    if failing and ASSERT not in config.assume:
        warnings.append(f"the deepest chain of {failing} entry point(s) prints a failed assertion, which can hide growth "
                        f"elsewhere; to leave it out: [assume.{ASSERT}] stack = 0")
    keys = head.reached(names)
    measured = sum(1 for f in head.build.functions.values() if f.library and f.key in keys)
    if not config.libraries and any(f.unknown.kind == "external" for r in results if r.head for f in r.head.unknowns):
        warnings.append("some library functions have no stack data; name the linked ELF or libc.a in "
                        "'libraries' to measure them")
    return Report(results, warnings, uncovered, base is None, measured, config.origin)
