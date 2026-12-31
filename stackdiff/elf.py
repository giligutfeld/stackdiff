"""Minimal ARM ELF object reader.

The compiler's stack report says nothing about inline assembly, naked
functions, weak symbols, aliases or tail calls. The object file does, so we
scan its Thumb code for exactly those facts.
"""

import itertools
import re
import struct
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field, replace

from .flow import HELPERS, Image, Section
from .tasks import Task, creates_tasks, find_tasks, main_stack
from .thumb import constant, decode, ends_flow, expand_imm, immediate12, table_jump, written

_ADDRESS = {2, 3, 26, 43, 44, 47, 48, 96}  # R_ARM_ABS32, REL32, GOT_BREL, (THM_)MOVW/MOVT, GOT_PREL
_CALL, _JUMPS = 10, {30, 51, 102, 103}  # R_ARM_THM_CALL, R_ARM_THM_JUMP*
_VECTORS = re.compile(r"^(?!\.text).*(?:vector|isr)", re.I)  # not .text.usart1_isr
_COLD = re.compile(r"\.cold(\.\d+)?$")
_VENEER = re.compile(r"^__(.+)_veneer$")
_LOCAL, _WEAK = 0, 2
_NOBITS = 8  # a section without contents
_PURE_CODE = 0x20000000  # a section that cannot be read as data, so ARMv6-M builds addresses from bytes


@dataclass
class Code:
    """What the machine code of one function does to the stack."""

    name: str
    binding: str  # "local", "global" or "weak"
    pushed: int = 0
    register_adjust: bool = False  # SP moved by an amount we could not resolve
    realign: int = 0  # most that rounding SP down can add
    spilled: int = 0  # argument registers stored next to stack arguments on entry
    repeats: bool = False  # SP moves down inside a loop
    stack_switch: bool = False
    stack_limit: bool = False  # sets PSPLIM, as RTOS ports for ARMv8-M do
    fpu: bool = False  # has floating-point instructions, so an interrupt saves their registers too
    indirect: bool = False
    register_call: bool = False  # ... by a call, not only by jumps
    own_labels: bool = False  # addresses inside the function are taken, as for a computed goto
    stray_jump: bool = False  # branches into the middle of other code
    open_end: bool = False  # execution can run past the end
    ends_in_call: bool = False  # ... if this last call returns
    returns: bool = False
    falls_into: str = ""  # symbol that follows an open end
    relative: bool = False  # makes an address from its own position that is not a constant here
    near: set[int] = field(default_factory=set)  # addresses it makes from its own position
    calls: set[str] = field(default_factory=set)
    jumps: set[str] = field(default_factory=set)

    @property
    def endless(self) -> bool:
        """Whether it never returns, like most RTOS tasks."""
        return not (self.returns or self.jumps or self.open_end)

    @property
    def runs_on(self) -> bool:
        """Whether execution continues into whatever follows.

        Compilers end a function in a call only if it does not return, and save LR first.
        """
        return self.open_end and not (self.ends_in_call and self.pushed)


@dataclass
class ObjectFile:
    functions: dict[str, Code] = field(default_factory=dict)
    aliases: dict[str, list[str]] = field(default_factory=dict)
    taken: set[str] = field(default_factory=set)  # symbols used by address instead of called
    passed: set[str] = field(default_factory=set)  # those used in code, not only in tables
    vectors: set[str] = field(default_factory=set)  # those used in a section named like a vector table
    tasks: dict[str, Task] = field(default_factory=dict)  # in a linked image, by function name
    main_stack: int | None = None  # size from the linker script
    image: Image | None = None  # when linked
    addresses: dict[str, int] = field(default_factory=dict)  # ... of its functions
    files: dict[str, str] = field(default_factory=dict)  # ... and for local ones the name of the source file
    fpu: bool = False  # compiled for a core with a floating-point unit, and to use it
    compiler: str = ""
    linked: bool = False


class _Registers:
    """What registers are known to hold, enough to follow how compilers move SP."""

    def __init__(self, constants: set[int]):
        self.constants = constants  # every value seen
        self.values: dict[int, int] = {}
        self.table: set[int] = set()  # loaded from a constant table by index: a switch
        self.indexed: set[int] = set()  # address of an entry in such a table
        self.near: set[int] = set()  # address in the function itself
        self.stack: set[int] = set()  # copy of SP
        self.aligned: set[int] = set()  # copy of SP rounded down to 8
        self.popped: set[int] = set()  # loaded from the stack

    def _kinds(self):
        return self.table, self.indexed, self.near, self.stack, self.aligned, self.popped

    def forget(self) -> None:
        self.values.clear()
        for kind in self._kinds():
            kind.clear()

    def step(self, data: bytes, pos: int, h1: int, h2: int | None) -> None:
        """Apply one instruction. Every register it may write loses its old value."""
        new = constant(self.values, data, pos, h1, h2)
        low, first, second = h1 & 7, h1 >> 3 & 7, h1 >> 6 & 7
        gains = []
        if h2 is None:
            one_constant = len({first, second} & set(self.values)) == 1
            if h1 & 0xFE00 == 0x1800 and one_constant:
                gains.append((self.indexed, low))
            elif (h1 & 0xFE00 == 0x5800 and one_constant) or (h1 & 0xFFC0 == 0x6800 and first in self.indexed):
                gains.append((self.table, low))
            elif h1 & 0xF800 == 0xA000:
                gains.append((self.near, h1 >> 8 & 7))
            elif h1 & 0xFF78 == 0x4668:
                gains.append((self.stack, low | h1 >> 4 & 8))
            elif h1 & 0xFE00 == 0xBC00:
                gains += [(self.popped, i) for i in range(8) if h1 >> i & 1]
        elif h1 == 0xF20F and h2 & 0x8000 == 0:
            gains.append((self.near, h2 >> 8 & 0xF))
        elif h1 & 0xFFF0 == 0xF020 and h2 & 0xF0FF == 0x0007 and h1 & 0xF in self.stack:
            gains.append((self.aligned, h2 >> 8 & 0xF))
        elif h1 == 0xE8BD:
            gains += [(self.popped, i) for i in range(13) if h2 >> i & 1]
        for register in written(h1, h2):
            self.values.pop(register, None)
            for kind in self._kinds():
                kind.discard(register)
        if new:
            self.values[new[0]] = new[1] & 0xFFFFFFFF
            self.constants.add(new[1] & 0xFFFFFFFF)
        for kind, register in gains:
            kind.add(register)


def _saved_sp(instructions: list) -> dict[int, int]:
    """Registers that from some position on only hold an SP already in use, or something above it."""
    established: dict[int, int] = {}
    other = set()
    for pos, h1, h2 in instructions:
        for register in written(h1, h2) & set(range(4, 12)) - other:
            if h2 is None:
                copies = h1 & 0xFF00 == 0xA800 | register << 8 or h1 & 0xFF7F == 0x4668 | register & 7 and h1 >> 4 & 8 == register & 8
                keeps = h1 & 0xFF00 == 0x3000 | register << 8 or h1 & 0xFE00 == 0xBC00  # adds rN, #n; pop
            else:
                adds = h1 & 0xFBE0 in (0xF100, 0xF200) and h2 & 0x8F00 == register << 8 and (
                    h1 & 0xFBE0 == 0xF200 or not expand_imm(immediate12(h1, h2)) >> 31)
                copies = adds and h1 & 0xF == 13
                keeps = adds and h1 & 0xF == register or h1 == 0xE8BD or (h1, h2) == (0xF85D, register << 12 | 0xB04)
            if copies:
                established.setdefault(register, pos)
            elif register in established and not keeps:
                other.add(register)
    return {register: pos for register, pos in established.items() if register not in other}


def _repeats(instructions: list, targets: dict[int, int], stops: set[int], points: set[int]) -> bool:
    """Whether execution can come back to any of these points."""
    order = [pos for pos, _, _ in instructions]
    after = {}
    for number, (pos, h1, h2) in enumerate(instructions):
        following = order[number + 1 : number + 2] if pos not in stops else []
        if table_jump(h1, h2) or (following and following[0] != pos + (2 if h2 is None else 4)):
            following = order  # a table, possibly read by the function just called: anywhere
        after[pos] = [*following, targets[pos]] if pos in targets else following
    for start in points:
        queue, seen = list(after[start]), set()
        while queue:
            if (pos := queue.pop()) == start:
                return True
            if pos not in seen:
                seen.add(pos)
                queue += after.get(pos, [])
    return False


def _scan(code: Code, data: bytes, start: int, end: int, is_data, branch, constants: set[int]) -> bool:
    """Record what the code does; returns whether it can run past its end."""
    instructions, targets, calls = decode(data, start, end, is_data)
    labels = {*targets.values(), *calls.values()}
    stops, grown = set(), set()  # where execution does not continue; where SP moves down
    for pos, _, h2 in instructions:
        if pos in calls:
            branch(pos, calls[pos], True)
        elif pos in targets:
            branch(pos, targets[pos], False)

    known, open_end, conditional = _Registers(constants), True, 0
    saved = _saved_sp(instructions)

    def grow(amount: int, spill: bool = False) -> None:
        if spill and not code.pushed and amount <= 16:
            code.spilled = amount
        code.pushed += amount
        grown.add(pos)

    def adjust(amount: int | None) -> None:
        if amount is None:
            code.register_adjust = True
        elif amount >> 31:
            grow((1 << 32) - amount)

    def reload(source: int, at: int) -> None:
        if source in known.aligned:  # interrupt handlers round SP down on entry
            code.realign += 4
        elif at <= saved.get(source, at) and not (code.realign and source in known.popped):
            code.register_adjust = True

    for pos, h1, h2 in instructions:
        if pos in labels:
            known.forget()
        if h2 is None:
            if h1 & 0xF800 == 0xA000:  # adr
                code.near.add((pos + 4 & ~3) + (h1 & 0xFF) * 4)
            elif h1 & 0xFF78 == 0x4478 and h1 & 0x87 != 0x87:  # add rN, pc
                offset = known.values.get(h1 & 7 | h1 >> 4 & 8)
                code.relative |= offset is None
                code.near.add(pos + 4 + (offset or 0) & 0xFFFFFFFF)
            if h1 & 0xFE00 == 0xB400:
                grow(4 * (h1 & 0x1FF).bit_count(), h1 & 0x1FF in (0x8, 0xC, 0xE, 0xF))  # up to and with r3
            elif h1 & 0xFF80 == 0xB080:
                grow(4 * (h1 & 0x7F), True)
            elif h1 & 0xFF87 == 0x4485:
                adjust(known.values.get(h1 >> 3 & 0xF))
            elif h1 & 0xFF87 == 0x4685:
                reload(h1 >> 3 & 0xF, pos)
            elif h1 & 0xFF87 in (0x4780, 0x4700, 0x4687, 0x4487):
                register = h1 >> 3 & 0xF
                by_table = h1 & 0xFF00 != 0x4700 and register in known.table
                # Without pop {pc} to skip the spilled arguments, Cortex-M0 returns through a register.
                returns = h1 & 0xFF87 == 0x4700 and code.spilled and register in known.popped
                code.register_call |= h1 & 0xFF87 == 0x4780
                code.indirect |= h1 & 0xFF87 == 0x4780 or (register != 14 and not by_table and not returns)
        else:
            base, single = h1 & 0xF, h1 & 0xFE80 == 0xF800
            if base == 13:
                if h1 & 0xFFE0 == 0xE920:  # stmdb sp!
                    grow(4 * h2.bit_count())
                elif h1 & 0xFFE0 in (0xE960, 0xE860):  # strd/ldrd with negative writeback
                    grow(4 * (h2 & 0xFF))
                elif single and h2 & 0x0B00 == 0x0900:  # any ldr/str with negative writeback
                    grow(h2 & 0xFF)
                elif h1 & 0xFFA0 == 0xED20:  # vpush
                    grow(4 * (h2 & 0xFE))
            code.fpu |= h1 & 0xEC00 == 0xEC00 and h2 & 0x0800 != 0 or h1 & 0xEF00 == 0xEF00  # with MVE and half floats
            immediate = h1 & 0xF800 == 0xF000 and not h2 & 0x8000
            if immediate and h1 & 0xFBFF in (0xF20F, 0xF2AF):  # adr
                distance = immediate12(h1, h2)
                code.near.add((pos + 4 & ~3) + (distance if h1 & 0xF0 == 0 else -distance))
            if (immediate or h1 & 0xFE00 == 0xEA00) and h2 >> 8 & 0xF == 13:
                operation = h1 & 0xFBE0
                plain = h2 & 0x70F0 == 0
                if immediate and base == 13 and operation in (0xF1A0, 0xF2A0):
                    grow(expand_imm(immediate12(h1, h2)) if operation == 0xF1A0 else immediate12(h1, h2))
                elif immediate and operation in (0xF100, 0xF200):
                    if base != 13:
                        reload(base, pos)
                    elif operation == 0xF100:
                        adjust(expand_imm(immediate12(h1, h2)))
                elif h1 & 0xFFEF == 0xEBAD and plain:
                    amount = known.values.get(h2 & 0xF)
                    adjust(-amount & 0xFFFFFFFF if amount is not None else None)
                elif h1 & 0xFFEF == 0xEB0D and plain:
                    adjust(known.values.get(h2 & 0xF))
                elif h1 & 0xFFEF == 0xEA4F and plain:
                    reload(h2 & 0xF, pos)
                else:
                    code.register_adjust = True
            elif h1 & 0xFF70 == 0xF850 and h2 >> 12 == 13:
                code.register_adjust = True
            elif h1 & 0xFF70 == 0xF850 and h2 >> 12 == 15:
                indexed = not h1 & 0x80 and base in known.near and h2 & 0x0FC0 == 0
                code.indirect |= not indexed and base != 13
            elif h1 & 0xFE50 == 0xE810 and h2 & 0x8000 and base != 13:
                code.indirect = True
            elif h1 & 0xFFE0 == 0xF380 and h2 & 0xFF00 == 0x8800 and h2 & 0x7F in (8, 9):
                code.stack_switch = True
            elif h1 & 0xFFE0 == 0xF380 and h2 == 0x880B:
                code.stack_limit = True
            elif h1 == 0xF3EF and h2 & 0xF07F == 0x8009:
                code.stack_switch = True
        known.step(data, pos, h1, h2)
        leaves = ends_flow(h1, h2)
        code.returns |= leaves and pos not in targets and h1 & 0xFF00 not in (0xDE00, 0xBE00) and not table_jump(h1, h2)
        ends = leaves and not conditional
        if h1 not in (0xBF00, 0x46C0) and (h1, h2) != (0xF3AF, 0x8000):  # padding
            open_end = not ends
            code.ends_in_call = h1 & 0xFF87 == 0x4780 if h2 is None else (
                h1 & 0xF800 == 0xF000 and h2 & 0xD000 == 0xD000)
        if ends:
            stops.add(pos)
            known.forget()
        if conditional:
            conditional -= 1
            known.forget()
        elif h2 is None and h1 & 0xFF00 == 0xBF00 and h1 & 0xF:
            conditional = 4 - ((h1 & 0xF) & -(h1 & 0xF)).bit_length() + 1
    if any(target <= at <= pos for pos, target in targets.items() for at in grown):
        code.repeats = _repeats(instructions, targets, stops, grown)
    return open_end


def parse_object(data: bytes, split_names: bool = False) -> ObjectFile | None:
    """Read a 32-bit ARM object or linked image; None for anything else.

    split_names: call same-named statics of a linked image "name@address" instead of leaving them out.
    """
    if len(data) < 52 or data[:6] != b"\x7fELF\x01\x01":
        return None
    kind, machine = struct.unpack_from("<HH", data, 16)
    if kind not in (1, 2) or machine != 40:
        return None
    table = struct.unpack_from("<I", data, 32)[0]
    size, count, names_index = struct.unpack_from("<HHH", data, 46)
    if count == 0:
        return None
    sections = [struct.unpack_from("<10I", data, table + i * size) for i in range(count)]

    def text(section: int, offset: int) -> str:
        begin = sections[section][4] + offset
        return data[begin : data.index(b"\0", begin)].decode("utf-8", "replace")

    result = ObjectFile(linked=kind == 2)
    symbols, by_section = [], {}
    sources, file = {}, ""  # by section, position and name
    maps: dict[int, list[tuple[int, bool]]] = {}
    for section in sections:
        if text(names_index, section[0]) == ".comment":
            raw = data[section[4] : section[4] + section[5]]
            result.compiler = raw.strip(b"\0").split(b"\0")[0].decode("utf-8", "replace")
        if section[1] == 0x70000003:
            result.fpu = _has_fpu(data[section[4] : section[4] + section[5]])
        if section[1] != 2:
            continue
        for offset in range(section[4], section[4] + section[5], 16):
            name, value, length, info, _, index = struct.unpack_from("<IIIBBH", data, offset)
            label = text(section[6], name)
            symbols.append((label, value, length, info, index))
            if result.linked and 0 < index < count:
                value -= sections[index][3]
            if info & 0xF == 4:
                file = label
            if index == 0 or index >= count or not sections[index][2] & 4 or sections[index][1] == _NOBITS:
                continue
            if not 0 <= value <= sections[index][5]:  # linkers count labels like __bss_start__ to any section
                continue
            if re.match(r"\$[tda](\.|$)", label):
                maps.setdefault(index, []).append((value, label[1] != "t"))
            elif info & 0xF == 2 or (info & 0xF == 0 and info >> 4 != _LOCAL and label):
                by_section.setdefault(index, []).append((value & ~1, length, label, info >> 4))
                if info >> 4 == _LOCAL:
                    sources[index, value & ~1, label] = file

    relocations: dict[int, dict[int, tuple[int, int]]] = {}
    used: dict[int, set[int]] = {}
    inside: list[tuple[int, int]] = []  # addresses taken relative to a section
    for section in sections:
        if section[1] == 9:
            target = relocations.setdefault(section[7], {})
            for offset in range(section[4], section[4] + section[5], 8):
                where, info = struct.unpack_from("<II", data, offset)
                if info & 0xFF == _CALL or info & 0xFF in _JUMPS:
                    target[where] = (info >> 8, info & 0xFF)
                elif info & 0xFF in _ADDRESS and section[7] < count and sections[section[7]][2] & 2:
                    # The symbol table may come after this section, so remember the number.
                    used.setdefault(info >> 8, set()).add(section[7])
                    if info & 0xFF == 2 and not result.linked:
                        inside.append((info >> 8, struct.unpack_from("<I", data, sections[section[7]][4] + where)[0]))

    for number, places in used.items():
        if number < len(symbols):
            result.taken.add(symbols[number][0])
            if any(sections[p][2] & 4 for p in places):
                result.passed.add(symbols[number][0])
            if any(_VECTORS.search(text(names_index, sections[p][0])) for p in places):
                result.vectors.add(symbols[number][0])

    labels: dict[int, set[int]] = {}
    for number, addend in inside:
        if number < len(symbols) and symbols[number][3] & 0xF == 3:
            labels.setdefault(symbols[number][4], set()).add(symbols[number][1] + addend)

    if split_names and result.linked:
        shared = Counter(entry[2] for entries in by_section.values() for entry in entries)
        for index, entries in by_section.items():
            by_section[index] = [
                (at, length, f"{label}@{sections[index][3] + at:x}" if shared[label] > 1 and bind == _LOCAL else label, bind)
                for at, length, label, bind in entries]

    absolute: dict[int, list[str]] = {}
    seen: dict[str, tuple[int, int]] = {}
    duplicates = set()
    for index, entries in by_section.items():
        for address, _, label, _ in entries:
            if result.linked:
                absolute.setdefault(sections[index][3] + address, []).append(label)
                if seen.setdefault(label, (index, address)) != (index, address):
                    duplicates.add(label)

    if result.linked:
        result.image = image = Image(struct.unpack_from("<I", data, 24)[0])
        constants = image.constants
        contents = {number: Section(s[3], data[s[4] : s[4] + s[5]], bool(s[2] & 1), bool(s[2] & 4))
                    for number, s in enumerate(sections) if s[2] & 2 and s[1] != _NOBITS}
        image.sections += contents.values()
        image.memory += (range(s[3], s[3] + s[5]) for s in sections if s[2] & 2)
        image.hidden = any(s[2] & _PURE_CODE for s in sections)
    else:
        constants = set()
    creations: list[tuple[str, int, int, int]] = []  # name, address, and from which function and position
    for index, entries in by_section.items():
        origin = sections[index][3] if result.linked else 0
        base, length = sections[index][4], sections[index][5]
        body = data[base : base + length]
        mapping = sorted(maps.get(index, []))
        starts = [m[0] for m in mapping]

        def is_data(pos, starts=starts, mapping=mapping):
            at = bisect_right(starts, pos) - 1
            return at >= 0 and mapping[at][1]

        if result.linked:
            contents[index].is_data = is_data
            contents[index].helpers = {at: HELPERS[label] for at, _, label, _ in entries if label in HELPERS}
        # Several symbols on one address are aliases; prefer the local/sized one
        # only as an arbitrary representative, all names resolve to each other.
        groups: dict[int, list] = {}
        for entry in entries:
            groups.setdefault(entry[0], []).append(entry)
        addresses = sorted(groups)
        for number, address in enumerate(addresses):
            following = addresses[number + 1] if number + 1 < len(addresses) else length
            span = max(e[1] for e in groups[address])
            end = address + span if span else following
            code = Code("", "")
            relocs = relocations.get(index, {})

            def branch(pos, target, is_call, code=code, address=address, end=end, origin=origin,
                       entries=entries, relocs=relocs):
                inside = address < target < end or (target == address and not is_call)
                if result.linked and not inside:
                    image.branches.append((origin + target, origin + address, pos))
                if pos in relocs:
                    symbol, _ = relocs[pos]
                    name, value, _, info, where = symbols[symbol]
                    if info & 0xF == 3:
                        names = _at(by_section.get(where, []), (value + target - pos) & ~1)
                    else:
                        names = [name]
                else:
                    if inside:
                        return
                    names = absolute.get(origin + target, []) if result.linked else _at(entries, target)
                    if not names and (before := [e for e in entries if e[0] <= target]):
                        # Hand-written code shares tails: charge the function it lands in.
                        names = [max(before)[2]]
                    code.stray_jump |= not names
                    names = [_VENEER.sub(r"\1", n) for n in names]
                (code.calls if is_call else code.jumps).update(names)
                if result.linked and (creator := next((n for n in names if creates_tasks(n)), None)):
                    creations.append((creator, origin + target, origin + address, pos))

            code.own_labels = any(address < at & ~1 < end for at in labels.get(index, ()))
            code.open_end = end > address and _scan(code, body, address, min(end, length), is_data, branch, constants)
            if result.linked:
                constants.update(origin + where & 0xFFFFFFFF | 1 for where in code.near)
                image.hidden |= code.relative
                image.functions[origin + address] = contents[index], address, min(end, length)
                if any(_COLD.search(entry[2].partition("@")[0]) for entry in groups[address]):
                    image.pieces.add(origin + address)
            if code.open_end and (after := next((a for a in range(end, end + 4) if a in groups), None)):
                code.falls_into = groups[after][0][2]
                if result.linked and code.runs_on:
                    image.continued.add(origin + after)
            names = [e[2] for e in groups[address]]
            for _, _, name, bind in groups[address]:
                binding = {_LOCAL: "local", _WEAK: "weak"}.get(bind, "global")
                result.functions[name] = replace(code, name=name, binding=binding)
                if binding == "local":
                    result.files[name] = sources.get((index, address, name.partition("@")[0]), "")
                result.aliases[name] = [n for n in names if n != name]

    if result.linked:
        # No relocations are left, so look for the addresses themselves.
        named = {address | 1: labels for address, labels in absolute.items()}
        result.passed.update(*(named[value] for value in constants & named.keys()))
        result.taken |= result.passed
        for section in sections:
            if section[1] == 1 and section[2] & 2:  # linker scripts often put tables next to the code
                words = memoryview(data)[section[4] : section[4] + (section[5] & ~3)].cast("I")
                labels_here = set().union(*(named[value] for value in set(words) & named.keys()))
                result.taken |= labels_here
                if _VECTORS.search(text(names_index, section[0])):
                    result.vectors |= labels_here
                elif len(words) > 15 and words[0] & 7 == 0 and words[0] >> 28 in (1, 2) and all(
                        word in named for word in words[1:4]):
                    # A stack pointer and then handlers: a vector table that starts the section.
                    table = itertools.takewhile(lambda word: not word or word in named, words[1:])
                    result.vectors.update(*(named[word] for word in table if word))

        def read(address: int) -> int | None:
            for section in sections:
                if section[1] == 1 and section[2] & 2 and 0 <= address - section[3] <= section[5] - 4:
                    return struct.unpack_from("<I", data, section[4] + address - section[3])[0]
            return None

        image.labels = absolute
        result.addresses = {label: address for address, labels in absolute.items() for label in labels}
        result.tasks = find_tasks(image, creations, symbols, named, read)
        result.main_stack = main_stack(symbols)

    # Split-off cold paths run on their parent's frame.
    for name in [n for n in result.functions if _COLD.search(n)]:
        parent = result.functions.get(_COLD.sub("", name))
        cold = result.functions[name]
        if parent:
            parent.calls |= cold.calls
            parent.jumps |= cold.jumps
            parent.pushed += cold.pushed
            parent.realign += cold.realign
            parent.indirect |= cold.indirect
            parent.register_call |= cold.register_call
            parent.own_labels |= cold.own_labels
            parent.repeats |= cold.repeats
            parent.register_adjust |= cold.register_adjust
            parent.stack_switch |= cold.stack_switch
            parent.jumps -= {name, parent.name}
            del result.functions[name]
    # Same-named statics cannot be told apart in a linked image.
    for name in duplicates:
        result.functions.pop(name, None)
    for name in [n for n in result.functions if _VENEER.match(n)]:
        del result.functions[name]
    for name, others in result.aliases.items():
        result.aliases[name] = [n for n in others if n in result.functions]
    return result


def _has_fpu(attributes: bytes) -> bool:
    """Read .ARM.attributes; the compiler leaves these two out when it does not use the unit."""
    pos = attributes.find(b"aeabi\0") + 11

    def number() -> int:
        nonlocal pos
        value = shift = 0
        while pos < len(attributes):
            byte = attributes[pos]
            pos += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if byte < 0x80:
                break
        return value

    while 11 <= pos < len(attributes):
        tag = number()
        if tag in (4, 5, 32) or tag > 32 and tag % 2:  # texts
            if tag == 32:
                number()
            pos = attributes.find(b"\0", pos) + 1 or len(attributes)
        elif number() and tag in (10, 48):  # Tag_FP_arch, Tag_MVE_arch
            return True
    return False


def has_code(data: bytes) -> bool:
    """Whether an ELF file has the contents of its code sections; files with only debug information do not."""
    table = struct.unpack_from("<I", data, 32)[0]
    size, count = struct.unpack_from("<HH", data, 46)
    headers = [struct.unpack_from("<6I", data, table + i * size) for i in range(count)]
    return any(h[1] == 1 and h[2] & 4 and h[5] for h in headers)


def _at(entries: list, address: int) -> list[str]:
    return [e[2] for e in entries if e[0] == address]
