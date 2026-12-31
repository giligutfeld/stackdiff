"""RTOS tasks and the size of their stacks, read from a linked image.

The size is an argument of the call that creates the task, so the constants in
registers and stack slots at that call give it away.
"""

import re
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


_ZEPHYR = Creator(3, 2, context=False)
_THREADX = Creator(2, 5)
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
    "k_work_queue_start": Creator("work_queue_main", 2, context=False),
}
_ZEPHYR_STATIC = re.compile(r"^_k_thread_data_")  # K_THREAD_DEFINE
_STACK_SIZE = re.compile(r"^_*(min_)?stack_size_*$", re.I)  # linker script symbols


@dataclass
class Task:
    size: int | None  # smallest seen, None when it is not a constant
    source: str
    context: bool


def creates_tasks(name: str) -> bool:
    return _CLONE.sub("", name) in _CREATORS


def find_tasks(sites: list[tuple[str, dict[int, int]]], symbols: list, named: dict[int, list[str]], read) -> dict[str, Task]:
    """Tasks by function name.

    sites: calls that create tasks, with the constants known there: registers under their number,
    stack arguments under 16 + offset. read: returns a word of the image, or None.
    """
    tasks: dict[str, Task] = {}

    def add(names, size: int | None, source: str, context: bool) -> None:
        size = size if size and size < _LIMIT else None
        for name in names:
            old = tasks.get(name)
            if old is None or old.size is None or (size and size < old.size):
                tasks[name] = Task(size or (old.size if old else None), source, context)

    def attribute(address: int | None) -> int | None:
        return read(address + 20) if address else None

    for name, values in sites:
        arguments = [values.get(n if n < 4 else 4 * n) for n in range(10)]
        source = _CLONE.sub("", name)
        creator = _CREATORS[source]
        if isinstance(creator.entry, str):
            if source == name:
                add([creator.entry], arguments[creator.size], source, creator.context)
            continue
        entry, size, least = creator.entry, None, 1
        if source != name:
            # The optimiser made a copy without the arguments that never change, so the rest moved.
            entries = [n for n, value in enumerate(arguments) if value in named]
            if len(entries) != 1:
                continue
            entry, least = entries[0], _SURE
        if creator.size == _ATTRIBUTES:
            places = [entry + 2] if source == name else [entry + 1, entry + 2]
            sizes = [attribute(arguments[n]) for n in places]
        else:
            sizes = [arguments[n] for n in [entry + creator.size - creator.entry] if n >= 0]
        size = next((s * creator.unit for s in sizes if s and least <= s * creator.unit < _LIMIT), None)
        add(named.get(arguments[entry], []), size, source, creator.context)
    for label, address, _, info, _ in symbols:
        if info & 0xF == 1 and _ZEPHYR_STATIC.match(label):
            add(named.get(read(address + 12), []), read(address + 8), "K_THREAD_DEFINE", False)
    return tasks


def main_stack(symbols: list) -> int | None:
    """What the linker script reserves for the main stack, if it says so."""
    sizes = {value for label, value, _, _, index in symbols if index == 0xFFF1 and _STACK_SIZE.match(label)}
    return sizes.pop() if len(sizes) == 1 and 64 <= min(sizes) < _LIMIT else None
