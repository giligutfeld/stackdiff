"""Checks the task stack sizes that 'stackdiff init' reads from machine code.

Generates programs that create RTOS tasks in many ways, builds them with many
compiler settings and compares what is found with the sizes in the source.

    python tests/tasks_check.py [PROGRAMS] [SEED]
"""

import random
import subprocess
import sys
import tempfile
from collections import Counter
from itertools import product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from stackdiff.elf import parse_object  # noqa: E402

CPUS = ("-mcpu=cortex-m0", "-mcpu=cortex-m3", "-mcpu=cortex-m4 -mfpu=fpv4-sp-d16 -mfloat-abi=hard", "-mcpu=cortex-m33")
MEMORIES = (0x08000000, 0x20000000), (0, 0x20000000), (0, 0x00100000)  # code and data: low addresses look like sizes
LEVELS = ("-O0", "-Og", "-Os", "-O2", "-O3", "-Os -flto")

HEADER = """
typedef unsigned u32; typedef unsigned short u16; typedef void (*fn)(void *);
typedef struct { const char *name; u32 bits; void *cb; u32 cb_size; void *mem; u32 size; int prio; u32 a, b; } attr_t;
struct static_thread { void *thread, *stack; u32 size; fn entry; void *p1, *p2, *p3; int prio; u32 options; const char *name; };
int xTaskCreate(fn, const char *, u16, void *, u32, void **);
void *xTaskCreateStatic(fn, const char *, u32, void *, u32, u32 *, void *);
void *osThreadNew(fn, void *, const attr_t *);
u32 _tx_thread_create(void *, const char *, void (*)(u32), u32, void *, u32, u32, u32, u32, u32);
void *z_impl_k_thread_create(void *, void *, u32, fn, void *, void *, void *, int, u32, long long);
typedef struct { char *name; fn entry; int prio; u32 instances, words; u32 *stack; void *tcb; } def_t;
void *osThreadCreate(const def_t *, void *);
int start_bytes(const char *, u32, int, fn, void *);
int start_app(fn, u32);
extern volatile u32 sink; u32 work(u32); extern void *handle;
"""
# Each creator uses everything it is given, as a real one does.
KERNEL = HEADER + """
volatile u32 sink; void *handle;
#define N __attribute__((noinline))
void *memset(void *, int, u32);
N u32 work(u32 x) { return sink += x; }
N void *pvPortMalloc(u32 size) { sink = size; return (void *)sink; }
N int xTaskCreate(fn f, const char *n, u16 d, void *p, u32 q, void **h)
{ sink = (u32)f; sink = *n; pvPortMalloc(d * sizeof(u32)); sink = (u32)p * 4; sink = q * 4; if (h) *h = (void *)sink; work(d); return sink; }
N void *xTaskCreateStatic(fn f, const char *n, u32 d, void *p, u32 q, u32 *s, void *t)
{ for (u32 i = 0; i < d; i++) s[i] = 0xa5a5a5a5; sink = (u32)f; sink = *n; sink = (u32)p; sink = q; work(d); return t; }
N void *osThreadNew(fn f, void *p, const attr_t *a)
{ sink = (u32)f; sink = (u32)p; if (a) { sink = a->prio; if (a->mem && a->cb) sink = a->cb_size; sink = a->size; } work(1); return (void *)sink; }
N u32 _tx_thread_create(void *t, const char *n, void (*f)(u32), u32 i, void *s, u32 z, u32 p, u32 q, u32 l, u32 a)
{ memset(s, 0xef, z); sink = (u32)t; sink = *n; sink = (u32)f; sink = i; sink = (u32)s; sink = z; sink = p; sink = q; sink = l; sink = a; return work(z); }
N void *z_impl_k_thread_create(void *t, void *s, u32 z, fn f, void *a, void *b, void *c, int p, u32 o, long long d)
{ sink = (u32)s; sink = z; sink = (u32)f; sink = (u32)a; sink = (u32)b; sink = (u32)c; sink = p; sink = o; sink = d; work(z); return t; }
/* What projects put around them; stackdiff knows none of these. The first is what STM32CubeMX used for years. */
N void *osThreadCreate(const def_t *t, void *p)
{ void *h = 0; if (t->stack && t->tcb) return xTaskCreateStatic(t->entry, t->name, t->words, p, t->prio + 3, t->stack, t->tcb);
  if (xTaskCreate(t->entry, t->name, t->words, p, t->prio + 3, &h) != 1) return 0; return h; }
N int start_bytes(const char *n, u32 bytes, int q, fn f, void *p)
{ void *h; if (!f) return -1; int r = xTaskCreate(f, n, bytes / sizeof(u32), p, q, &h); work(bytes); return r; }
N int start_app(fn f, u32 bytes) { if (work(3) == 9) return 1; return start_bytes("app", bytes, 5, f, 0) + work(4); }
"""
APIS = ("xTaskCreate", "xTaskCreateStatic", "osThreadNew", "tx", "k", "K_THREAD_DEFINE", "osThreadCreate", "start_bytes", "start_app")


def program(rng: random.Random) -> tuple[str, dict[str, int | None]]:
    """A program and the smallest stack of each task, None when one of them is not a constant."""
    parts, calls, sizes = [HEADER], [], {}
    common = 4 * rng.randrange(64, 1024)
    for number in range(rng.randrange(1, 9)):
        name, api = f"task_{number}", rng.choice(APIS)
        size = common if rng.random() < 0.3 else 8 * rng.randrange(32, 2048)
        sizes[name] = size
        entry = name
        prio, params = rng.randrange(1, 32), rng.choice(("0", f"&buffer_{number}", str(rng.randrange(1, 99)), str(4 * rng.randrange(64, 1024))))
        parts.append(f"static {'u32' if api == 'tx' else 'void *'} seen_{number}; static u32 buffer_{number}[{size // 4}], block_{number}[40];\n"
                     f"void {name}({'u32' if api == 'tx' else 'void *'} p) {{ seen_{number} = p; for (;;) work({number}); }}")
        if api == "K_THREAD_DEFINE":
            parts.append(f'__attribute__((used)) const struct static_thread _k_thread_data_{name} = '
                         f'{{block_{number}, buffer_{number}, {size}, {name}, 0, 0, 0, {prio}, 0, "{name}"}};')
            continue
        handle, slices = rng.choice(("0", "&handle")), rng.choice((0, 4, 1000, 4 * rng.randrange(64, 1024)))
        # Only the running program knows which task this creates, so no size may be given to it or to another one.
        if api != "osThreadCreate" and rng.random() < 0.1:
            entry = f"hook_{number}"
            parts.append(f"{'void (*volatile ' + entry + ')(u32)' if api == 'tx' else 'volatile fn ' + entry} = {name};")
            sizes[name] = None
        local = ""
        if api in ("osThreadNew", "osThreadCreate"):
            stack = rng.choice(("0, 0", f"buffer_{number}, block_{number}"))
            define = f'{rng.choice(("static ", ""))}const ' + (
                f'attr_t attr_{number} = {{.name = "{name}", .size = {size}, .prio = {prio}}};' if api == "osThreadNew" else
                f'def_t attr_{number} = {{"{name}", {name}, {prio}, 0, {size // 4}, {stack}}};')
            if rng.random() < 0.5:
                local = define + " "
            else:
                parts.append(define)
        create = {
            "xTaskCreate": f'xTaskCreate({entry}, "{name}", {size // 4}, (void *){params}, {prio}, {handle});',
            "xTaskCreateStatic": f'sink = (u32)xTaskCreateStatic({entry}, "{name}", {size // 4}, (void *){params}, {prio}, '
                                 f'buffer_{number}, block_{number});',
            "osThreadNew": f"osThreadNew({entry}, (void *){params}, &attr_{number});",
            "osThreadCreate": f"osThreadCreate(&attr_{number}, (void *){params});",
            "start_bytes": f'start_bytes("{name}", {size}, {prio}, {entry}, (void *){params});',
            "start_app": f"start_app({entry}, {size});",
            "tx": f'_tx_thread_create(block_{number}, "{name}", {entry}, {number}, buffer_{number}, {size}, {prio}, {prio}, {slices}, 1);',
            "k": f"z_impl_k_thread_create(block_{number}, buffer_{number}, {size}, {entry}, (void *){params}, 0, 0, {prio}, 0, {prio});",
        }[api]
        calls.append(f"{{ {local}{create} }}" if local else create)
        # Some tasks are created again elsewhere, with another size or one that only the running program knows.
        if not api.startswith("os") and rng.random() < 0.25:
            other = 8 * rng.randrange(32, 2048)
            unit = 4 if api.startswith("x") else 1
            known = rng.random() < 0.5
            before, _, after = create.partition(f", {size // unit}")
            calls.append(f"{before}, {other // unit if known else 'work(8)'}{after}")
            sizes[name] = min(size, other) if known and entry == name else None
    body = []
    while calls and rng.random() < 0.5:  # tasks to choose from: compilers let their calls share an end
        count = rng.randrange(2, 7)
        chosen, calls = calls[:count], calls[count:]
        body.append("switch (work(6)) { " + " ".join(f"case {n}: {call} break;" for n, call in enumerate(chosen)) + " }"
                    if rng.random() < 0.5 else " else ".join(f"if (work({n}) > 9) {{ {call} }}" for n, call in enumerate(chosen)))
    for call in calls:
        body.append(rng.choice((
            call, f"if (work({rng.randrange(99)}) > 3) {{ {call} }}", f"if (!work(1)) return 1;\n  {call}",
            f"switch (work(2)) {{ case 1: work(4); break; case 2: work(5); case 3: work(9); break; case 4: work(7); break; default: {call} }}",
            f"for (u32 i = 0; i < 3; i++) if (sink == i) {{ {call} }}")))
        if rng.random() < 0.3:
            body.append(f"work({common});")
    return "\n".join(parts) + "\nint main(void) {\n  " + "\n  ".join(body) + "\n  for (;;) work(0);\n}\n", sizes


def main() -> int:
    programs = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    counts: Counter = Counter()
    with tempfile.TemporaryDirectory() as folder:
        source, kernel, image = Path(folder, "app.c"), Path(folder, "kernel.c"), Path(folder, "app.elf")
        kernel.write_text(KERNEL)
        for number in range(seed, seed + programs):
            text, sizes = program(random.Random(number))
            source.write_text(text)
            for case, (cpu, level) in enumerate(product(CPUS, LEVELS), number):
                code, data = MEMORIES[case % len(MEMORIES)]
                command = (f"arm-none-eabi-gcc -mthumb {cpu} {level} -w -ffunction-sections -fdata-sections -nostdlib -Wl,-e,main "
                           f"-Wl,-Ttext={code:#x} -Wl,-Tdata={data:#x} {source} {kernel} -lc -lgcc -o {image}")
                subprocess.run(command.split(), check=True, capture_output=True, text=True)
                found = parse_object(image.read_bytes(), split_names=True).tasks
                for name, size in sizes.items():
                    task = found.get(name)
                    given = task and task.size
                    result = "WRONG" if given and given != size else "right" if given else "unknown" if size is None else "not found"
                    counts[level, result] += 1
                    if result == "WRONG":
                        print(f"seed {number} {cpu} {level}: {name} is {size}, found {task}")
    for level in LEVELS:
        print(f"{level:10}" + "".join(f"  {result} {counts[level, result]:5}" for result in ("right", "unknown", "not found", "WRONG")))
    return int(any(result == "WRONG" for _, result in counts))


if __name__ == "__main__":
    sys.exit(main())
