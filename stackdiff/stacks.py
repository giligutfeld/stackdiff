"""The stack of each RTOS task, as the linked image shows it: its size, and what the RTOS itself puts there."""

from dataclasses import dataclass

EXCEPTION = 36, 72  # what an interrupt puts on the stack it interrupts; and what more if the FPU was used
_SWITCH = 36, 64  # what a task switch adds, except where the RTOS keeps it elsewhere
_TOP = 8  # what such an RTOS leaves unused at the start of a stack


@dataclass
class TaskStack:
    size: int | None  # None when it is not a constant
    source: str  # what creates the task
    overhead: int
    fpu_overhead: int


def images(build) -> list:
    """The linked images among the libraries of a build."""
    exported = build.linker.exported.values() if build.linker else ()
    return list({id(obj): obj for sources in exported for _, obj, _ in sources if obj.linked}.values())


def task_stacks(build) -> dict[str, TaskStack]:
    """By function id."""
    found = {}
    for obj in images(build):
        limit = 8 * any(code.stack_limit for code in obj.functions.values())  # PSPLIM is saved too
        by_name: dict[str, list] = {}
        for name, task in obj.tasks.items():
            by_name.setdefault(name.partition("@")[0], []).append(task)
        for name, tasks in by_name.items():
            creator, source = tasks[0].creator, tasks[0].source
            size = tasks[0].size if len({t.size for t in tasks}) == 1 else None  # else statics that share a name
            overhead, fpu = EXCEPTION
            if creator.context:
                overhead, fpu = overhead + _SWITCH[0] + limit + _TOP, fpu + _SWITCH[1]
            if wrapper := creator.wrapper and build.find(creator.wrapper):
                overhead += wrapper[0].frame
            for symbol in build.symbols.get(name, []):
                found[symbol.function.id] = TaskStack(size, source, overhead, fpu)
    return found
