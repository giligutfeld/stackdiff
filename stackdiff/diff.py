"""Compare two analysed builds."""

from collections import Counter
from dataclasses import dataclass, field

from . import StackDiffError
from .analyze import Analysis, Depth, Finding
from .build import load_build
from .config import Config, Entry


@dataclass
class Cause:
    label: str
    location: str
    before: int | None  # None: not on the deepest chain
    after: int | None

    @property
    def delta(self) -> int:
        return (self.after or 0) - (self.before or 0)


@dataclass
class EntryDiff:
    entry: Entry
    base: Depth | None
    head: Depth | None
    causes: list[Cause] = field(default_factory=list)
    new_unknowns: list[Finding] = field(default_factory=list)
    resolved_unknowns: list[Finding] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def delta(self) -> int | None:
        return self.head.bytes - self.base.bytes if self.base and self.head else None

    @property
    def over_budget(self) -> bool:
        return bool(self.head and self.entry.budget is not None and self.head.bytes > self.entry.budget)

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
        return "shrank" if self.delta < 0 else "unchanged"


@dataclass
class Report:
    entries: list[EntryDiff]
    warnings: list[str]
    single: bool = False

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
    return sorted(causes, key=lambda c: (-c.delta, c.label))


def _identity(finding: Finding) -> tuple[str, str]:
    return finding.unknown.kind, finding.unknown.function


def compare(base_dir, head_dir, config: Config) -> Report:
    if not config.entries:
        raise StackDiffError("the config has no [[entry]]; run 'stackdiff roots BUILD' for candidates")
    head = Analysis(load_build(head_dir, config.exclude), config)
    base = Analysis(load_build(base_dir, config.exclude), config) if base_dir is not None else None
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
    for entry in config.entries:
        after = head.depth(entry.name, entry.overhead)
        before = base.depth(entry.name, entry.overhead) if base else None
        if after is None and before is None:
            raise StackDiffError(f"entry '{entry.name}' not found in the build")
        result = EntryDiff(entry, before, after)
        if before and after:
            result.causes = _causes(before, after)
            old = {_identity(f) for f in before.unknowns}
            new = {_identity(f) for f in after.unknowns}
            result.new_unknowns = [f for f in after.unknowns if _identity(f) not in old]
            result.resolved_unknowns = [f for f in before.unknowns if _identity(f) not in new]
        if after is None:
            result.problems.append("entry point disappeared, so its budget is no longer checked")
        if result.over_budget and "budget" in config.fail_on:
            result.problems.append(f"{after.bytes - entry.budget} bytes over budget")
        if (result.delta or 0) > config.growth_bytes and "growth" in config.fail_on:
            result.problems.append(f"grew by {result.delta} bytes")
        if "unknown" in config.fail_on and (result.new_unknowns or (base is None and after.unknowns)):
            result.problems.append("has unknown stack usage")
        results.append(result)
    return Report(results, warnings, base is None)
