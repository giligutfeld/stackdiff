"""Minimal ARM ELF object reader.

The compiler's stack report says nothing about inline assembly, naked
functions, weak symbols, aliases or tail calls. The object file does, so we
scan its Thumb code for exactly those facts.
"""

import re
import struct
from bisect import bisect_right
from dataclasses import dataclass, field

_CALL, _JUMPS = 10, {30, 51, 102, 103}  # R_ARM_THM_CALL, R_ARM_THM_JUMP*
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
    stack_reload: bool = False  # SP overwritten, normal only in a frame's epilogue
    stack_switch: bool = False
    indirect: bool = False
    stray_jump: bool = False  # branches into the middle of other code
    falls_into: str = ""  # symbol that execution runs into past the end
    calls: set[str] = field(default_factory=set)
    jumps: set[str] = field(default_factory=set)


@dataclass
class ObjectFile:
    functions: dict[str, Code] = field(default_factory=dict)
    aliases: dict[str, list[str]] = field(default_factory=dict)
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


class _Constants:
    """Short-lived register constants, enough for 'ldr r3, =-520; add sp, r3'."""

    WINDOW = 8

    def __init__(self):
        self.values: dict[int, tuple[int, int]] = {}
        self.clock = 0

    def set(self, register: int, value: int) -> None:
        self.values[register] = value & 0xFFFFFFFF, self.clock

    def get(self, register: int) -> int | None:
        value, when = self.values.get(register, (0, -self.WINDOW - 1))
        return value if self.clock - when <= self.WINDOW else None


def _track(known: _Constants, data: bytes, pos: int, h1: int, h2: int | None) -> None:
    def literal(offset: int, register: int) -> None:
        where = (pos + 4 & ~3) + offset
        if 0 <= where <= len(data) - 4:
            known.set(register, struct.unpack_from("<I", data, where)[0])

    known.clock += 1
    if h2 is None:
        low, source = h1 & 7, h1 >> 3 & 7
        if h1 & 0xF800 == 0x4800:
            literal((h1 & 0xFF) * 4, h1 >> 8 & 7)
        elif h1 & 0xF800 == 0x2000:
            known.set(h1 >> 8 & 7, h1 & 0xFF)
        elif h1 & 0xF800 == 0 and (value := known.get(source)) is not None:
            known.set(low, value << (h1 >> 6 & 0x1F))
        elif h1 & 0xFFC0 == 0x4240 and (value := known.get(source)) is not None:
            known.set(low, -value)
        return
    register = h2 >> 8 & 0xF
    imm12 = (h1 >> 10 & 1) << 11 | (h2 >> 12 & 7) << 8 | h2 & 0xFF
    if h1 & 0xFBEF == 0xF04F and not h2 & 0x8000:
        known.set(register, _expand_imm(imm12))
    elif h1 & 0xFBF0 == 0xF240 and not h2 & 0x8000:
        known.set(register, (h1 & 0xF) << 12 | imm12)
    elif h1 & 0xFBF0 == 0xF2C0 and not h2 & 0x8000 and (value := known.get(register)) is not None:
        known.set(register, value & 0xFFFF | ((h1 & 0xF) << 12 | imm12) << 16)
    elif h1 == 0xF8DF:
        literal(h2 & 0xFFF, h2 >> 12)


def _ends_flow(h1: int, h2: int | None) -> bool:
    if h2 is None:
        return (h1 & 0xF800 == 0xE000 or h1 & 0xFF87 == 0x4700 or h1 & 0xFF00 == 0xBD00
                or h1 & 0xFF87 == 0x4687 or h1 & 0xFF00 in (0xDE00, 0xBE00))
    return ((h1 & 0xF800 == 0xF000 and h2 & 0xD000 == 0x9000) or h1 & 0xFFF0 == 0xE8D0
            or (h1 & 0xFFD0 == 0xE890 and h2 & 0x8000 != 0)
            or (h1 & 0xFF70 == 0xF850 and h2 >> 12 == 15))


def _scan(code: Code, data: bytes, start: int, end: int, is_data, branch) -> bool:
    """Record what the code does; returns whether it can run past its end."""
    pos, known, open_end = start, _Constants(), True

    def adjust(amount: int | None) -> None:
        if amount is None:
            code.register_adjust = True
        elif amount >> 31:
            code.pushed += (1 << 32) - amount

    while pos + 2 <= end:
        if is_data(pos):
            pos += 2
            continue
        h1 = struct.unpack_from("<H", data, pos)[0]
        if h1 >> 11 < 0x1D:
            if h1 & 0xFE00 == 0xB400:
                code.pushed += 4 * (h1 & 0x1FF).bit_count()
            elif h1 & 0xFF80 == 0xB080:
                code.pushed += 4 * (h1 & 0x7F)
            elif h1 & 0xFF87 == 0x4485:
                adjust(known.get(h1 >> 3 & 0xF))
            elif h1 & 0xFF87 == 0x4685:
                code.stack_reload = True
            elif h1 & 0xFF87 == 0x4780 or (h1 & 0xFF87 == 0x4700 and h1 != 0x4770):
                code.indirect = True
            elif h1 & 0xF800 == 0xE000:
                branch(pos, _signed(h1 & 0x7FF, 11) * 2, False)
            elif h1 & 0xF000 == 0xD000 and h1 >> 8 & 0xF < 14:
                branch(pos, _signed(h1 & 0xFF, 8) * 2, False)
            _track(known, data, pos, h1, None)
            if h1 not in (0xBF00, 0x46C0):  # padding
                open_end = not _ends_flow(h1, None)
            pos += 2
            continue
        if pos + 4 > end:
            break
        h2 = struct.unpack_from("<H", data, pos + 2)[0]
        if h1 == 0xE92D:
            code.pushed += 4 * h2.bit_count()
        elif h1 == 0xF84D and h2 & 0x0F00 == 0x0D00:
            code.pushed += h2 & 0xFF
        elif h1 == 0xE96D:
            code.pushed += 4 * (h2 & 0xFF)
        elif h1 & 0xFFBF == 0xED2D:
            code.pushed += 4 * (h2 & 0xFE)
        elif h1 & 0xFBEF == 0xF1AD and h2 & 0x8F00 == 0x0D00:
            code.pushed += _expand_imm((h1 >> 10 & 1) << 11 | (h2 >> 12 & 7) << 8 | h2 & 0xFF)
        elif h1 & 0xFBFF == 0xF2AD and h2 & 0x8F00 == 0x0D00:
            code.pushed += (h1 >> 10 & 1) << 11 | (h2 >> 12 & 7) << 8 | h2 & 0xFF
        elif h1 & 0xFFEF == 0xEBAD and h2 & 0x0F00 == 0x0D00:
            amount = known.get(h2 & 0xF) if h2 & 0x70F0 == 0 else None
            adjust(-amount & 0xFFFFFFFF if amount is not None else None)
        elif h1 & 0xFFE0 == 0xF380 and h2 & 0xFF00 == 0x8800 and h2 & 0x7F in (8, 9):
            code.stack_switch = True
        elif h1 == 0xF3EF and h2 & 0xF07F == 0x8009:
            code.stack_switch = True
        elif h1 & 0xF800 == 0xF000 and h2 & 0x8000:
            if h2 & 0xD000 == 0xD000:
                branch(pos, _long_branch(h1, h2), True)
            elif h2 & 0xD000 == 0x9000:
                branch(pos, _long_branch(h1, h2), False)
            elif h2 & 0xD000 == 0x8000 and h1 >> 7 & 7 != 7:
                branch(pos, _cond_branch(h1, h2), False)
        _track(known, data, pos, h1, h2)
        open_end = not _ends_flow(h1, h2)
        pos += 4
    return open_end


def parse_object(data: bytes) -> ObjectFile | None:
    """Read a 32-bit ARM object or linked image; None for anything else."""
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
    for section in sections:
        if section[1] == 9:
            target = relocations.setdefault(section[7], {})
            for offset in range(section[4], section[4] + section[5], 8):
                where, info = struct.unpack_from("<II", data, offset)
                if info & 0xFF == _CALL or info & 0xFF in _JUMPS:
                    target[where] = (info >> 8, info & 0xFF)

    absolute: dict[int, list[str]] = {}
    seen: dict[str, tuple[int, int]] = {}
    duplicates = set()
    for index, entries in by_section.items():
        for address, _, label, _ in entries:
            if result.linked:
                absolute.setdefault(sections[index][3] + address, []).append(label)
                if seen.setdefault(label, (index, address)) != (index, address):
                    duplicates.add(label)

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

            def branch(pos, distance, is_call, code=code, address=address, end=end, origin=origin,
                       entries=entries, relocs=relocs):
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

            if _scan(code, body, address, min(end, length), is_data, branch) and end in groups:
                code.falls_into = groups[end][0][2]
            names = [e[2] for e in groups[address]]
            for _, _, name, bind in groups[address]:
                binding = {_LOCAL: "local", _WEAK: "weak"}.get(bind, "global")
                result.functions[name] = Code(
                    name, binding, code.pushed, code.register_adjust, code.stack_reload,
                    code.stack_switch, code.indirect, code.stray_jump, code.falls_into,
                    code.calls, code.jumps,
                )
                result.aliases[name] = [n for n in names if n != name]

    # Split-off cold paths run on their parent's frame.
    for name in [n for n in result.functions if _COLD.search(n)]:
        parent = result.functions.get(_COLD.sub("", name))
        cold = result.functions[name]
        if parent:
            parent.calls |= cold.calls
            parent.jumps |= cold.jumps
            parent.pushed += cold.pushed
            parent.indirect |= cold.indirect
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
