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


def _suffixes(name: str) -> list[str]:
    """What GCC added to the name of a copy or part of a function: f.part.0 -> [part]."""
    return re.findall(r"\.([a-z]+)", name)


class StackUsage:
    """The contents of a .su file. Copies of a function share its location."""

    def __init__(self, text: str) -> None:
        self._at: dict[str, list[tuple[str, int, str]]] = {}
        for line in text.splitlines():
            fields = line.split("\t")
            if len(fields) == 3 and fields[1].isdigit() and (match := re.match(r"(.*?:\d+:\d+):(.*)", fields[0])):
                self._at.setdefault(match[1], []).append((match[2], int(fields[1]), fields[2]))

    def find(self, node: Node) -> tuple[int | None, str]:
        """(bytes, qualifier) of a function: the largest, when the file does not tell candidates apart."""
        found = self._at.get(node.location, [])
        found = [f for f in found if _suffixes(f[0]) == _suffixes(node.label)] or found
        found = [f for f in found if node.label.endswith(f[0])] or found
        _, size, qualifier = max(found, key=lambda f: (f[2] == "dynamic", f[1]), default=("", None, ""))
        return size, qualifier
