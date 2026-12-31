"""RTOS tasks and the size of their stacks, read from a linked image.

The size is an argument of the call that creates the task, so the constants in
registers and stack slots at that call give it away.
"""

import re
from bisect import bisect_right
from dataclasses import dataclass

_ATTRIBUTES = -1  # the third argument points to an osThreadAttr_t
_LIMIT = 0x1000000  # no stack is this large; addresses are
_CLONE = re.compile(r"\.(constprop|isra)\..*$")
_SURE = 256  # smallest size to believe when arguments were moved: more than any priority


@dataclass
class Creator:
    """Arguments of a function that creates tasks, counted from 0."""

    entry: int | str  # the task function, or its name when it is always the same
    size: int  # the stack size
    unit: int = 1  # bytes per unit of that size
    context: bool = True  # whether a switch saves the other registers on the task's stack too
    wrapper: str = ""  # the function that calls the task


_ZEPHYR = Creator(3, 2, context=False, wrapper="z_thread_entry")
_THREADX = Creator(2, 5, wrapper="_tx_thread_shell_entry")
_FREERTOS = Creator(0, 2, 4)
_CREATORS = {
    "xTaskCreate": _FREERTOS,
    "xTaskCreateStatic": _FREERTOS,
    "xTaskCreateAffinitySet": _FREERTOS,
    "xTaskCreateStaticAffinitySet": _FREERTOS,
    "osThreadNew": Creator(0, _ATTRIBUTES),
    "_tx_thread_create": _THREADX,
    "_txe_thread_create": _THREADX,
    "k_thread_create": _ZEPHYR,
    "z_impl_k_thread_create": _ZEPHYR,
    "z_setup_new_thread": _ZEPHYR,
    "k_work_queue_start": Creator("work_queue_main", 2, context=False, wrapper="z_thread_entry"),
}
_ZEPHYR_STATIC = re.compile(r"^_k_thread_data_")  # K_THREAD_DEFINE
_STACK_SIZE = re.compile(r"^_*(min_)?stack_size_*$", re.I)  # linker script symbols


@dataclass
class Task:
    size: int | None  # smallest seen, None when it is not a constant
    source: str
    creator: Creator


def creates_tasks(name: str) -> bool:
    return _CLONE.sub("", name) in _CREATORS


def find_tasks(sites: list[tuple[str, dict[int, int]]], symbols: list, named: dict[int, list[str]], read) -> dict[str, Task]:
    """Tasks by function name.

    sites: calls that create tasks, with the constants known there: registers under their number,
    stack arguments under 16 + offset. A call reached in several ways is there once for each.
    read: returns a word of the image, or None.
    """
    tasks: dict[str, Task] = {}

    def add(names, size: int | None, source: str, creator: Creator) -> None:
        size = size if size and size < _LIMIT else None
        for name in names:
            old = tasks.get(name)
            if old is None or old.size is None or (size and size < old.size):
                tasks[name] = Task(size or (old.size if old else None), source, creator)

    def attribute(address: int | None) -> int | None:
        return read(address + 20) if address else None

    objects = sorted((address, address + size) for _, address, size, info, _ in symbols if info & 0xF == 1 and address and size)

    def room(address: int) -> int:
        """Bytes from here to the end of the variable that this points into, 0 if it does not."""
        after = bisect_right(objects, (address, _LIMIT << 8))
        return max((end - address for _, end in objects[max(after - 8, 0) : after]), default=0)

    def is_text(address: int) -> bool:
        return (word := read(address)) is not None and all(
            chr(byte).isprintable() and byte < 128 for byte in word.to_bytes(4, "little").split(b"\0")[0] or b"\0")

    moved: dict[str, list] = {}  # calls of copies that the optimiser made
    for name, values in sites:
        arguments = [values.get(n if n < 4 else 4 * n) for n in range(10)]
        source = _CLONE.sub("", name)
        creator = _CREATORS[source]
        if source != name:
            entries = [n for n, value in enumerate(arguments) if value in named]
            if len(entries) == 1 and not isinstance(creator.entry, str):
                moved.setdefault(name, []).append((source, creator, entries[0], arguments))
        elif isinstance(creator.entry, str):
            add([creator.entry], arguments[creator.size], source, creator)
        else:
            size = attribute(arguments[2]) if creator.size == _ATTRIBUTES else arguments[creator.size]
            add(named.get(arguments[creator.entry], []), size and size * creator.unit, source, creator)

    for calls in moved.values():
        # Arguments that never change are gone from a copy, so the others are elsewhere. What is where
        # the size should be is the size only if it looks like one, and not like an address, in every call.
        found = []
        for _, creator, entry, arguments in calls:
            if creator.size == _ATTRIBUTES:
                places = [arguments[n] for n in (entry + 1, entry + 2)]
                sizes = [attribute(place) if room(place) >= 24 else 0 for place in places if place is not None]
            else:
                place = entry + creator.size - creator.entry
                sizes = [arguments[place]] if place >= 0 else [0]
                sizes = [0 if size and (room(size) or is_text(size)) else size for size in sizes]
            sizes = [size * creator.unit for size in sizes if size is not None]
            found.append((next((s for s in sizes if _SURE <= s < _LIMIT and s % 4 == 0), None), bool(sizes)))
        sure = all(size or not known for size, known in found)
        for (source, creator, entry, arguments), (size, _) in zip(calls, found):
            add(named[arguments[entry]], size if sure else None, source, creator)

    for label, address, _, info, _ in symbols:
        if info & 0xF == 1 and _ZEPHYR_STATIC.match(label):
            add(named.get(read(address + 12), []), read(address + 8), "K_THREAD_DEFINE", _ZEPHYR)
    return tasks


def main_stack(symbols: list) -> int | None:
    """What the linker script reserves for the main stack, if it says so."""
    sizes = {value for label, value, _, _, index in symbols if index == 0xFFF1 and _STACK_SIZE.match(label)}
    return sizes.pop() if len(sizes) == 1 and 64 <= min(sizes) < _LIMIT else None
