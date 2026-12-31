"""What registers and stack slots hold when execution reaches a point in a function.

A constant is a plain number. Any other value is described by where it comes from:
    ("arg", n)       argument n of the function
    ("add", v, n)    v + n
    ("load", v, n)   the word in memory at v + n
    ("bits", v, n, w)  w bits of v from bit n up, as after a shift or a conversion
    ("words", v)     v * 4, the size of that many words
    ("stack", n)     n bytes above where SP is on entry
    ("return",)      the address to return to
What is not in a state is not known.
"""

import re
from bisect import bisect_right
from dataclasses import dataclass, field
from functools import cached_property
from typing import Callable

from .thumb import constant, decode, ends_flow, expand_imm, immediate12, offsets, table, table_jump, written

SP, LR = 13, 14
_SLOT = 1 << 32  # stack slots come after the registers, at _SLOT + distance from SP on entry
ARGUMENTS = 10  # four in registers, the rest on the stack
_MASK = 0xFFFFFFFF
_SCRATCH = {0, 1, 2, 3, 12}  # registers that a function may overwrite
_LOADS = 3  # longest chain of loads to describe


def _plus(value, amount: int):
    if value is None:
        return None
    if isinstance(value, int):
        return value + amount & _MASK
    if value[0] == "stack":
        return "stack", value[1] + amount
    if value[0] == "add":
        value, amount = value[1], value[2] + amount
    return ("add", value, amount) if amount else value


def _bits(value, low: int, width: int):
    if isinstance(value, int):
        return value >> low & (1 << width) - 1
    if value is not None and value[0] == "bits":
        value, low, width = value[1], value[2] + low, min(width, value[3] - low)
    return ("bits", value, low, width) if value is not None and width > 0 else None


def _origin(value):
    """The value without what was added to it and before it was converted."""
    while isinstance(value, tuple) and (value[0] == "add" or value[0] == "bits" and value[2] == 0):
        value = value[1]
    return value


def _is_stack(value) -> bool:
    return isinstance(value, tuple) and value[0] == "stack"


@dataclass
class _Access:
    """What a load or store does."""

    load: bool
    base: int
    offset: int | None  # None when it is not a constant
    size: int
    registers: list[tuple[int, int]]  # register, distance from the address; for less than a word only unsigned loads
    writeback: int = 0
    index: int | None = None  # register that is added to the address
    shift: int = 0  # ... after being shifted left


def _access(h1: int, h2: int | None) -> _Access | None:
    if h2 is None:
        low, first, load = h1 & 7, h1 >> 3 & 7, bool(h1 & 0x800)
        if h1 & 0xF800 == 0x4800:
            return _Access(True, 15, (h1 & 0xFF) * 4, 4, [(h1 >> 8 & 7, 0)])
        if h1 & 0xF000 == 0x5000:
            kind = h1 >> 9 & 7
            return _Access(kind > 2, first, None, 4, [(low, 0)] if kind in (0, 4) else [], index=h1 >> 6 & 7)
        if h1 & 0xF000 == 0x6000:
            return _Access(load, first, (h1 >> 6 & 0x1F) * 4, 4, [(low, 0)])
        if h1 & 0xE000 == 0x6000 or h1 & 0xF000 == 0x8000:
            size = 1 if h1 & 0x8000 == 0 else 2
            return _Access(load, first, (h1 >> 6 & 0x1F) * size, size, [(low, 0)] * load)
        if h1 & 0xF000 == 0x9000:
            return _Access(load, SP, (h1 & 0xFF) * 4, 4, [(h1 >> 8 & 7, 0)])
        listed = [i for i in range(8) if h1 >> i & 1]
        if h1 & 0xF600 == 0xB400:
            listed += [15 if load else 14] * (h1 >> 8 & 1)
            size = 4 * len(listed)
            return _Access(load, SP, 0 if load else -size, size, [(r, 4 * n) for n, r in enumerate(listed)], size if load else -size)
        if h1 & 0xF000 == 0xC000:
            size, base = 4 * len(listed), h1 >> 8 & 7
            return _Access(load, base, 0, size, [(r, 4 * n) for n, r in enumerate(listed)], 0 if load and base in listed else size)
        return None
    base, load, first = h1 & 0xF, bool(h1 & 0x10), h2 >> 12
    if h1 & 0xFE00 == 0xF800:
        size = 1 << (h1 >> 5 & 3)
        registers = [(first, 0)] if size == 4 or load and size < 4 and not h1 & 0x100 else []
        if h1 & 0x80:
            return _Access(load, base, h2 & 0xFFF, size, registers)
        if h2 & 0x800:
            offset = (h2 & 0xFF) * (1 if h2 & 0x200 else -1)
            return _Access(load, base, offset if h2 & 0x400 else 0, size, registers, offset if h2 & 0x100 else 0)
        return _Access(load, base, None, size, registers, index=h2 & 0xF, shift=h2 >> 4 & 3)
    before, up, back = h1 & 0x100, h1 & 0x80, h1 & 0x20
    if h1 & 0xFE40 == 0xE800:
        listed = [i for i in range(16) if h2 >> i & 1]
        size = 4 * len(listed)
        return _Access(load, base, -size if before else 0, size, [(r, 4 * n) for n, r in enumerate(listed)],
                       (-size if before else size) if back else 0)
    if h1 & 0xFE40 == 0xE840:
        if not (before or back):
            return None if h1 & 0xFFF0 == 0xE8D0 and h2 & 0xE0 == 0 else _Access(load, base, None, 4, [])
        offset = (h2 & 0xFF) * (4 if up else -4)
        return _Access(load, base, offset if before else 0, 8, [(first, 0), (h2 >> 8 & 0xF, 4)], offset if back else 0)
    if h1 & 0xEE00 == 0xEC00 and h1 & 0x01E0 not in (0, 0x40):
        amount = (h2 & 0xFF) * (4 if up else -4)
        if h2 & 0x0E00 != 0x0A00:  # vectors
            return _Access(load, base, None, 16, [])
        if before and not back:
            return _Access(load, base, amount, 8 if h2 & 0x100 else 4, [])
        return _Access(load, base, 0 if up else amount, abs(amount), [], amount if back else 0)
    return None


def _part(h1: int, h2: int | None) -> tuple[int, int, int, int] | None:
    """For an instruction that takes some bits of a register: target, source, lowest bit and how many."""
    if h2 is None:
        if h1 & 0xF800 == 0x0800 and (amount := h1 >> 6 & 0x1F):
            return h1 & 7, h1 >> 3 & 7, amount, 32 - amount
        if h1 & 0xFF80 == 0xB280:
            return h1 & 7, h1 >> 3 & 7, 0, 8 if h1 & 0x40 else 16
    elif h1 & 0xFFEF == 0xEA4F and h2 & 0x8030 == 0x0010 and (amount := h2 >> 10 & 0x1C | h2 >> 6 & 3):
        return h2 >> 8 & 0xF, h2 & 0xF, amount, 32 - amount
    elif h1 & 0xFFF0 == 0xF3C0 and h2 & 0x8020 == 0:
        return h2 >> 8 & 0xF, h1 & 0xF, h2 >> 10 & 0x1C | h2 >> 6 & 3, (h2 & 0x1F) + 1
    elif h1 in (0xFA1F, 0xFA5F) and h2 & 0xF0F0 == 0xF080:
        return h2 >> 8 & 0xF, h2 & 0xF, 0, 16 if h1 == 0xFA1F else 8
    return None


def _moved(state: dict, data: bytes, pos: int, h1: int, h2: int | None):
    """The register that an instruction without memory access sets to a value that is known here, and the value."""
    numbers = {k: v for k, v in state.items() if k < 16 and isinstance(v, int)}
    if new := constant(numbers, data, pos, h1, h2):
        return new[0], new[1] & _MASK
    if part := _part(h1, h2):
        target, source, low, width = part
        value = state.get(source)
        return (target, value) if (value := None if _is_stack(value) else _bits(value, low, width)) is not None else None
    if h1 & 0xFFC0 == 0x0080 if h2 is None else h1 & 0xFFEF == 0xEA4F and h2 & 0x70F0 == 0x0080:
        target, source = (h1 & 7, h1 >> 3 & 7) if h2 is None else (h2 >> 8 & 0xF, h2 & 0xF)
        value = state.get(source)
        return (target, ("words", value)) if isinstance(value, tuple) and not _is_stack(value) else None
    amount = 0
    if h2 is None:
        low, first = h1 & 7, h1 >> 3 & 7
        if h1 & 0xFF00 == 0x4600:
            target, source = low | h1 >> 4 & 8, h1 >> 3 & 0xF
        elif h1 & 0xFFC0 == 0:
            target, source = low, first
        elif h1 & 0xFC00 == 0x1C00:
            target, source, amount = low, first, (h1 >> 6 & 7) * (-1 if h1 & 0x200 else 1)
        elif h1 & 0xF000 == 0x3000:
            target = source = h1 >> 8 & 7
            amount = (h1 & 0xFF) * (-1 if h1 & 0x800 else 1)
        elif h1 & 0xF800 == 0xA800:
            target, source, amount = h1 >> 8 & 7, SP, (h1 & 0xFF) * 4
        elif h1 & 0xFF00 == 0xB000:
            target = source = SP
            amount = (h1 & 0x7F) * (-4 if h1 & 0x80 else 4)
        elif h1 & 0xFF00 == 0x4400 or h1 & 0xFE00 == 0x1800:
            if h1 & 0xFF00 == 0x4400:
                target = source = low | h1 >> 4 & 8
                other = h1 >> 3 & 0xF
            else:
                target, source, other = low, first, h1 >> 6 & 7
            if source not in numbers:
                source, other = other, source
            amount, source = numbers.get(source), other
        else:
            return None
    else:
        target, source = h2 >> 8 & 0xF, h1 & 0xF
        sign = -1 if h1 & 0xA0 == 0xA0 else 1
        if h1 & 0xFBF0 in (0xF100, 0xF110, 0xF1A0, 0xF1B0) and not h2 & 0x8000:
            amount = expand_imm(immediate12(h1, h2)) * sign
        elif h1 & 0xFBF0 in (0xF200, 0xF2A0) and not h2 & 0x8000:
            amount = immediate12(h1, h2) * sign
        elif h1 & 0xFFEF == 0xEA4F and h2 & 0x70F0 == 0:
            source = h2 & 0xF
        elif h1 & 0xFFE0 in (0xEB00, 0xEBA0) and h2 & 0x70F0 == 0:
            amount = numbers.get(h2 & 0xF)
            amount = -amount if amount is not None and h1 & 0xA0 else amount
        else:
            return None
    if target == 15 or amount is None or (value := _plus(state.get(source), amount)) is None:
        return None
    return target, value


def _registers(state: dict) -> dict:
    """What is left when something may have written to any stack slot. Nothing sensible overwrites the return address."""
    return {k: v for k, v in state.items() if k < 16 or v == ("return",)}


def _operands(h1: int, h2: int | None) -> set[int]:
    """Registers that an instruction without memory access may read; for some a superset."""
    if h2 is None:
        first = h1 >> 3 & 7
        if h1 < 0x1800:
            return {first}
        if h1 < 0x4400:
            return {h1 & 7, first, h1 >> 6 & 7} if h1 < 0x2000 or h1 >= 0x4000 else {h1 >> 8 & 7}
        return {h1 >> 3 & 0xF, h1 & 7 | h1 >> 4 & 8} if h1 < 0x4700 else {first} if h1 & 0xFD00 in (0xB000, 0xB800) else set()
    if h1 & 0xF800 == 0xF000:
        return set() if h2 & 0x8000 else {h1 & 0xF}
    return {h1 & 0xF, h2 & 0xF, h2 >> 12}


def _sets_flags(h1: int, h2: int | None) -> bool:
    """For an instruction in an IT block, where short forms set no flags unless they only compare."""
    if h2 is None:
        return h1 & 0xFF00 == 0x4500 or h1 & 0xFFC0 in (0x4200, 0x4280, 0x42C0) or h1 & 0xF800 == 0x2800
    if h1 & 0xF800 == 0xF000 and h2 & 0x8000:
        return h1 & 0xFFE0 == 0xF380  # MSR
    return h1 & 0xFA10 in (0xEA10, 0xF010) or h1 & 0xFF90 == 0xFA10 or h1 & 0xEF10 == 0xEE10 and h2 >> 12 == 15


def _is_return(h1: int, h2: int | None) -> bool:
    if h2 is None:
        return h1 & 0xFF00 == 0xBD00 or h1 in (0x4770, 0x46F7)
    return h1 == 0xE8BD and h2 & 0x8000 != 0 or (h1, h2) == (0xF85D, 0xFB04)


def _is_call(h1: int, h2: int | None) -> bool:
    return h1 & 0xFF87 == 0x4780 if h2 is None else h1 & 0xF800 == 0xF000 and h2 & 0xD000 == 0xD000


class Walk:
    """The states in which execution can reach each instruction of a function.

    limit: at most this many are kept apart at one instruction, because compilers let calls with
    different arguments share one. More are joined into what they agree on.
    trusting: a slot keeps its value when something else could write to it through a pointer.
    """

    def __init__(self, image: "Image", section: "Section", parts: list[tuple[int, int]], limit: int, trusting: bool = False):
        data = self.data = section.data
        self.read, self.limit, self.trusting = image.word, limit, trusting
        self.clobbered = lambda pos: image.clobbered(section.address + self.leaves[pos]) if pos in self.leaves else _SCRATCH
        self.returned = lambda pos: image.returned(section.address + self.leaves[pos]) if pos in self.leaves else None
        self.code: dict[int, tuple[int, int | None]] = {}
        self.after: dict[int, tuple[int, list[int]]] = {}  # what follows, and where else it can go
        self.leaves: dict[int, int] = {}  # position of direct calls, and jumps out of the function: where they go
        self.escapes = False  # a pointer into the stack goes where it cannot be followed
        self.opaque = False  # there is a jump that cannot be followed
        self.runs_on = False  # execution can leave it without a jump
        self.fixed = trusting or not section.writable  # the constants between the code cannot change
        for start, end in parts:
            instructions, branches, calls = decode(data, start, end, section.is_data)
            positions = [pos for pos, _, _ in instructions] + [end]
            for number, (pos, h1, h2) in enumerate(instructions):
                following = positions[number + 1]
                self.code[pos] = h1, h2
                targets = [branches[pos]] if pos in branches else table(data, pos, h1, h2, positions[number + 1 : number + 3], section.address)
                self.after[pos] = following, targets
                size = section.helpers.get(calls.get(pos))
                if size:
                    targets = [following, *offsets(data, pos + 4, abs(size), size < 0, following)]
                    self.after[pos] = following, targets
                self.opaque |= size == 0 or not targets and table_jump(h1, h2)
            self.leaves |= calls | {pos: to for pos, to in branches.items() if not any(a <= to < b for a, b in parts)}
        self.opaque |= any(label in _TWICE for to in self.leaves.values() for label in image.labels.get(section.address + to, ()))
        self.states: dict[tuple, list[dict]] = {}
        self.careful = False  # others may write to the stack slots
        self._run()
        if self.escapes:
            self.states, self.careful = {}, True
            self._run()

    def at(self, pos: int) -> list[dict]:
        """The states in which this instruction is executed; none when it is not known how it is reached."""
        return [state for (where, skips), states in self.states.items() if where == pos and not skips[:1] == (True,)
                for state in states]

    def argument(self, state: dict, number: int):
        """What a call made in this state passes."""
        return state.get(number) if number < 4 else state.get(_SLOT + state[SP][1] + 4 * (number - 4))

    def passed(self, state: dict, value):
        """A value in a function that is called in this state, as this function sees it."""
        if not isinstance(value, tuple):
            return value
        kind, *rest = value
        if kind == "arg":
            return self.argument(state, rest[0])
        if kind not in ("add", "load", "bits") or (inner := self.passed(state, rest[0])) is None:
            return None
        if kind == "bits":
            return None if _is_stack(inner) else _bits(inner, *rest[1:])
        return self.load(state, _plus(inner, rest[1])) if kind == "load" else _plus(inner, rest[1])

    def _run(self) -> None:
        reached = {pos for following, targets in self.after.values() for pos in targets}
        reached |= {self.after[pos][0] for pos, (h1, h2) in self.code.items() if not ends_flow(h1, h2)}
        joined: set[tuple] = set()  # where there were too many paths
        queue: list[tuple[tuple, dict]] = []

        def reach(place: tuple, state: dict) -> None:
            if place[0] not in self.code:
                self.runs_on = True
                return
            known = self.states.setdefault(place, [])
            if state in known:
                return
            if place in joined or len(known) == self.limit:
                joined.add(place)
                different = [state, *known]
                state = {k: v for k, v in state.items() if all(k in old and old[k] == v for old in known)}
                self.escapes |= any(_is_stack(v) for old in different for k, v in old.items() if k not in state and k != SP)
                if SP not in state:
                    state = _registers(state) | {SP: ("stack", -(place[0] + 1) << 20)}
                if known == [state]:
                    return
                known.clear()
            known.append(state)
            queue.append((place, state))

        for number, pos in enumerate(self.code):
            if number == 0:
                entry = {n: ("arg", n) for n in range(4)} | {SP: ("stack", 0), LR: ("return",)}
                reach((pos, ()), entry | {_SLOT + 4 * n: ("arg", 4 + n) for n in range(ARGUMENTS - 4)})
            elif pos not in reached and self.code[pos][0] != 0xBF00:  # padding before a table
                reach((pos, ()), {SP: ("stack", -(pos + 1) << 20)})
        while queue:
            (pos, skips), state = queue.pop()
            h1, h2 = self.code[pos]
            following, targets = self.after[pos]
            if skips:
                skip, rest = skips[0], skips[1:]
                if skip:
                    reach((following, rest), state)
                    continue
                if _sets_flags(h1, h2):
                    # From here on the condition can be another.
                    reach((following, tuple(not s for s in rest)), self._after(state, pos, h1, h2))
            else:
                rest = ()
            if h2 is None and h1 & 0xFF00 == 0xBF00 and h1 & 0xF:
                count = 4 - ((h1 & 0xF) & -(h1 & 0xF)).bit_length() + 1
                skips = tuple((h1 >> (4 - n) ^ h1 >> 4) & 1 == 1 for n in range(count))
                reach((following, skips), state)
                if h1 & 0xE0 != 0xE0:
                    reach((following, tuple(not s for s in skips)), state)
                continue
            new = self._after(state, pos, h1, h2)
            for target in targets:
                reach((target, ()), new)
            if not ends_flow(h1, h2):
                reach((following, rest), new)

    def _after(self, state: dict, pos: int, h1: int, h2: int | None) -> dict:
        lost = written(h1, h2)
        if _is_call(h1, h2):
            lost = self.clobbered(pos) | {LR}
        new = {k: v for k, v in state.items() if k >= 16 or k not in lost}
        new.setdefault(SP, ("stack", -(pos + 1) << 20))  # somewhere else, so no slot is known
        if access := _access(h1, h2):
            base = state.get(access.base) if access.base != 15 else None
            address = None if access.offset is None else _plus(base, access.offset)
            index = None
            if access.index is not None:
                index = state.get(access.index)
                if isinstance(index, int):
                    address = _plus(base, index << access.shift)
                elif isinstance(base, int) and not access.shift:
                    address = _plus(index, base)
            if access.load:
                if access.base == 15:
                    if self.fixed and (value := constant({}, self.data, pos, h1, h2)):
                        new[value[0]] = value[1]
                for register, distance in access.registers:
                    if register < 15 and (value := self._part(state, _plus(address, distance), access.size)) is not None:
                        new[register] = value
            else:
                self.escapes |= any(_is_stack(state.get(r)) for r, _ in access.registers)
                if _is_stack(address):
                    where = _SLOT + address[1]
                    for slot in range(where - 3, where + access.size):
                        new.pop(slot, None)
                    for register, distance in access.registers:
                        if register in state and register != SP:
                            new[where + distance] = state[register]
                elif _is_stack(base) or self.careful and not self.trusting or _is_stack(index):
                    new = _registers(new)
            if access.writeback:
                if (value := _plus(base, access.writeback)) is not None:
                    new[access.base] = value
        elif moved := _moved(state, self.data, pos, h1, h2):
            new[moved[0]] = moved[1]
        elif _is_call(h1, h2):
            self.escapes |= any(_is_stack(state.get(r)) for r in range(4))
            if self.careful:
                new = _registers(new)
            if (value := self.returned(pos)) is not None:
                new[0] = value
        elif lost or h2 is not None and h1 & 0xEC00 == 0xEC00:
            self.escapes |= any(_is_stack(state.get(r)) for r in _operands(h1, h2))
        if not _is_stack(new[SP]):
            new[SP] = "stack", -(pos + 1) << 20
        if new[SP] != state[SP]:
            # What is below SP is lost, and everything if it is not known how far SP moved.
            nearby = abs(new[SP][1] - state[SP][1]) < 1 << 19
            new = {k: v for k, v in new.items() if k < 16 or nearby and k >= _SLOT + new[SP][1]}
        return new

    def _part(self, state: dict, address, size: int):
        """What a load of this size gives."""
        if address is None or size >= 4:
            return self.load(state, address)
        low = (address if isinstance(address, int) else address[-1] if address[0] in ("stack", "add") else 0) & 3
        value = self.load(state, _plus(address, -low)) if low + size <= 4 else None
        return None if _is_stack(value) else _bits(value, 8 * low, 8 * size)

    def member(self, state: dict, pointer, offset: int):
        """The word at some distance from where a pointer points."""
        return self.load(state, _plus(pointer, offset))

    def load(self, state: dict, address):
        """The word at an address."""
        if address is None:
            return None
        if isinstance(address, int):
            return self.read(address)
        if address[0] == "stack":
            return state.get(_SLOT + address[1])
        base, offset = address[1:] if address[0] == "add" else (address, 0)
        depth, inner = 1, base
        while inner[0] in ("add", "load", "bits"):
            depth += inner[0] == "load"
            inner = inner[1]
        return ("load", base, offset) if depth <= _LOADS else None


# Functions that read a jump table behind their call, as ARMv6-M needs, and the size of its entries;
# negative for signed ones, 0 for a kind that is not followed.
HELPERS = {"__gnu_thumb1_case_uqi": 1, "__gnu_thumb1_case_sqi": -1, "__gnu_thumb1_case_uhi": 2,
           "__gnu_thumb1_case_shi": -2, "__gnu_thumb1_case_si": 0}
_STATES = 4  # enough where only the origin of a pointer matters
_GETTER = 32  # bytes of a function that only returns a constant
_DEPTH = 12  # functions to look through for one pointer
_MEMORY = re.compile("alloc|memset", re.I)
_TWICE = {"setjmp", "_setjmp", "sigsetjmp", "__sigsetjmp"}  # they return again later, when registers and slots hold other values


@dataclass
class Section:
    address: int
    data: bytes
    writable: bool
    executable: bool
    is_data: Callable[[int], bool] = lambda pos: False
    helpers: dict[int, int] = field(default_factory=dict)  # position: value in HELPERS


class Image:
    """Which functions the pointer calls of a linked image can reach.

    Only what follows from the machine code counts. A pointer that a function gets as an argument can be
    followed because nothing outside the image can call it, so what its callers pass is all that arrives.
    """

    def __init__(self, entry: int):
        self.entry = entry & ~1
        self.sections: list[Section] = []
        self.memory: list[range] = []  # all addresses that the program occupies, with or without contents
        self.labels: dict[int, list[str]] = {}  # by address
        self.functions: dict[int, tuple[Section, int, int]] = {}  # by address: section, start and end in it
        self.branches: list[tuple[int, int, int]] = []  # direct calls and jumps: to where, from which function and position
        self.pieces: set[int] = set()  # cold parts split off from functions
        self.constants: set[int] = set()  # what registers are seen to hold
        self.continued: set[int] = set()  # functions that the code before them runs into
        self.hidden = False  # it makes addresses in ways that are not seen
        self._walks: dict[int, Walk | None] = {}
        self._clobbered: dict[int, set[int]] = {}
        self._returned: dict[int, int | None] = {}

    @cached_property
    def callers(self) -> dict[int, set[tuple[int, int]]]:
        """By address: the function and the position of every direct call and jump."""
        found: dict[int, set[tuple[int, int]]] = {}
        for target, *source in self.branches:
            if target in self.functions:
                found.setdefault(target, set()).add(tuple(source))
        return found

    @cached_property
    def cold(self) -> dict[int, int]:
        """The function that each cold part belongs to, which is the only one that jumps there."""
        sources = {piece: {source for source, _ in self.callers.get(piece, ())} for piece in self.pieces}
        return {piece: found.pop() for piece, found in sources.items() if len(found) == 1}

    @cached_property
    def loose(self) -> set[int]:
        """Functions that something runs which is not a call or jump of another function to their start."""
        starts, found = sorted(self.functions), {self.entry} | self.continued
        outside = [(target, None) for target in self._unnamed_calls()]
        for target, source in outside + [branch[:2] for branch in self.branches]:
            before = bisect_right(starts, target) - 1
            if target in self.functions:
                found |= {target} if source is None else set()
            elif before >= 0 and self.cold.get(source, source) != self.cold.get(starts[before], starts[before]):
                found.add(starts[before])
        return found

    def word(self, address: int) -> int | None:
        """A word of the image that cannot change at run time."""
        for section in self.sections:
            if not section.writable and 0 <= address - section.address <= len(section.data) - 4:
                return int.from_bytes(section.data[address - section.address :][:4], "little")
        return None

    def clobbered(self, address: int) -> set[int]:
        """The scratch registers that a function overwrites. Compilers keep values in the others across a call."""
        if address in self._clobbered:
            return self._clobbered[address]
        self._clobbered[address] = _SCRATCH  # if it calls itself
        if address not in self.functions:
            return _SCRATCH
        section, start, end = self.functions[address]
        instructions, branches, calls = decode(section.data, start, end, section.is_data)
        lost, ends = set(), False
        for pos, h1, h2 in instructions:
            target = calls.get(pos, branches.get(pos))
            if target is not None:
                if not start <= target < end or pos in calls:
                    lost |= self.clobbered(section.address + target)
            elif _is_call(h1, h2) or ends_flow(h1, h2) and not _is_return(h1, h2) and not table_jump(h1, h2) and h1 >> 8 != 0xDE:
                lost |= _SCRATCH
            else:
                lost |= written(h1, h2)
            ends = ends_flow(h1, h2) or pos in calls or h1 == 0xBF00 and ends
        self._clobbered[address] = lost & _SCRATCH if ends else _SCRATCH
        return self._clobbered[address]

    def returned(self, address: int) -> int | None:
        """The constant that a small function always returns, such as the address of a driver."""
        if address not in self._returned:
            self._returned[address] = None
            section, start, end = self.functions.get(address, (None, 0, _GETTER + 1))
            if end - start <= _GETTER and not decode(section.data, start, end, section.is_data)[2]:
                walk = self.walk(address, 1)
                values = {state.get(0) for pos, (h1, _) in walk.code.items() if h1 == 0x4770 for state in walk.at(pos)}
                ends = sum(ends_flow(*code) for code in walk.code.values())
                stores = any((access := _access(*code)) and not access.load and access.base != SP for code in walk.code.values())
                if len(values) == 1 and ends == 1 and not stores and not (walk.leaves or walk.opaque or walk.runs_on) and isinstance(value := values.pop(), int):
                    self._returned[address] = value
        return self._returned[address]

    def walk(self, address: int, limit: int, trusting: bool = False) -> Walk:
        """Follow a function from its start, with the parts that were split off."""
        section, *own = self.functions[address]
        parts = [self.functions[part] for part, parent in self.cold.items() if parent == address]
        return Walk(self, section, [tuple(own), *(part[1:] for part in parts if part[0] is section)], limit, trusting)

    def targets(self, address: int) -> dict[int, bool] | None:
        """Everything that the pointer calls of this function can reach; None when that is not certain.

        The value says whether every such call comes after the function has given back its own frame.
        """
        if self.hidden or (walk := self._walk(address)) is None:
            return None
        found: dict[int, bool] = {}
        for pos, (h1, h2) in walk.code.items():
            if h2 is not None and h1 & 0xFE50 == 0xE810 and h2 & 0x8000 and h1 & 0xF != SP:
                return None
            if h2 is not None or h1 & 0xFF07 != 0x4700:
                continue
            states = walk.at(pos)
            for state in states:
                value = state.get(h1 >> 3 & 0xF)
                if value == ("return",) and not h1 & 0x80:
                    continue
                if (reached := self._resolve(address, value, frozenset())) is None:
                    return None
                last = not h1 & 0x80 and state[SP] == ("stack", 0)
                for target in reached - {0}:  # calling a null pointer would be a crash
                    if not target & 1 or target - 1 not in self.functions:
                        return None
                    found[target - 1] = last and found.get(target - 1, True)
            if not states:
                return None
        return found

    def _handed(self, address: int, number: int):
        """Where an argument of a function goes unchanged: addresses, walks and which argument it is there."""
        places = [(address, number)]
        for address, number in places:
            if len(places) > _DEPTH or (walk := self._walk(address)) is None:
                return
            yield self.functions[address][0].address, walk, ("arg", number)
            for pos, callee in walk.leaves.items():
                for state in walk.at(pos):
                    for n in range(ARGUMENTS):
                        place = self.functions[address][0].address + callee, n
                        if _origin(walk.argument(state, n)) == ("arg", number) and place not in places:
                            places.append(place)

    def allocates(self, address: int, number: int) -> bool:
        """Whether a function reserves or fills as many words as an argument says."""
        for origin, walk, argument in self._handed(address, number):
            for pos, callee in walk.leaves.items():
                if any(_MEMORY.search(label) for label in self.labels.get(origin + callee, ())):
                    values = [_origin(walk.argument(state, n)) for state in walk.at(pos) for n in range(4)]
                    if any(isinstance(v, tuple) and v[0] == "words" and _origin(v[1]) == argument for v in values):
                        return True
        return False

    def fills(self, address: int, number: int) -> bool:
        """Whether a function sets as many bytes as an argument says."""
        return any(label.endswith("memset") and "aeabi" not in label and _origin(walk.argument(state, 2)) == argument
                   for origin, walk, argument in self._handed(address, number) for pos, callee in walk.leaves.items()
                   for label in self.labels.get(origin + callee, ()) for state in walk.at(pos))

    def multiplies(self, address: int, number: int) -> bool:
        """Whether a function multiplies an argument by 4, as it must with a size in words."""
        for _, walk, argument in self._handed(address, number):
            for pos, (h1, h2) in walk.code.items():
                source = other = None
                if h2 is None:
                    source = h1 >> 3 & 7 if h1 & 0xFFC0 == 0x0080 else None
                elif h1 & 0xFE00 == 0xEA00 and h2 & 0x70F0 == 0x0080:
                    source, other = h2 & 0xF, h1 & 0xF
                elif h1 & 0xFE80 == 0xF800 and h2 & 0x0FF0 == 0x0020:
                    source = h2 & 0xF
                # x + x * 4 is a step towards another factor.
                if source is not None and any(_origin(state.get(source)) == argument != _origin(state.get(other)) for state in walk.at(pos)):
                    return True
        return False

    def reads(self, address: int, number: int, *offsets: int) -> bool:
        """Whether a function reads the words at these distances from where an argument points."""
        if (walk := self._walk(address)) is None:
            return False
        seen = {value for states in walk.states.values() for state in states for value in state.values()}
        return all(("load", ("arg", number), offset) in seen for offset in offsets)

    def _walk(self, address: int) -> Walk | None:
        if address not in self._walks:
            walk = self.walk(address, _STATES) if address in self.functions else None
            self._walks[address] = None if walk is None or walk.opaque else walk
        return self._walks[address]

    def _resolve(self, function: int, value, active: frozenset) -> set[int] | None:
        """Every number that a value seen in this function can be."""
        if value is None or isinstance(value, int):
            return None if value is None else {value}
        kind, *rest = value
        if kind == "arg":
            return self._passed(function, rest[0], active)
        if kind not in ("add", "load", "bits") or (bases := self._resolve(function, rest[0], active)) is None:
            return None
        if kind == "bits":
            return {_bits(base, *rest[1:]) for base in bases}
        if kind == "add":
            return {base + rest[1] & _MASK for base in bases}
        found = {self.word(base + rest[1] & _MASK) for base in bases if base}
        # A null pointer among others says that there is nothing to read, unless something is there.
        if None in found or 0 in bases and (not found or any(rest[1] & _MASK in part for part in self.memory)):
            return None
        return found

    def _passed(self, function: int, number: int, active: frozenset) -> set[int] | None:
        """Every number that can arrive as this argument."""
        nodes, queue, found = {(function, number)}, [(function, number)], set()
        for function, number in queue:
            if (function, number) in active or len(active) + len(nodes) > _DEPTH or not self.closed(function):
                return None
            for caller, pos in self.callers[function]:
                caller = self.cold.get(caller, caller)
                walk = self._walk(caller)
                states = walk.at(pos) if walk else ()
                if not states:
                    return None
                for value in {walk.argument(state, number) for state in states}:
                    if isinstance(value, tuple) and value[0] == "arg":
                        if (node := (caller, value[1])) not in nodes:
                            nodes.add(node)
                            queue.append(node)
                    elif (reached := self._resolve(caller, value, active | nodes)) is None:
                        return None
                    else:
                        found |= reached
        return found

    def closed(self, address: int) -> bool:
        """Whether every call of this function is a direct one that is known."""
        if address not in self.callers or address in self.loose:
            return False
        pointers = {address, address | 1}
        if pointers & self.constants:
            return False
        moves = [(0xF240 | low >> 1 & 0x400 | low >> 12).to_bytes(2, "little")
                 + (low << 4 & 0x7000 | register << 8 | low & 0xFF).to_bytes(2, "little")
                 for low in (pointer & 0xFFFF for pointer in pointers) for register in range(15)]
        words = [pointer.to_bytes(4, "little") for pointer in pointers]
        return not any(any(word in s.data for word in words) or s.executable and any(move in s.data for move in moves)
                       for s in self.sections)

    def _unnamed_calls(self) -> set[int]:
        """What code without a symbol calls, such as labels in assembly."""
        found = set()
        for section in self.sections:
            if not section.executable:
                continue
            places = sorted((start, end) for where, start, end in self.functions.values() if where is section)
            free = 0
            for start, end in [*places, (len(section.data), 0)]:
                for pos in range(free, start, 2):  # nothing says where its instructions start
                    if not section.is_data(pos):
                        _, branches, calls = decode(section.data, pos, min(pos + 4, len(section.data)), section.is_data)
                        found |= {section.address + target for target in (branches | calls).values()}
                free = max(free, end)
        return found
