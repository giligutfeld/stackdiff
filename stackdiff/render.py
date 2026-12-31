"""JSON and GitHub-flavoured Markdown output."""

from .analyze import FPU, Depth, Finding
from .diff import EntryDiff, Report
from .newlib import LARGE_ANGLES

MARKER = "<!-- stackdiff -->"
_LIMIT = 60_000  # GitHub rejects comments above 65536 characters
_FEW = 3  # unchanged entry points shown without a click
_STATUS = {
    "missing": "❌ entry point missing",
    "over-budget": "❌ over budget",
    "new": "🆕 new",
    "grew": "🔺 grew",
    "new-unknown": "❔ new unknown",
    "shrank": "🔽 shrank",
    "resized": "📏 other stack size",
    "unchanged": "✅ unchanged",
}
_KINDS = {
    "recursion": "recursion",
    "indirect": "function pointer",
    "dynamic": "dynamic allocation",
    "assembly": "assembly",
    "external": "no stack data",
    "ambiguous": "ambiguous symbol",
    "unverified": "assembly not checked",
}


def _code(text: str) -> str:
    """Code span that is safe in tables, whatever a symbol name contains."""
    text = text.replace("\n", " ").replace("`", "'").replace("|", "\\|")
    return f"`{text}`"


def _bytes(depth: Depth | None) -> str:
    if depth is None:
        return "—"
    return f"{depth.bytes}{' + ?' if depth.unknowns else ''}"


def _finding(finding: Finding) -> str:
    unknown = finding.unknown
    text = f"**{_KINDS[unknown.kind]}**: {_code(unknown.function)}"
    if unknown.kind != "external" and unknown.detail not in ("", unknown.function):
        text += f" ({_code(unknown.detail)})"
    if len(finding.path) > 1:
        path = [_code(p) for p in finding.path[:-1]]
        if len(path) > 4:
            path[2:-1] = ["…"]
        text += " via " + " → ".join(path)
    return text


def _chain(depth: Depth, before: dict[str, int] | None) -> list[str]:
    lines = ["| Function | Bytes | Was | Location |", "|---|--:|--:|---|"] if before is not None else [
        "| Function | Bytes | Location |", "|---|--:|---|"]
    for step in depth.chain:
        size = f"{step.bytes} (tail call)" if step.tail else str(step.bytes)
        was = f" {before.get(step.key, '—')} |" if before is not None else ""
        place = _code(step.location) if step.location else ""
        if step.label == FPU:
            place = "used by " + place
        lines.append(f"| {_code(step.label)} | {size} |{was} {place} |")
    return lines


def _facts(item: EntryDiff) -> list[str]:
    lines = [f"- ❌ {problem}" for problem in item.problems]
    if item.resized:
        lines.append(f"- 📏 Its stack went from {item.base_budget} to {item.budget} bytes")
    for cause in item.causes:
        if cause.label == FPU:
            what = f"now saved too, because {_code(cause.location)} uses the FPU" if cause.after else \
                "no longer saved, because nothing here uses the FPU now"
        elif cause.replaces:
            what = f"({cause.after} bytes) took the place of {_code(cause.replaces)}, same size"
        elif cause.before is None:
            what = f"joined the deepest chain ({cause.after} bytes)"
        elif cause.after is None:
            what = f"left the deepest chain ({cause.before} bytes)"
        else:
            what = f"{cause.before} → {cause.after} bytes"
        change = f"{cause.delta:+d}" if cause.delta else "0"
        lines.append(f"- {change}: {_code(cause.label)} {what}")
    for step in item.head.chain if item.head else ():
        if step.label in LARGE_ANGLES and step.bytes:
            below = sum(s.bytes for s in item.head.chain[item.head.chain.index(step):])
            lines.append(f"- ℹ️ {below} of these bytes are for {_code(step.label)}, which `sin`, `cos` and `tan` call only for angles "
                         f"above {LARGE_ANGLES[step.label]} radians. To leave it out: `[assume.{step.label}]` `stack = 0`")
    lines += [f"- ❔ New unknown: {_finding(f)}" for f in item.new_unknowns[:10]]
    if len(item.new_unknowns) > 10:
        lines.append(f"- … and {len(item.new_unknowns) - 10} more new unknowns")
    if item.resolved_unknowns:
        lines.append(f"- {len(item.resolved_unknowns)} unknown(s) no longer present")
    if item.moved_unknowns:
        names = ", ".join(_code(f.unknown.function) for f in item.moved_unknowns[:5])
        lines.append(f"- {len(item.moved_unknowns)} existing unknown(s) now reported in {names}")
    return lines


def _same_reason(item: EntryDiff) -> tuple:
    """Entry points with equal keys changed for the same reason, whichever way they reach it."""
    return (item.status, tuple(item.problems), item.resized and (item.base_budget, item.budget),
            tuple((c.label, c.before, c.after, c.replaces, c.label == FPU and c.location) for c in item.causes),
            tuple((f.unknown.kind, f.unknown.function) for f in item.new_unknowns),
            len(item.resolved_unknowns), tuple(f.unknown.function for f in item.moved_unknowns))


def _section(items: list[EntryDiff]) -> list[str]:
    names = ", ".join(_code(i.entry.name) for i in items[:4])
    more = f" and {len(items) - 4} more" if len(items) > 4 else ""
    lines = [f"### {names}{more}", "", *_facts(items[0])]
    chains = [item for item in items if item.head]
    if chains:
        lines += ["", f"<details><summary>Deepest known call chain{'s' if len(chains) > 1 else ''}</summary>", ""]
        for item in chains:
            before = None
            if item.base:
                before = {}
                for step in item.base.chain:
                    before[step.key] = before.get(step.key, 0) + step.bytes
            lines += [*_chain(item.head, before), ""]
        lines.append("</details>")
    return [*lines, ""]


def _row(item: EntryDiff, single: bool) -> str:
    budget = "—" if item.budget is None else str(item.budget)
    if item.resized:
        budget = f"{item.base_budget} → {budget}"
    if single:
        status = "❌ over budget" if item.over_budget else ""
        return f"| {_code(item.entry.name)} | {_bytes(item.head)} | {budget} | {status} |"
    delta = "—" if item.delta is None else f"{item.delta:+d}" if item.delta else "0"
    return (f"| {_code(item.entry.name)} | {_bytes(item.base)} | {_bytes(item.head)} "
            f"| {delta} | {budget} | {_STATUS[item.status]} |")


def markdown(report: Report) -> str:
    quiet, interesting = [], []
    for item in report.entries:
        unchanged = item.status == "unchanged" and not item.problems and not report.single
        (quiet if unchanged else interesting).append(item)
    grew = sum(1 for e in report.entries if (e.delta or 0) > 0)
    if report.single:
        title = "Stack usage"
    elif report.failed:
        title = "❌ Stack usage: action needed"
    elif grew:
        title = f"🔺 Stack usage grew for {grew} of {len(report.entries)} entry points"
    elif any(e.new_unknowns for e in report.entries):
        title = "❔ Stack usage has new unknowns"
    else:
        title = "✅ Stack usage did not grow"
    lines = [MARKER, f"## {title}", ""] + [report.origin, ""] * bool(report.origin)
    header = ["| Entry point | Base | Head | Change | Budget | |", "|---|--:|--:|--:|--:|---|"]
    if report.single:
        header = ["| Entry point | Stack | Budget | |", "|---|--:|--:|---|"]
    shown, hidden = (interesting, quiet) if len(quiet) > _FEW else (report.entries, [])
    if shown:
        lines += [*header, *(_row(e, report.single) for e in shown), ""]
    if hidden:
        lines += [f"<details><summary>{len(hidden)} unchanged entry points</summary>", "",
                  *header, *(_row(e, False) for e in hidden), "", "</details>", ""]
    if any(d and d.unknowns for e in report.entries for d in (e.base, e.head)):
        lines += ["`+ ?` means the total also includes code whose stack use is unknown, "
                  "so staying within budget is not proven.", ""]
    if report.measured:
        lines += [f"{report.measured} library function(s) in these totals were measured from machine code.", ""]
    reasons: dict[tuple, list[EntryDiff]] = {}
    for number, item in enumerate(interesting):
        reasons.setdefault((number,) if report.single else _same_reason(item), []).append(item)
    for items in reasons.values():
        if report.single or items[0].problems or items[0].status != "over-budget" or items[0].delta or items[0].new_unknowns \
                or items[0].resized:
            lines += _section(items)
    if report.uncovered:
        lines += [f"<details><summary>{len(report.uncovered)} grown frame(s) outside every entry point"
                  "</summary>", ""]
        lines += [f"- {c.delta:+d}: {_code(c.label)} {c.before} → {c.after} bytes ({_code(c.location)})"
                  for c in report.uncovered[:20]]
        if len(report.uncovered) > 20:
            lines.append(f"- … and {len(report.uncovered) - 20} more")
        lines += ["", "</details>", ""]
    grouped: dict[tuple[str, str], tuple[Finding, list[str]]] = {}
    for item in report.entries:
        for found in item.head.unknowns if item.head else ():
            key = found.unknown.kind, found.unknown.function
            grouped.setdefault(key, (found, []))[1].append(item.entry.name)
    if grouped:
        lines += [f"<details><summary>All unknowns ({len(grouped)})</summary>", "",
                  "| Unknown | Entry points |", "|---|---|"]
        for found, names in sorted(grouped.values(), key=lambda g: -len(g[1]))[:60]:
            where = ", ".join(_code(n) for n in names[:4]) + (f" +{len(names) - 4}" if len(names) > 4 else "")
            lines.append(f"| {_finding(found)} | {where} |")
        if len(grouped) > 60:
            lines += ["", f"… and {len(grouped) - 60} more"]
        lines += ["", "</details>", ""]
    if report.warnings:
        lines += ["<details><summary>Warnings</summary>", ""]
        lines += [f"- {w}" for w in report.warnings[:30]] + ["", "</details>", ""]
    text = "\n".join(lines)
    if len(text) > _LIMIT:
        kept = text[:_LIMIT].rsplit("\n", 1)[0]
        kept += "\n</details>" * (kept.count("<details>") - kept.count("</details>"))
        text = kept + "\n\n_Report truncated; see the JSON output for everything._\n"
    return text


def _depth_json(depth: Depth | None) -> dict | None:
    if depth is None:
        return None
    return {
        "bytes": depth.bytes,
        "complete": not depth.unknowns,
        "chain": [
            {"function": s.label, "location": s.location, "bytes": s.bytes, "tail_call": s.tail}
            for s in depth.chain
        ],
        "unknowns": [_finding_json(f) for f in depth.unknowns],
    }


def _finding_json(finding: Finding) -> dict:
    unknown = finding.unknown
    return {"kind": unknown.kind, "function": unknown.function, "detail": unknown.detail,
            "path": finding.path}


def as_json(report: Report) -> dict:
    return {
        "schema": 1,
        "failed": report.failed,
        "warnings": report.warnings,
        "measured_library_functions": report.measured,
        "uncovered_growth": [
            {"function": c.label, "location": c.location, "before": c.before, "after": c.after}
            for c in report.uncovered
        ],
        "entries": [
            {
                "name": e.entry.name,
                "budget": e.budget,
                "base_budget": e.base_budget,
                "status": e.status,
                "delta": e.delta,
                "problems": e.problems,
                "base": _depth_json(e.base),
                "head": _depth_json(e.head),
                "causes": [
                    {"function": c.label, "location": c.location, "before": c.before,
                     "after": c.after, "delta": c.delta, "replaces": c.replaces or None}
                    for c in e.causes
                ],
                "moved_unknowns": [_finding_json(f) for f in e.moved_unknowns],
                "new_unknowns": [_finding_json(f) for f in e.new_unknowns],
            }
            for e in report.entries
        ],
    }
