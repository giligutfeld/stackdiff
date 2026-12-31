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


def task_stacks(build) -> dict[str, TaskStack]:
    """By function id."""
    found = {}
    linker = build.linker
    for unit, obj in linker.images.items() if linker else ():
        limit = 8 * any(code.stack_limit for code in obj.functions.values())  # PSPLIM is saved too
        has_fpu = obj.fpu or any(code.fpu for code in obj.functions.values())
        for label, task in obj.tasks.items():
            size, creator = task.size, task.creator
            if not (functions := linker.at(unit, obj.addresses[label])):
                # One of several statics, so the size is only certain if all are tasks that have it.
                name = label.partition("@")[0]
                functions = [s.function for s in build.symbols.get(name, [])]
                sizes = {obj.tasks[n].size if n in obj.tasks else None for n in obj.functions if n.partition("@")[0] == name}
                size = size if sizes == {size} else None
            overhead, fpu = EXCEPTION
            if creator.context:
                overhead, fpu = overhead + _SWITCH[0] + limit + _TOP, fpu + _SWITCH[1]
            if wrapper := creator.wrapper and build.find(creator.wrapper):
                overhead += wrapper[0].frame
            for function in functions:
                found[function.id] = TaskStack(size, task.source, overhead, fpu if has_fpu else 0)
    return found
