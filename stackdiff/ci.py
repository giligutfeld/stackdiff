"""Parser for GCC's -fcallgraph-info=su (.ci) and -fstack-usage (.su) files."""

import re
from dataclasses import dataclass, field

INDIRECT = "__indirect_call"

# GCC does not escape quotes inside labels (C++ operator""), so the label match
# is greedy and anchored on what follows it.
_NODE = re.compile(r'^node: \{ title: "(.*?)" label: "(.*)"( shape : ellipse)? \}$')
_EDGE = re.compile(r'^edge: \{ sourcename: "(.*?)" targetname: "(.*?)"(?: label: "(.*)")? \}$')
_USAGE = re.compile(r"^(\d+) bytes \(([a-z,]+)\)$")


@dataclass
class Node:
    title: str
    label: str
    location: str
    defined: bool
    frame: int | None = None
    qualifier: str = ""


@dataclass
class Unit:
    nodes: dict[str, Node] = field(default_factory=dict)
    edges: list[tuple[str, str, str]] = field(default_factory=list)
    bad_lines: list[str] = field(default_factory=list)


def _symbol(title: str) -> str:
    """GCC marks names set with asm("name") by a star the symbol table does not have."""
    return title.replace(":*", ":").removeprefix("*")


def parse_ci(text: str) -> Unit:
    unit = Unit()
    for line in text.splitlines():
        line = line.strip()
        if match := _NODE.match(line):
            title, label, external = _symbol(match[1]), match[2], match[3]
            parts = label.split("\\n")
            node = Node(title, parts[0], parts[1] if len(parts) > 1 else "", not external)
            for part in parts[2:]:
                if usage := _USAGE.match(part):
                    node.frame, node.qualifier = int(usage[1]), usage[2]
                    break
            known = unit.nodes.get(title)
            if known is None or (node.defined and not known.defined):
                unit.nodes[title] = node
        elif match := _EDGE.match(line):
            unit.edges.append((_symbol(match[1]), _symbol(match[2]), match[3] or ""))
        elif line and line != "}" and not line.startswith("graph:"):
            unit.bad_lines.append(line)
    return unit


def parse_su(text: str) -> dict[str, tuple[int, str]]:
    """Map 'file:line:col' to (bytes, qualifier)."""
    usage = {}
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or not fields[1].isdigit():
            continue
        if match := re.match(r"(.*?:\d+:\d+):", fields[0]):
            usage[match[1]] = (int(fields[1]), fields[2])
    return usage
