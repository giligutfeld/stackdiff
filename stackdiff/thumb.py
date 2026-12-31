"""Thumb instructions: what they write, where they go, and the constants they make."""

import struct


def signed(value: int, bits: int) -> int:
    return value - (1 << bits) if value >> (bits - 1) else value


def expand_imm(imm12: int) -> int:
    if imm12 >> 10 == 0:
        byte = imm12 & 0xFF
        return byte * (1, 0x00010001, 0x01000100, 0x01010101)[imm12 >> 8]
    value, rotate = 0x80 | imm12 & 0x7F, imm12 >> 7
    return (value >> rotate | value << (32 - rotate)) & 0xFFFFFFFF


def long_branch(h1: int, h2: int) -> int:
    s = h1 >> 10 & 1
    i1, i2 = 1 ^ (h2 >> 13 & 1) ^ s, 1 ^ (h2 >> 11 & 1) ^ s
    return signed(s << 24 | i1 << 23 | i2 << 22 | (h1 & 0x3FF) << 12 | (h2 & 0x7FF) << 1, 25)


def cond_branch(h1: int, h2: int) -> int:
    s, j1, j2 = h1 >> 10 & 1, h2 >> 13 & 1, h2 >> 11 & 1
    return signed(s << 20 | j2 << 19 | j1 << 18 | (h1 & 0x3F) << 12 | (h2 & 0x7FF) << 1, 21)


def decode(data: bytes, start: int, end: int, is_data) -> tuple[list, dict[int, int], dict[int, int]]:
    """The instructions as (position, first half, second half or None), and where direct branches and calls go."""
    instructions, branches, calls = [], {}, {}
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
        if h2 is None:
            if h1 & 0xF800 == 0xE000:
                branches[pos] = pos + 4 + signed(h1 & 0x7FF, 11) * 2
            elif h1 & 0xF000 == 0xD000 and h1 >> 8 & 0xF < 14:
                branches[pos] = pos + 4 + signed(h1 & 0xFF, 8) * 2
            elif h1 & 0xF500 == 0xB100:
                branches[pos] = pos + 4 + ((h1 >> 9 & 1) << 6 | (h1 >> 3 & 0x1F) << 1)
        elif h1 & 0xF800 == 0xF000 and h2 & 0x8000:
            if h2 & 0x5000 == 0x5000:
                calls[pos] = pos + 4 + long_branch(h1, h2)
            elif h2 & 0x1000:
                branches[pos] = pos + 4 + long_branch(h1, h2)
            elif not h2 & 0x4000 and h1 >> 7 & 7 != 7:
                branches[pos] = pos + 4 + cond_branch(h1, h2)
            elif h2 & 0xF001 == 0xC001 and h1 & 0xFF80 == 0xF000:  # le, wls: loops of ARMv8.1-M
                distance = (h2 & 0x7FE) << 1 | h2 >> 10 & 2
                branches[pos] = pos + 4 + (-distance if h1 & 0xF == 0xF else distance)
        pos += 2 if h2 is None else 4
    return instructions, branches, calls


def written(h1: int, h2: int | None) -> set[int]:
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
    if h1 & 0xFF00 == 0xDF00:  # svc: the handler can change these
        return {0, 1, 2, 3, 12}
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


def constant(values: dict, data: bytes, pos: int, h1: int, h2: int | None) -> tuple[int, int] | None:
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
    imm12 = immediate12(h1, h2)
    if h1 & 0xFBEF == 0xF04F and not h2 & 0x8000:
        return register, expand_imm(imm12)
    if h1 & 0xFBEF == 0xF06F and not h2 & 0x8000:
        return register, ~expand_imm(imm12)
    if h1 & 0xFBF0 == 0xF240 and not h2 & 0x8000:
        return register, (h1 & 0xF) << 12 | imm12
    if h1 & 0xFBF0 == 0xF2C0 and not h2 & 0x8000 and register in values:
        return register, values[register] & 0xFFFF | ((h1 & 0xF) << 12 | imm12) << 16
    if h1 == 0xF8DF:
        return literal(h2 & 0xFFF, h2 >> 12)
    return None


def immediate12(h1: int, h2: int) -> int:
    return (h1 >> 10 & 1) << 11 | (h2 >> 12 & 7) << 8 | h2 & 0xFF


def ends_flow(h1: int, h2: int | None) -> bool:
    if h2 is None:
        return (h1 & 0xF800 == 0xE000 or h1 & 0xFF87 == 0x4700 or h1 & 0xFF00 == 0xBD00
                or h1 & 0xFF87 in (0x4687, 0x4487) or h1 & 0xFF00 in (0xDE00, 0xBE00))
    return ((h1 & 0xF800 == 0xF000 and h2 & 0xD000 == 0x9000)
            or (h1 & 0xFFF0 == 0xE8D0 and h2 & 0xFFE0 == 0xF000)
            or (h1 & 0xFE50 == 0xE810 and h2 & 0x8000 != 0)
            or (h1 & 0xFF70 == 0xF850 and h2 >> 12 == 15))


def table_jump(h1: int, h2: int | None) -> bool:
    if h2 is None:
        return h1 & 0xFF87 in (0x4687, 0x4487) and h1 >> 3 & 0xF != 14
    return h1 == 0xE8DF or (h1 & 0xFF70 == 0xF850 and h2 >> 12 == 15 and h1 & 0xF != 13)


def table(data: bytes, pos: int, h1: int, h2: int | None, following: list[int], origin: int) -> list[int]:
    """Where a jump through a table goes. The table follows it and ends where code or the first target begins.

    following: positions of the next instructions, of which one can be padding. origin: the address of the data.
    """
    if h1 == 0xE8DF and h2 & 0xFFE0 == 0xF000:
        return offsets(data, pos + 4, 2 if h2 & 0x10 else 1, False, following[0])
    start = pos + 4 + 3 & ~3
    if h1 & 0xFFF8 != 0xF850 or h2 & 0xFFF0 != 0xF020 or int.from_bytes(data[pos - 2 : pos], "little") != (
            0xA000 | (h1 & 7) << 8 | start - (pos + 2 & ~3) >> 2):  # adr
        return []
    found, end = [], next((at for at in following if at > start), len(data))
    while start + 4 * len(found) + 4 <= end:
        at = start + 4 * len(found)
        target = int.from_bytes(data[at : at + 4], "little") - origin
        if not target & 1 or not 0 < target < len(data):
            return []
        found.append(target - 1)
        if target > start:
            end = min(end, target - 1)
    return found


def offsets(data: bytes, start: int, size: int, negative: bool, end: int) -> list[int]:
    """The addresses in a table of distances from its start, in halfwords."""
    found, at = [], start
    end = end if end > at else len(data)
    while at + size <= end:
        if offset := int.from_bytes(data[at : at + size], "little", signed=negative) * 2:  # else: padding
            found.append(start + offset)
            if offset > 0:
                end = min(end, found[-1])
        at += size
    return found
