"""RTOS tasks and the size of their stacks, read from a linked image.

The size is an argument of the call that creates the task, so the constants in
registers and stack slots at that call give it away.
"""

import re
from bisect import bisect_right
from dataclasses import dataclass

from .flow import ARGUMENTS

_ATTRIBUTES = -1  # the third argument points to an osThreadAttr_t
_LIMIT = 0x1000000  # no stack is this large; addresses are
_SIZE = 20  # where the size is in an osThreadAttr_t
_WRAPPERS = 4  # functions to go up through
_PATHS = 32  # compilers let calls with different arguments share one instruction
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
    size: int | None  # the smallest, None when one of them is not a constant
    source: str
    creator: Creator


def creates_tasks(name: str) -> bool:
    return _CLONE.sub("", name) in _CREATORS


def _calls(image, creations: list, named: dict[int, list[str]]) -> list[tuple[str, int, list, list]]:
    """The calls that create tasks: name and address of the creator, its arguments, and the size behind each that is a pointer.

    A call reached in several ways is there once for each. One in a function that passes on what it
    gets is followed to the callers of that function.
    """
    found, walks, done = [], {}, set()

    def states(function: int, pos: int):
        if function not in walks:
            walks[function] = image.walk(function, _PATHS, trusting=True)
        return ((walks[function], state) for state in walks[function].at(pos))

    def follow(name: str, target: int, function: int, values: list, seen: tuple) -> None:
        if (step := (target, function, *values)) in done:
            return
        done.add(step)
        creator = _CREATORS[_CLONE.sub("", name)]
        wanted = values if name not in _CREATORS else [
            values[creator.entry] if isinstance(creator.entry, int) else None,
            values[creator.size if creator.size != _ATTRIBUTES else ARGUMENTS + 2]]
        passed_on = any(isinstance(value, tuple) for value in wanted) and len(seen) < _WRAPPERS and function not in seen
        if not passed_on or not image.closed(function):
            values_here = [value if isinstance(value, int) else None for value in values]
            found.append((name, target, values_here[:ARGUMENTS], values_here[ARGUMENTS:]))
        if passed_on:
            for caller, pos in image.callers.get(function, ()):
                for walk, state in states(caller, pos):
                    follow(name, target, caller, [walk.passed(state, value) for value in values], (*seen, function))

    for name, target, function, pos in creations:
        if any(creates_tasks(label) for label in named.get(function | 1, ())):
            continue  # one creator that uses another
        pointers = _CREATORS[_CLONE.sub("", name)].size == _ATTRIBUTES
        for walk, state in states(function, pos):
            arguments = [walk.argument(state, n) for n in range(ARGUMENTS)]
            follow(name, target, function, arguments + [walk.member(state, a, _SIZE) if pointers else None for a in arguments], ())
    return found


def find_tasks(image, creations: list, symbols: list, named: dict[int, list[str]], read) -> dict[str, Task]:
    """Tasks by function name.

    creations: calls that create tasks, as name, address, and the function and position they are in.
    read: returns a word of the image, or None.
    """
    tasks: dict[str, Task] = {}

    def add(names, size: int | None, source: str, creator: Creator) -> None:
        size = size if size and size < _LIMIT else None
        for name in names:
            old = tasks.get(name)
            if not old or old.size and not (size and size >= old.size):
                tasks[name] = Task(size, source, creator)

    def attribute(address: int | None, seen: int | None) -> int | None:
        return seen if seen is not None or not address else image.word(address + _SIZE)

    objects = sorted((address, address + size) for _, address, size, info, _ in symbols if info & 0xF == 1 and address and size)

    def room(address: int) -> int:
        """Bytes from here to the end of the variable that this points into, 0 if it does not."""
        after = bisect_right(objects, (address, _LIMIT << 8))
        return max((end - address for _, end in objects[max(after - 8, 0) : after]), default=0)

    def addresses(arguments: list) -> set[int]:
        """What tells tasks apart in the first arguments. A name can be at a low address, but it is the second."""
        return {value for n, value in enumerate(arguments[:4]) if value and (n == 1 or value >= _LIMIT or room(value))}

    calls = _calls(image, creations, named)
    owners: dict[int, set] = {}  # tasks by what they were created with
    unread = set()  # what calls were given that do not show which task they create
    moved: dict[int, list] = {}  # calls of copies that the optimiser made
    for name, target, arguments, members in calls:
        source = _CLONE.sub("", name)
        creator = _CREATORS[source]
        if source != name:
            entries = [] if isinstance(creator.entry, str) else [n for n in range(creator.entry + 1) if arguments[n] in named]
            entry = entries[0] if len(entries) == 1 else None
            if entry is not None:
                moved.setdefault(target, []).append((source, creator, entry, arguments, members))
        elif isinstance(creator.entry, str):
            add([creator.entry], arguments[creator.size], source, creator)
        else:
            size = attribute(arguments[2], members[2]) if creator.size == _ATTRIBUTES else arguments[creator.size]
            entry = None if arguments[creator.entry] is None else creator.entry
            if entry is not None:
                add(named.get(arguments[entry], []), size and size * creator.unit, source, creator)
        if isinstance(creator.entry, int):
            if entry is None:
                unread |= addresses(arguments)
            else:
                for address in addresses(arguments):
                    owners.setdefault(address, set()).add((arguments[entry], source))

    for target, calls in moved.items():
        # Arguments that never change are gone from a copy, so the others are elsewhere. One of them is the
        # size if the copy uses it as one. A mere multiplication by 4 counts if every stack that comes with it
        # is that large too.
        creator = calls[0][1]
        if creator.size == _ATTRIBUTES:
            columns = [[attribute(args[entry + n], members[entry + n]) for _, _, entry, args, members in calls]
                       for n in (1, 2) if image.reads(target, calls[0][2] + n, _SIZE - 4, _SIZE)]
        elif creator is _ZEPHYR:  # everything before it is an address
            columns = [[size and (0 if room(size) else size) for size in (args[max(entry - 1, 0)] for _, _, entry, args, _ in calls)]]
        else:
            columns = [[args[n] and args[n] * creator.unit for *_, args, _ in calls] for n in range(ARGUMENTS)
                       if (image.fills(target, n) if creator.unit == 1 else image.allocates(target, n) or image.multiplies(target, n) and all(
                           args[n] is None or args[n] * creator.unit in {room(value) for value in args if value} for *_, args, _ in calls))]
        if len({entry for _, _, entry, *_ in calls}) > 1:
            columns = []
        columns = [c for c in columns if any(c) and all(s is None or _SURE <= s < _LIMIT and s % 4 == 0 for s in c)]
        sizes = columns[0] if len(columns) == 1 else [None] * len(calls)
        for (source, creator, entry, arguments, _), size in zip(calls, sizes):
            add(named[arguments[entry]], size, source, creator)
    for task, source in {owner for address in unread for owner in owners.get(address, ())}:
        add(named.get(task, []), None, source, _CREATORS[source])  # it may be created again, with another stack

    for label, address, _, info, _ in symbols:
        if info & 0xF == 1 and _ZEPHYR_STATIC.match(label):
            add(named.get(read(address + 12), []), read(address + 8), "K_THREAD_DEFINE", _ZEPHYR)
    return tasks


def main_stack(symbols: list) -> int | None:
    """What the linker script reserves for the main stack, if it says so."""
    sizes = {value for label, value, _, _, index in symbols if index == 0xFFF1 and _STACK_SIZE.match(label)}
    return sizes.pop() if len(sizes) == 1 and 64 <= min(sizes) < _LIMIT else None
