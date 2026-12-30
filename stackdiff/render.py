"""JSON and GitHub-flavoured Markdown output."""

from .analyze import Depth, Finding
from .diff import EntryDiff, Report

MARKER = "<!-- stackdiff -->"
_LIMIT = 60_000  # GitHub rejects comments above 65536 characters
_STATUS = {
    "missing": "❌ entry point missing",
    "over-budget": "❌ over budget",
    "new": "🆕 new",
    "grew": "🔺 grew",
    "new-unknown": "❔ new unknown",
    "shrank": "🔽 shrank",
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
    if unknown.detail:
        text += f" ({_code(unknown.detail)})"
    if len(finding.path) > 1:
        text += " via " + " → ".join(_code(p) for p in finding.path[:-1])
    return text


def _chain(depth: Depth, before: dict[str, int] | None) -> list[str]:
    lines = ["| Function | Bytes | Was | Location |", "|---|--:|--:|---|"] if before is not None else [
        "| Function | Bytes | Location |", "|---|--:|---|"]
    for step in depth.chain:
        size = f"{step.bytes} (tail call)" if step.tail else str(step.bytes)
        was = f" {before.get(step.key, '—')} |" if before is not None else ""
        place = _code(step.location) if step.location else ""
        lines.append(f"| {_code(step.label)} | {size} |{was} {place} |")
    return lines


def _section(item: EntryDiff) -> list[str]:
    lines = [f"### {_code(item.entry.name)}", ""]
    lines += [f"- ❌ {problem}" for problem in item.problems]
    for cause in item.causes:
        if cause.before is None:
            what = f"joined the deepest chain ({cause.after} bytes)"
        elif cause.after is None:
            what = f"left the deepest chain ({cause.before} bytes)"
        else:
            what = f"{cause.before} → {cause.after} bytes"
        lines.append(f"- {cause.delta:+d}: {_code(cause.label)} {what}")
    lines += [f"- ❔ New unknown: {_finding(f)}" for f in item.new_unknowns[:10]]
    if len(item.new_unknowns) > 10:
        lines.append(f"- … and {len(item.new_unknowns) - 10} more new unknowns")
    if item.resolved_unknowns:
        lines.append(f"- {len(item.resolved_unknowns)} unknown(s) no longer present")
    if item.head:
        before = None
        if item.base:
            before = {}
            for step in item.base.chain:
                before[step.key] = before.get(step.key, 0) + step.bytes
        lines += ["", "<details><summary>Deepest known call chain</summary>", ""]
        lines += [*_chain(item.head, before), "", "</details>"]
    return [*lines, ""]


def markdown(report: Report) -> str:
    interesting = [e for e in report.entries
                   if e.status != "unchanged" or e.problems or (report.single)]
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
    lines = [MARKER, f"## {title}", ""]
    if report.single:
        lines += ["| Entry point | Stack | Budget | |", "|---|--:|--:|---|"]
    else:
        lines += ["| Entry point | Base | Head | Change | Budget | |", "|---|--:|--:|--:|--:|---|"]
    for item in report.entries:
        budget = "—" if item.entry.budget is None else str(item.entry.budget)
        status = _STATUS[item.status]
        if report.single:
            status = "❌ over budget" if item.over_budget else ""
            lines.append(f"| {_code(item.entry.name)} | {_bytes(item.head)} | {budget} | {status} |")
        else:
            delta = "—" if item.delta is None else f"{item.delta:+d}" if item.delta else "0"
            lines.append(f"| {_code(item.entry.name)} | {_bytes(item.base)} | {_bytes(item.head)} "
                         f"| {delta} | {budget} | {status} |")
    lines.append("")
    if any(d and d.unknowns for e in report.entries for d in (e.base, e.head)):
        lines += ["`+ ?` means the total also includes code whose stack use is unknown, "
                  "so staying within budget is not proven.", ""]
    for item in interesting:
        lines += _section(item)
    unknown = [(e, e.head.unknowns) for e in report.entries if e.head and e.head.unknowns]
    if unknown:
        count = len({(f.unknown.kind, f.unknown.function) for _, found in unknown for f in found})
        lines += [f"<details><summary>All unknowns ({count})</summary>", ""]
        for item, found in unknown:
            lines += [f"**{_code(item.entry.name)}**", ""]
            lines += [f"- {_finding(f)}" for f in found[:30]]
            if len(found) > 30:
                lines.append(f"- … and {len(found) - 30} more")
            lines.append("")
        lines += ["</details>", ""]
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
        "entries": [
            {
                "name": e.entry.name,
                "budget": e.entry.budget,
                "status": e.status,
                "delta": e.delta,
                "problems": e.problems,
                "base": _depth_json(e.base),
                "head": _depth_json(e.head),
                "causes": [
                    {"function": c.label, "location": c.location, "before": c.before,
                     "after": c.after, "delta": c.delta}
                    for c in e.causes
                ],
                "new_unknowns": [_finding_json(f) for f in e.new_unknowns],
            }
            for e in report.entries
        ],
    }
