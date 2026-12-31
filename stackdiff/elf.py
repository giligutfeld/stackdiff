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

from .tasks import Task, creates_tasks, find_tasks, main_stack

_ADDRESS = {2, 3, 26, 43, 44, 47, 48, 96}  # R_ARM_ABS32, REL32, GOT_BREL, (THM_)MOVW/MOVT, GOT_PREL
_CALL, _JUMPS = 10, {30, 51, 102, 103}  # R_ARM_THM_CALL, R_ARM_THM_JUMP*
_VECTORS = re.compile(r"^(?!\.text).*(?:vector|isr)", re.I)  # not .text.usart1_isr
_COLD = re.compile(r"\.cold(\.\d+)?$")
_VENEER = re.compile(r"^__(.+)_veneer$")
_LOCAL, _WEAK = 0, 2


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
    compiler: str = ""
    linked: bool = False


def _signed(value: int, bits: int) -> int:
    return value - (1 << bits) if value >> (bits - 1) else value


def _expand_imm(imm12: int) -> int:
    if imm12 >> 10 == 0:
        byte = imm12 & 0xFF
        return byte * (1, 0x00010001, 0x01000100, 0x01010101)[imm12 >> 8]
    value, rotate = 0x80 | imm12 & 0x7F, imm12 >> 7
    return (value >> rotate | value << (32 - rotate)) & 0xFFFFFFFF


def _long_branch(h1: int, h2: int) -> int:
    s = h1 >> 10 & 1
    i1, i2 = 1 ^ (h2 >> 13 & 1) ^ s, 1 ^ (h2 >> 11 & 1) ^ s
    return _signed(s << 24 | i1 << 23 | i2 << 22 | (h1 & 0x3FF) << 12 | (h2 & 0x7FF) << 1, 25)


def _cond_branch(h1: int, h2: int) -> int:
    s, j1, j2 = h1 >> 10 & 1, h2 >> 13 & 1, h2 >> 11 & 1
    return _signed(s << 20 | j2 << 19 | j1 << 18 | (h1 & 0x3F) << 12 | (h2 & 0x7FF) << 1, 21)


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
        new = _constant(self.values, data, pos, h1, h2)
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
        for register in _written(h1, h2):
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
        for register in _written(h1, h2) & set(range(4, 12)) - other:
            if h2 is None:
                copies = h1 & 0xFF00 == 0xA800 | register << 8 or h1 & 0xFF7F == 0x4668 | register & 7 and h1 >> 4 & 8 == register & 8
                keeps = h1 & 0xFF00 == 0x3000 | register << 8 or h1 & 0xFE00 == 0xBC00  # adds rN, #n; pop
            else:
                adds = h1 & 0xFBE0 in (0xF100, 0xF200) and h2 & 0x8F00 == register << 8 and (
                    h1 & 0xFBE0 == 0xF200 or not _expand_imm(_imm12(h1, h2)) >> 31)
                copies = adds and h1 & 0xF == 13
                keeps = adds and h1 & 0xF == register or h1 == 0xE8BD or (h1, h2) == (0xF85D, register << 12 | 0xB04)
            if copies:
                established.setdefault(register, pos)
            elif register in established and not keeps:
                other.add(register)
    return {register: pos for register, pos in established.items() if register not in other}


def _written(h1: int, h2: int | None) -> set[int]:
    """Registers an instruction may write; for wide ones sometimes a superset."""
    if h2 is not None:
        base, first, second = h1 & 0xF, h2 >> 12, h2 >> 8 & 0xF
        load, writeback = h1 & 0x10, h1 & 0x20
        if h1 & 0xF800 == 0xF000 and h2 & 0x8000:
            if h1 & 0xFFF0 == 0xF3E0:  # mrs
                return {second}
            return {0, 1, 2, 3, 12, 14} if h2 & 0x5000 == 0x5000 else set()
        if h1 & 0xFE00 == 0xEA00 or h1 & 0xF800 == 0xF000:  # data processing
            return {second}
        if h1 & 0xFE00 == 0xFA00:  # register shifts, extends, multiplies
            return {first, second} if h1 & 0xFF80 == 0xFB80 else {second}
        if h1 & 0xFE00 == 0xF800:  # single load or store
            return ({first} if load else set()) | ({base} if h1 & 0x80 == 0 and h2 & 0x0900 == 0x0900 else set())
        if h1 & 0xFE40 == 0xE800:  # multiple load or store
            return ({i for i in range(16) if h2 >> i & 1} if load else set()) | ({base} if writeback else set())
        if h1 & 0xFE40 == 0xE840:
            if h1 & 0x0120 == 0:  # exclusive access, table branch
                return {first, second, h2 & 0xF}
            return ({first, second} if load else set()) | ({base} if writeback else set())
        if h1 & 0xEE00 == 0xEC00:  # coprocessor load, store or two-register move
            if h1 & 0x01E0 == 0x0040:
                return {first, base} if load else set()
            return {base} if writeback else set()
        if h1 & 0xEF00 == 0xEE00:  # coprocessor register move
            return {first} if load and h2 & 0x10 else set()
        return {base, first, second, h2 & 0xF}
    low, middle, group = h1 & 7, h1 >> 8 & 7, h1 >> 12
    if group < 2:
        return {low}
    if group < 4:
        return set() if h1 & 0xF800 == 0x2800 else {middle}
    if h1 & 0xFC00 == 0x4000:
        return set() if h1 >> 6 & 0xF in (8, 10, 11) else {low}
    if h1 & 0xFC00 == 0x4400:
        if h1 & 0xFF00 == 0x4700:
            return {0, 1, 2, 3, 12, 14} if h1 & 0x80 else set()
        return set() if h1 & 0xFF00 == 0x4500 else {low | h1 >> 4 & 8}
    if h1 & 0xF800 == 0x4800 or group == 10:
        return {middle}
    if group == 5:
        return {low} if h1 >> 9 & 7 >= 3 else set()
    if group in (6, 7, 8):
        return {low} if h1 & 0x800 else set()
    if group == 9:
        return {middle} if h1 & 0x800 else set()
    if group == 12:
        return {middle} | ({i for i in range(8) if h1 >> i & 1} if h1 & 0x800 else set())
    if h1 & 0xFF00 in (0xB200, 0xBA00):
        return {low}
    if h1 & 0xFE00 == 0xBC00:
        return {i for i in range(8) if h1 >> i & 1}
    return set()


def _constant(values: dict, data: bytes, pos: int, h1: int, h2: int | None) -> tuple[int, int] | None:
    def literal(offset: int, register: int):
        where = (pos + 4 & ~3) + offset
        if 0 <= where <= len(data) - 4:
            return register, struct.unpack_from("<I", data, where)[0]
        return None

    if h2 is None:
        low, source = h1 & 7, values.get(h1 >> 3 & 7)
        if h1 & 0xF800 == 0x4800:
            return literal((h1 & 0xFF) * 4, h1 >> 8 & 7)
        if h1 & 0xF800 == 0x2000:
            return h1 >> 8 & 7, h1 & 0xFF
        if h1 & 0xF800 == 0 and source is not None:
            return low, source << (h1 >> 6 & 0x1F)
        if h1 & 0xFFC0 == 0x4240 and source is not None:
            return low, -source
        return None
    register = h2 >> 8 & 0xF
    imm12 = _imm12(h1, h2)
    if h1 & 0xFBEF == 0xF04F and not h2 & 0x8000:
        return register, _expand_imm(imm12)
    if h1 & 0xFBEF == 0xF06F and not h2 & 0x8000:
        return register, ~_expand_imm(imm12)
    if h1 & 0xFBF0 == 0xF240 and not h2 & 0x8000:
        return register, (h1 & 0xF) << 12 | imm12
    if h1 & 0xFBF0 == 0xF2C0 and not h2 & 0x8000 and register in values:
        return register, values[register] & 0xFFFF | ((h1 & 0xF) << 12 | imm12) << 16
    if h1 == 0xF8DF:
        return literal(h2 & 0xFFF, h2 >> 12)
    return None


def _imm12(h1: int, h2: int) -> int:
    return (h1 >> 10 & 1) << 11 | (h2 >> 12 & 7) << 8 | h2 & 0xFF


def _ends_flow(h1: int, h2: int | None) -> bool:
    if h2 is None:
        return (h1 & 0xF800 == 0xE000 or h1 & 0xFF87 == 0x4700 or h1 & 0xFF00 == 0xBD00
                or h1 & 0xFF87 in (0x4687, 0x4487) or h1 & 0xFF00 in (0xDE00, 0xBE00))
    return ((h1 & 0xF800 == 0xF000 and h2 & 0xD000 == 0x9000)
            or (h1 & 0xFFF0 == 0xE8D0 and h2 & 0xFFE0 == 0xF000)
            or (h1 & 0xFE50 == 0xE810 and h2 & 0x8000 != 0)
            or (h1 & 0xFF70 == 0xF850 and h2 >> 12 == 15))


def _table_jump(h1: int, h2: int | None) -> bool:
    if h2 is None:
        return h1 & 0xFF87 in (0x4687, 0x4487) and h1 >> 3 & 0xF != 14
    return h1 == 0xE8DF or (h1 & 0xFF70 == 0xF850 and h2 >> 12 == 15 and h1 & 0xF != 13)


def _repeats(instructions: list, targets: dict[int, int], stops: set[int], points: set[int]) -> bool:
    """Whether execution can come back to any of these points."""
    order = [pos for pos, _, _ in instructions]
    after = {}
    for number, (pos, h1, h2) in enumerate(instructions):
        following = order[number + 1 : number + 2] if pos not in stops else []
        if _table_jump(h1, h2) or (following and following[0] != pos + (2 if h2 is None else 4)):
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


def _table(data: bytes, pos: int, h1: int, h2: int | None, end: int) -> list[int]:
    """Where a TBB or TBH goes. The table follows it and ends where code or the first target begins."""
    if h1 != 0xE8DF or h2 & 0xFFE0 != 0xF000:
        return []
    size = 2 if h2 & 0x10 else 1
    found, at = [], pos + 4
    end = end if end > at else len(data)
    while at + size <= end:
        if offset := int.from_bytes(data[at : at + size], "little") * 2:  # else: padding
            found.append(pos + 4 + offset)
            end = min(end, found[-1])
        at += size
    return found


_PATHS = 32  # at most this many different states are kept apart at one instruction


def _at_calls(instructions: list, targets: dict[int, int], stops: set[int], data: bytes, sites) -> dict[int, list]:
    """Constants in registers and stack arguments when execution reaches these calls, one dict per kind of path.

    Paths stay apart because compilers let calls with different arguments share one instruction.
    """
    after, conditional, optional = {}, 0, set()
    for number, (pos, h1, h2) in enumerate(instructions):
        following = instructions[number + 1][0] if number + 1 < len(instructions) else len(data)
        after[pos] = [following] if pos not in stops else []
        after[pos] += [targets[pos]] if pos in targets else _table(data, pos, h1, h2, following)
        if conditional:
            conditional -= 1
            optional.add(pos)
        elif h2 is None and h1 & 0xFF00 == 0xBF00 and h1 & 0xF:
            conditional = 4 - ((h1 & 0xF) & -(h1 & 0xF)).bit_length() + 1
    code = {pos: (h1, h2) for pos, h1, h2 in instructions}
    order = list(code)
    reached = {pos for following in after.values() for pos in following}
    states: dict[int, list[dict]] = {}
    joined: set[int] = set()  # where there were too many paths
    queue: list[tuple[int, dict]] = []

    def reach(pos: int, state: dict) -> None:
        known = states.setdefault(pos, [])
        if state in known:
            return
        if pos in joined or len(known) == _PATHS:
            joined.add(pos)
            state = {k: v for k, v in state.items() if all(k in old and old[k] == v for old in known)}
            if known == [state]:
                return
            known.clear()
        known.append(state)
        queue.append((pos, state))

    for pos in order:
        if pos not in reached or pos == order[0]:
            reach(pos, {})
    while queue:
        pos, state = queue.pop()
        new = _constants_after(state, data, pos, *code[pos], pos in optional)
        for following in after[pos]:
            if following in code:
                reach(following, new)
    return {pos: states[pos] for pos in sites if pos in states}


def _constants_after(before: dict, data: bytes, pos: int, h1: int, h2: int | None, optional: bool) -> dict:
    """The constants known after one instruction. Keys below 16 are registers, the rest 16 + offset from SP."""
    new = _constant(before, data, pos, h1, h2)
    stored: list[tuple[int, int]] = []  # offset from SP, register
    amount = source = target = None
    if h2 is None:
        low, first = h1 & 7, h1 >> 3 & 7
        if h1 & 0xFF00 == 0x4600:
            target, source, amount = low | h1 >> 4 & 8, h1 >> 3 & 0xF, 0
        elif h1 & 0xFC00 == 0x1C00:
            target, source, amount = low, first, (h1 >> 6 & 7) * (-1 if h1 & 0x200 else 1)
        elif h1 & 0xF000 == 0x3000:
            target = source = h1 >> 8 & 7
            amount = (h1 & 0xFF) * (-1 if h1 & 0x800 else 1)
        elif h1 & 0xF800 == 0x9000:
            stored = [((h1 & 0xFF) * 4, h1 >> 8 & 7)]
        moves_sp = h1 & 0xF600 == 0xB400 or h1 & 0xFF00 == 0xB000
    else:
        register = h2 >> 8 & 0xF
        if h1 & 0xFBF0 in (0xF100, 0xF110, 0xF1A0, 0xF1B0) and not h2 & 0x8000:
            target, source, amount = register, h1 & 0xF, _expand_imm(_imm12(h1, h2)) * (-1 if h1 & 0xA0 == 0xA0 else 1)
        elif h1 & 0xFBF0 in (0xF200, 0xF2A0) and not h2 & 0x8000:
            target, source, amount = register, h1 & 0xF, _imm12(h1, h2) * (-1 if h1 & 0xA0 == 0xA0 else 1)
        elif h1 & 0xFFEF == 0xEA4F and h2 & 0x70F0 == 0:
            target, source, amount = register, h2 & 0xF, 0
        elif h1 == 0xF8CD:
            stored = [(h2 & 0xFFF, h2 >> 12)]
        elif h1 == 0xE9CD:
            stored = [((h2 & 0xFF) * 4, h2 >> 12), ((h2 & 0xFF) * 4 + 4, register)]
        elif h1 == 0xE88D:
            stored = [(4 * n, i) for n, i in enumerate(i for i in range(15) if h2 >> i & 1)]
        moves_sp = False
    if new is None and source in before:
        new = target, before[source] + amount
    written = _written(h1, h2)
    is_call = h1 & 0xFF87 == 0x4780 if h2 is None else h1 & 0xF800 == 0xF000 and h2 & 0xD000 == 0xD000
    keep_slots = not (moves_sp or 13 in written or is_call)
    state = {k: v for k, v in before.items() if k not in written and (k < 16 or keep_slots)}
    if new and not optional:
        state[new[0]] = new[1] & 0xFFFFFFFF
    for offset, register in stored:
        state.pop(16 + offset, None)
        if register in before and not optional:
            state[16 + offset] = before[register]
    return state


def _scan(code: Code, data: bytes, start: int, end: int, is_data, branch, constants: set[int], sites: dict) -> bool:
    """Record what the code does; returns whether it can run past its end.

    branch may add positions of interest to sites; they get the constants known there, for each path.
    """
    labels: set[int] = set()
    instructions, targets = [], {}  # instructions; where direct branches go
    stops, grown = set(), set()  # where execution does not continue; where SP moves down
    pos = start
    while pos + 2 <= end:
        if is_data(pos):
            pos += 2
            continue
        h1, h2 = struct.unpack_from("<H", data, pos)[0], None
        if h1 >> 11 >= 0x1D:
            if pos + 4 > end:
                break
            h2 = struct.unpack_from("<H", data, pos + 2)[0]
        instructions.append((pos, h1, h2))
        distance = is_call = None
        if h2 is None:
            if h1 & 0xF800 == 0xE000:
                distance = _signed(h1 & 0x7FF, 11) * 2
            elif h1 & 0xF000 == 0xD000 and h1 >> 8 & 0xF < 14:
                distance = _signed(h1 & 0xFF, 8) * 2
            elif h1 & 0xF500 == 0xB100:
                targets[pos] = pos + 4 + ((h1 >> 9 & 1) << 6 | (h1 >> 3 & 0x1F) << 1)
                labels.add(targets[pos])
        elif h1 & 0xF800 == 0xF000 and h2 & 0x8000:
            if h2 & 0x5000:
                distance, is_call = _long_branch(h1, h2), h2 & 0x5000 == 0x5000
                distance = distance if h2 & 0x1000 else None
            elif h1 >> 7 & 7 != 7:
                distance = _cond_branch(h1, h2)
        if distance is not None:
            labels.add(pos + 4 + distance)
            if not is_call:
                targets[pos] = pos + 4 + distance
            branch(pos, distance, bool(is_call))
        pos += 2 if h2 is None else 4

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
                table_jump = h1 & 0xFF00 != 0x4700 and register in known.table
                # Without pop {pc} to skip the spilled arguments, Cortex-M0 returns through a register.
                returns = h1 & 0xFF87 == 0x4700 and code.spilled and register in known.popped
                code.register_call |= h1 & 0xFF87 == 0x4780
                code.indirect |= h1 & 0xFF87 == 0x4780 or (register != 14 and not table_jump and not returns)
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
            code.fpu |= h1 & 0xEC00 == 0xEC00 and h2 & 0x0E00 == 0x0A00
            immediate = h1 & 0xF800 == 0xF000 and not h2 & 0x8000
            if (immediate or h1 & 0xFE00 == 0xEA00) and h2 >> 8 & 0xF == 13:
                operation = h1 & 0xFBE0
                plain = h2 & 0x70F0 == 0
                if immediate and base == 13 and operation in (0xF1A0, 0xF2A0):
                    grow(_expand_imm(_imm12(h1, h2)) if operation == 0xF1A0 else _imm12(h1, h2))
                elif immediate and operation in (0xF100, 0xF200):
                    if base != 13:
                        reload(base, pos)
                    elif operation == 0xF100:
                        adjust(_expand_imm(_imm12(h1, h2)))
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
        leaves = _ends_flow(h1, h2)
        code.returns |= leaves and pos not in targets and h1 & 0xFF00 not in (0xDE00, 0xBE00) and not _table_jump(h1, h2)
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
    if sites:
        sites.update(_at_calls(instructions, targets, stops, data, sites))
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
    maps: dict[int, list[tuple[int, bool]]] = {}
    for section in sections:
        if text(names_index, section[0]) == ".comment":
            raw = data[section[4] : section[4] + section[5]]
            result.compiler = raw.strip(b"\0").split(b"\0")[0].decode("utf-8", "replace")
        if section[1] != 2:
            continue
        for offset in range(section[4], section[4] + section[5], 16):
            name, value, length, info, _, index = struct.unpack_from("<IIIBBH", data, offset)
            label = text(section[6], name)
            symbols.append((label, value, length, info, index))
            if result.linked and 0 < index < count:
                value -= sections[index][3]
            if index == 0 or index >= count or not sections[index][2] & 4:
                continue
            if re.match(r"\$[tda](\.|$)", label):
                maps.setdefault(index, []).append((value, label[1] != "t"))
            elif info & 0xF == 2 or (info & 0xF == 0 and info >> 4 != _LOCAL and label):
                by_section.setdefault(index, []).append((value & ~1, length, label, info >> 4))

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

    constants: set[int] = set()
    created: list[tuple[str, dict[int, int]]] = []
    for index, entries in by_section.items():
        origin = sections[index][3] if result.linked else 0
        base, length = sections[index][4], sections[index][5]
        body = data[base : base + length]
        mapping = sorted(maps.get(index, []))
        starts = [m[0] for m in mapping]

        def is_data(pos, starts=starts, mapping=mapping):
            at = bisect_right(starts, pos) - 1
            return at >= 0 and mapping[at][1]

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
            sites: dict[int, list[dict]] = {}
            creators: dict[int, str] = {}

            def branch(pos, distance, is_call, code=code, address=address, end=end, origin=origin,
                       entries=entries, relocs=relocs, sites=sites, creators=creators):
                if pos in relocs:
                    symbol, _ = relocs[pos]
                    name, value, _, info, where = symbols[symbol]
                    if info & 0xF == 3:
                        names = _at(by_section.get(where, []), (value + distance + 4) & ~1)
                    else:
                        names = [name]
                else:
                    target = pos + 4 + distance
                    if address < target < end or (target == address and not is_call):
                        return
                    names = absolute.get(origin + target, []) if result.linked else _at(entries, target)
                    if not names and (before := [e for e in entries if e[0] <= target]):
                        # Hand-written code shares tails: charge the function it lands in.
                        names = [max(before)[2]]
                    code.stray_jump |= not names
                    names = [_VENEER.sub(r"\1", n) for n in names]
                (code.calls if is_call else code.jumps).update(names)
                if result.linked and (creator := next((n for n in names if creates_tasks(n)), None)):
                    sites[pos], creators[pos] = [], creator

            code.own_labels = any(address < at & ~1 < end for at in labels.get(index, ()))
            code.open_end = end > address and _scan(code, body, address, min(end, length), is_data, branch, constants, sites)
            created += [(creators[pos], values) for pos, paths in sites.items() for values in paths]
            if code.open_end and (after := next((a for a in range(end, end + 4) if a in groups), None)):
                code.falls_into = groups[after][0][2]
            names = [e[2] for e in groups[address]]
            for _, _, name, bind in groups[address]:
                binding = {_LOCAL: "local", _WEAK: "weak"}.get(bind, "global")
                result.functions[name] = replace(code, name=name, binding=binding)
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

        result.tasks = find_tasks(created, symbols, named, read)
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


def _at(entries: list, address: int) -> list[str]:
    return [e[2] for e in entries if e[0] == address]
