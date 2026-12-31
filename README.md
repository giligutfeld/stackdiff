# stackdiff

Shows how a change affects worst-case stack usage on Cortex-M, and which call chain is responsible.
It compares two GCC builds and writes Markdown and JSON. No runtime dependencies; needs Python 3.11+.

## A real example

littlefs commit [`0406442`](https://github.com/littlefs-project/littlefs/commit/0406442253dcb6b813e6ff9a1659bd418fd0fe96)
gave files a single read/write position. Reading a file now flushes pending writes first, so
`lfs_file_read` can reach the whole write path. Its own frame did not change, but its worst case more than tripled
(Cortex-M4, `-Os`, GCC 13.2.1; excerpt):

| Entry point | Base | Head | Change | Budget | |
|---|--:|--:|--:|--:|---|
| `lfs_file_write` | 448 + ? | 440 + ? | -8 | 1024 | 🔽 shrank |
| `lfs_file_read` | 168 + ? | 552 + ? | +384 | — | 🔺 grew |

- +160: `lfs_deorphan` joined the deepest chain (160 bytes)
- +88: `lfs_dir_fetch` joined the deepest chain (88 bytes)
- +80: `lfs_file_write` joined the deepest chain (80 bytes)
- +64: `lfs_file_flush` joined the deepest chain (64 bytes)
- …
- ❔ New unknown: **recursion**: `lfs_file_read` (`lfs_file_flush → lfs_file_read → lfs_file_sync → lfs_file_write`)

| Deepest known call chain | Bytes | Was |
|---|--:|--:|
| `lfs_file_read` | 48 | 48 |
| `lfs_file_flush` | 64 | — |
| `lfs_file_write` | 80 | — |
| `lfs_alloc` | 16 | — |
| `lfs_deorphan` | 160 | — |
| `lfs_dir_next` | 32 | — |
| `lfs_dir_fetch` | 88 | — |
| `lfs_bd_read` | 40 | 40 |
| `lfs_bd_flush` | 24 | 24 |

`+ ?` marks code whose stack use is not known, here mostly the block device callbacks and libc;
see [What `+ ?` means](#what---means). This is an old commit, not a report about current littlefs.

## Use

Build both versions with GCC 10 or newer and keep the object files next to the compiler's output:

```sh
arm-none-eabi-gcc ... -fstack-usage -fcallgraph-info=su -c file.c
```

```sh
pip install git+https://github.com/giligutfeld/stackdiff@v0.1.0   # "stackdiff" on PyPI is another project
stackdiff roots build                          # list candidate entry points
stackdiff report build -c stackdiff.toml       # one build
stackdiff diff base head -c stackdiff.toml --markdown report.md --json report.json
```

Exit codes: 0 fine, 1 policy violated, 2 unusable input.

## Configuration

```toml
exclude = ["tests/*"]    # build files to skip

[[entry]]
name = "main"            # or "file.c:name", "dir/file.c:name" when a static name is not unique
budget = 2048

[[entry]]
name = "UART_IRQHandler"
budget = 512
overhead = 32            # exception frame: 32 bytes, 104 with FPU state; add 4 for alignment

[assume."dispatch"]
calls = ["on_rx", "on_tx"]   # possible targets of its function pointers
[assume."walk_tree"]
recursion = 8                # most times it can be on the stack at once
[assume."memcpy"]
stack = 20                   # total for the function and everything it calls
[assume."format"]
frame = 128                  # own frame only (alloca, VLA, inline assembly)

[policy]
fail_on = ["budget"]     # any of "budget", "growth", "unknown"
growth_bytes = 0         # growth tolerated by "growth"
```

An entry point that disappears always fails.

## What `+ ?` means

The number covers the code whose stack use is known. `+ ?` says that something reachable is not known, so
being under budget is **not proven**. Each unknown is listed with the path that reaches it:

| Unknown | Resolve with |
|---|---|
| recursion | `recursion` |
| function pointer | `calls` |
| dynamic allocation | `frame` |
| assembly | `stack` or `frame` |
| no stack data (libraries) | `stack`; `frame` alone leaves its callees unknown |
| ambiguous or unverified | keep the `.o` files; for LTO, the linked ELF |

Assumptions are trusted, not checked. `stackdiff library BUILD LIB.a...` suggests values for library
functions, estimated from their machine code. It does not detect pushes inside loops, so review them.

GCC reports inline and naked assembly as 0 bytes. stackdiff finds it by comparing the instructions that move
SP with the frame GCC declared, which is why it needs the object files.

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
      - run: sudo apt-get update && sudo apt-get install -y gcc-arm-none-eabi
      - run: make -C base && make -C head     # with the two flags above
      - uses: giligutfeld/stackdiff@v0.1.0
        with:
          base: base/build
          head: head/build
          config: head/stackdiff.toml
```

It keeps one comment per pull request up to date and also writes the job summary. Pull requests from forks have
a read-only token, so they only get the summary. Build both sides with the same compiler.

## Limits

- Interrupts are separate entry points. Nesting is not added to the interrupted code's stack.
- `interrupt` functions round SP down on entry; 4 bytes are added for that on top of GCC's figure.
- A `switch` compiled to a jump table is occasionally reported as a function pointer (Cortex-M0 mostly).
- A jump table written by hand in inline assembly can look like a `switch` and go unreported.
- Every path in the call graph counts, including ones that cannot happen at run time.
- Thumb code from GCC only. Callback targets are never guessed.
- With LTO, functions sharing a name in the linked image cannot be checked for assembly.

## Validation

- `python -m unittest discover -s tests`: hand-computed cases.
- `python tests/fuzz.py 200`: random programs run in QEMU; measured stack must never exceed the prediction.
- `python tests/library_check.py`: library estimates against measured use.
- `tools/history.py`: replays a project's history; configurations are in `examples/`.

## License

MIT
