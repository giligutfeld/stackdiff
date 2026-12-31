# stackdiff

Shows in a pull request which Cortex-M tasks and interrupt handlers need more stack than before, and which call
chain is responsible. It compares two GCC builds. No configuration is needed to start, and there are no
dependencies besides Python 3.11+.

## Example

[Crazyflie pull request 1377](https://github.com/bitcraze/crazyflie-firmware/pull/1377), a drone firmware on
FreeRTOS. Two build directories go in, nothing else (excerpt):

> ### 🔺 Stack usage grew for 2 of 74 entry points
>
> | Entry point | Base | Head | Change | Budget | |
> |---|--:|--:|--:|--:|---|
> | `crtpCommanderHighLevelTask` | 1104 + ? | 1496 + ? | +392 | 1200 | ❌ over budget |
> | `stabilizerTask` | 1056 + ? | 1432 + ? | +376 | 1800 | 🔺 grew |
>
> **`crtpCommanderHighLevelTask`**
> - +392: `maxisangle` joined the deepest chain (392 bytes)
> - +88: `piecewise_eval` joined the deepest chain (88 bytes)
> - …
> - ℹ️ 416 of these bytes are for `__kernel_rem_pio2f`, which `sin`, `cos` and `tan` call only for angles above
>   201 radians. To leave it out: `[assume.__kernel_rem_pio2f]` `stack = 0`

The tasks and their stack sizes (1200 and 1800 bytes) were read from the linked image. "Over budget" is about the
worst case in the call graph: without the rare path named in the last line, that task fits. It is a merged pull
request used as an example, not a bug report.

## Try it on your firmware

1. Add `-fstack-usage -fcallgraph-info=su` to the compiler flags (GCC 10 or newer) and build. Keep the object files
   and the linked ELF in the build directory.
2. Run:

```sh
pip install git+https://github.com/giligutfeld/stackdiff@v0.2.0   # "stackdiff" on PyPI is another project
stackdiff report build        # every task, interrupt handler and main in this build
stackdiff diff base head      # what changed between two builds
```

Without a configuration nothing fails; the report only informs.

## GitHub Action

```yaml
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  stack:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v7
        with: { path: head }
      - uses: actions/checkout@v7
        with: { path: base, ref: "${{ github.event.pull_request.base.sha }}" }
      - run: sudo apt-get update && sudo apt-get install -y gcc-arm-none-eabi libnewlib-arm-none-eabi
      - run: make -C base && make -C head     # with the two flags above
      - uses: giligutfeld/stackdiff@v0.2.0
        with:
          base: base/build
          head: head/build
          # config: head/stackdiff.toml       # optional; needed to make the check fail
```

It keeps one comment per pull request up to date and also writes the job summary. Pull requests from forks have a
read-only token, so they only get the summary. Build both sides with the same compiler.

## Can the numbers be trusted?

The predictions were compared with the stack that the same code used in QEMU. "Wrong" means that more was used than
stackdiff said, although it reported nothing unknown. Tables, methods and commands: [RESULTS.md](RESULTS.md).

| Checked | Amount | No unknowns | Wrong |
|---|--:|--:|--:|
| Real code in QEMU, 8 combinations of core and optimisation | 1,016 measurements | 926 | 0 |
| The same code as FreeRTOS tasks, on 4 ports | 1,016 tasks | 960 | 0 |
| Zephyr threads in 13 applications | 84 threads | 47 | 0 |
| Random programs | 400 programs | 400 ¹ | 0 |
| Targets of function pointers in random programs | 4,200 builds | 815 | 0 |

¹ 225 of them only after an unknown was answered by hand, such as the depth of a recursion. The real code has such answers too.

Replaying 2,748 commits of 22 open-source projects showed growth in 171 of them, once from 120 bytes to 16,600
([all projects](RESULTS.md#histories)).

Real code here means 19 open-source projects such as littlefs, zlib, LZ4, Lua and CMSIS-DSP. None of this ran on
physical boards.

## What is counted

- **Your functions**: GCC's own figures, checked against the instructions that move SP. GCC reports inline and naked
  assembly as 0 bytes; the check finds it.
- **Library functions** (libc, libm, vendor blobs): measured from their machine code in the linked image.
- **What the RTOS adds**: the exception frame and the registers saved on a task's own stack at a switch. FPU registers
  are only counted for tasks whose code uses the FPU, so a first `float` in a task shows up as 136 bytes on FreeRTOS.
- **Task stack sizes**: read from the calls that create the tasks (FreeRTOS, CMSIS-RTOS, Zephyr, ThreadX), also behind
  wrapper functions. If a pull request changes a stack size, the report uses the new one.
- **Callbacks**: followed when the image proves every possible target, for example a `const` driver table. Otherwise
  they are reported as unknown, never guessed.

## What `+ ?` means

Something reachable has an unknown stack use, so staying under the budget is **not proven**. Every unknown is listed
with the path that reaches it. In real firmware many tasks have one, mostly callbacks stored in RAM. Each can be
answered once in the configuration:

| Unknown | Answer with |
|---|---|
| function pointer | `calls` |
| recursion | `recursion` |
| dynamic allocation | `frame` |
| assembly | `stack` or `frame` |
| no stack data | `libraries`, or `stack` |
| ambiguous or unverified | keep the `.o` files and the linked ELF |

## Configuration

`stackdiff init build -o stackdiff.toml` writes everything it found and the open questions. Answers are trusted,
not checked.

```toml
libraries = ["firmware.elf"]     # in each build directory; library code and task sizes are read from it
exclude = ["tests/*"]            # build files to skip

[[entry]]
name = "sensor_task"             # or "file.c:name" when a static name is not unique
budget = "image"                 # the size this build gives the task, plus what the RTOS saves there

[[entry]]
name = "main"
budget = 2048                    # or a number of bytes
overhead = 36                    # added to the total, such as an exception frame
fpu_overhead = 72                # added only if the code uses the FPU

[assume.dispatch]
calls = ["on_rx", "on_tx_*"]     # everything its function pointers can reach; [] for nothing
[assume.walk_tree]
recursion = 8                    # most times it can be on the stack at once
[assume.vendor_blob]
stack = 120                      # total for the function and everything it calls
[assume.format]
frame = 128                      # its own frame only; "measured" accepts what the machine code shows

[policy]
fail_on = ["budget"]             # any of "budget", "growth", "unknown"; [] never fails
growth_bytes = 0                 # growth tolerated by "growth"
```

Names accept `*`. An entry point that disappears always fails. Exit codes: 0 fine, 1 policy violated, 2 unusable
input. The files in [`examples/`](examples) are for real projects.

## Build notes

- **CMake**: `add_compile_options(-fstack-usage -fcallgraph-info=su)`.
- **Zephyr**: `CONFIG_STACK_USAGE=y` and `CONFIG_CALLGRAPH_INFO=y`.
- **LTO**: pass both flags when linking too. With GCC 10 also add `-save-temps`.
- **Several programs in one build directory**: name the image in `libraries`.

## Limits

- Interrupts are separate entry points. Their nesting is not added to the interrupted code's stack.
- Every path in the call graph counts, including ones that cannot happen at run time. Read a total as a worst case,
  not as a measurement.
- Task sizes and callbacks are proven for normal programs. Code that changes itself, computes a function's address from
  another one's, or replaces the kernel's create functions with ones that treat their arguments differently can mislead it.
- A task that is created a second time through a pointer in RAM is judged by the call that can be read, unless both calls
  share a name or a control block.
- Tasks created from an array in a loop, and the idle and timer tasks with static allocation, get no size from the image.
- A `switch` compiled to a jump table is occasionally reported as a function pointer (Cortex-M0 mostly).
- A jump table written by hand in inline assembly can look like a `switch` and go unreported.
- With LTO, functions that share a name in the linked image cannot be checked for assembly.
- Thumb code from GCC only; no Clang, armcc or IAR.

## Related tools

[puncover](https://github.com/HBehrens/puncover) browses the size and stack use of one build,
[stackbound](https://github.com/andrealo20/stackbound) bounds stack use including nested interrupts, and
[stackgauge](https://github.com/brandon-arrendondo/stackgauge) reports it per function. If you want to study one build,
start there. stackdiff is for reviewing changes: what grew, why, and what became unknown.

## Development

```sh
python -m unittest discover -s tests       # hand-computed cases
python tests/fuzz.py 200                   # random programs, measured in QEMU
python tests/callbacks_check.py 20         # callback targets, traced in QEMU
python tests/tasks_check.py 20             # task stack sizes behind random wrappers
```

[RESULTS.md](RESULTS.md) describes the checks that need other projects' sources. `tools/history.py` replays a
project's history.

## License

MIT
