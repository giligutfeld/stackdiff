# Results

Everything here was run with stackdiff 0.2.0 on GCC 13.2.1 and QEMU 8.2.2 unless stated otherwise. Physical boards were
not used.

- **Complete** means that stackdiff reported no unknown, so its number claims to be the worst case.
- **Wrong** means complete, but the code used more in QEMU. This is the error that matters most.
- A prediction may be higher than what was used: the test may not take the deepest path. The ratio is shown where it
  could be measured.

## Accuracy

### Random programs

| Check | Programs or cases | Complete | Wrong |
|---|--:|--:|--:|
| `tests/fuzz.py 400 5000`: stack use of random call graphs, structs, tail calls, assembly, recursion | 400 programs | 400 ¹ | 0 |
| `tests/callbacks_check.py 150 9000`: targets of function pointers, 4 cores × 7 optimisation levels | 4,200 builds | 773 | 0 |
| `tests/tasks_check.py 150 1000`: task stack sizes behind random wrappers | 15,456 sizes | 12,585 | 0 |
| `tests/library_check.py`: newlib and newlib-nano functions | 695 measurements | 672 | 0 |

¹ 225 of them after answering an unknown, as a user would, for example with the depth of a recursion.

- Callbacks: QEMU logs the registers at every call through a pointer. In the 4,200 builds, 18,128 functions make
  such calls. stackdiff proved the targets of 8,799; no call went anywhere else. In 8,406 of them every proven target
  was really called, so the sets are also tight. The other 9,329 were reported as unknown.
- To see whether this check can fail, parts of the analysis were disabled on purpose. Each time it reported errors:
  reading writable memory as if it were constant (100 errors in 25 programs), assuming that all callers are known (6), and
  ignoring that a stack address was passed on (44).
- Task sizes: here "complete" means that a size was found and "wrong" that it differs from the source. In 2,160
  cases only the running program knows the size or the task, and all of them were left open. The other 711 were not found,
  678 of them in LTO builds.

### Open-source code in QEMU

`tests/real_code.py` runs 19 projects (cJSON, CMSIS-DSP, coreJSON, FatFs, heatshrink, jsmn, KISS FFT, littlefs, Lua,
lwrb, LZ4, micro-ecc, minmea, Monocypher, printf, qrcodegen, TinyCrypt, tinyexpr and zlib) through 127 entry points
and finds the stack each one needs, to 8 bytes.

| Core and level | Measured | Complete | Wrong | Exact | Predicted / needed, median | 90th percentile |
|---|--:|--:|--:|--:|--:|--:|
| Cortex-M33, FPU, `-Os` | 127 | 120 | 0 | 53 | 1.02 | 2.00 |
| Cortex-M33, FPU, `-O2` | 127 | 120 | 0 | 56 | 1.02 | 2.12 |
| Cortex-M33, FPU, `-O3` | 127 | 108 | 0 | 54 | 1.00 | 2.20 |
| Cortex-M4F, `-O2` | 127 | 120 | 0 | 56 | 1.02 | 2.12 |
| Cortex-M3, `-Os` | 127 | 120 | 0 | 56 | 1.02 | 2.00 |
| Cortex-M0, `-Os` | 127 | 120 | 0 | 48 | 1.05 | 1.86 |
| Cortex-M0, `-O2` | 127 | 120 | 0 | 48 | 1.06 | 1.83 |
| Cortex-M33, FPU, `-Os -flto` | 127 | 98 | 0 | 52 | 1.00 | 1.99 |
| **All** | **1,016** | **926** | **0** | **423** | | |

"Exact" means equal at the resolution of the measurement. Recursion depths and callback targets are answered by hand in
`tests/real/*.toml`. The highest predictions are almost 7 times what the test needed. They come from those answers: a quicksort
that is allowed 64 levels, or an expression parser that may call any of 40 functions.

### FreeRTOS tasks

`tests/freertos_check.py` runs the same code as FreeRTOS tasks and interrupts them at random points, so the kernel saves
registers at every depth. The size of each task and its use are predicted from the image alone and compared with the
high-water mark.

| Port | Tasks | Size found | Complete | Wrong | Predicted / used, median | 90th percentile |
|---|--:|--:|--:|--:|--:|--:|
| Cortex-M3 | 254 | 254 | 240 | 0 | 1.08 | 1.78 |
| Cortex-M4F | 254 | 254 | 240 | 0 | 1.06 | 2.07 |
| Cortex-M33 | 254 | 254 | 240 | 0 | 1.09 | 1.86 |
| Cortex-M33 with FPU | 254 | 254 | 240 | 0 | 1.09 | 2.03 |

Both `-Os` and `-O2`. The median difference is 28 bytes, the smallest 0.

### Zephyr threads

13 Zephyr 4.5.99 applications (`qemu_cortex_m3`: philosophers, synchronization, shell, logging, zbus, state machine,
work queues, CMSIS-RTOS and others), compared with Zephyr's own `CONFIG_THREAD_ANALYZER`.

| Threads | Complete | Wrong | Predicted / used, median | Median difference |
|--:|--:|--:|--:|--:|
| 84 | 47 | 0 | 1.10 | 36 bytes |

This uses the answers for the kernel's callbacks in [`examples/zephyr.toml`](examples/zephyr.toml). 37 threads still have
an unknown; one of them used more than the part that was known, because of a recursive function.

### Compilers

The unit tests, 100 random programs, the library check and the real code at `-Os` on a Cortex-M33, with the xPack builds of
GCC:

| GCC | Unit tests | Random programs wrong | Real code measured | Complete | Wrong | Exact |
|---|---|--:|--:|--:|--:|--:|
| 10.3.1 | pass | 0 | 127 | 118 | 0 | 53 |
| 12.3.1 | pass | 0 | 127 | 117 | 0 | 53 |
| 14.2.1 | pass | 0 | 127 | 117 | 0 | 53 |
| 15.2.1 | pass | 0 | 116 ² | 106 | 0 | 45 |

² Without CMSIS-DSP: this compiler crashed on one of its files.

GCC's two outputs agree with each other: 29,939 frames in `.ci` files are the same as in the `.su` files.

## Without any configuration

`stackdiff report` and a comparison of each build with itself ran on 58 builds: Crazyflie, Betaflight, MicroPython,
3 TinyUSB boards, 15 Zephyr applications and 37 libraries. No crash, and no build differed from itself.

| Firmware | Entry points | Complete | Task sizes found | Time |
|---|--:|--:|--:|--:|
| Crazyflie (FreeRTOS, 561 source files) | 81 | 40 | 41 of 43 | 5 s |
| Betaflight STM32F405 (no RTOS) | 57 | 12 | — | 8 s |
| TinyUSB `cdc_msc_freertos`, STM32F407 | 15 | 7 | 6 of 6 | 2 s |
| MicroPython, QEMU port | 11 | 1 | — | 2 s |
| Zephyr shell | 16 | 2 | 6 of 6 | 1 s |

**The third column is the main limitation.** In real firmware most entry points reach a callback that is stored in RAM,
recursion or assembly. The change between two builds is still shown, and new unknowns are reported, but a total with
`+ ?` proves nothing about the budget. Few callbacks in libraries can be proven: of the 136 to 163 functions with such calls
in the 19 projects above, 7 at `-O0`, 13 at `-Os` and 25 at `-O2`. Drivers in constant tables do better: proven callbacks
doubled the number of complete Crazyflie tasks from 7 to 14 of 43.

With the hand-written answers in [`examples/crazyflie.toml`](examples/crazyflie.toml), 11 of its 23 tasks are complete. One of
them, `pmTask`, has a worst case of 664 bytes on a stack of 600. This is a bound from the call graph; nobody has shown
that it overflows.

## Histories

`tools/history.py` builds every commit that touches the sources and compares it with the one before it.

| Project | Commits compared | Grew | New unknowns | Largest growth in bytes |
|---|--:|--:|--:|---|
| littlefs | 199 | 35 | 20 | `lfs_file_read` 168 → 552 |
| LZ4 | 249 | 22 | 4 | `LZ4_compress_destSize_extState` 120 → 16,600 |
| Monocypher | 148 | 13 | 9 | `crypto_x25519_inverse` 768 → 1,376 |
| printf (eyalroz) | 142 | 11 | 2 | `printf_` 432 → 520 |
| tinyexpr | 68 | 11 | 11 | `te_interp` 320 → 400 |
| cJSON | 199 | 10 | 19 | `cJSON_PrintBuffered` 144 → 208 |
| coreMQTT | 102 | 10 | 8 | `MQTT_ProcessLoop` 224 → 376 |
| CANopenNode | 84 | 9 | 0 | `CO_process_TPDO` 104 → 132 |
| Crazyflie ³ | 119 | 9 | 5 | `crtpCommanderHighLevelTask` 816 → 1,072 |
| Lua | 119 | 7 | 6 | `luaL_loadstring` 736 → 1,448 |
| SPIFFS | 148 | 6 | 10 | `spiffs_obj_lu_find_free_obj_id_bitmap_v` 8 → 136 |
| coreJSON | 42 | 5 | 1 | `JSON_SearchT` 320 → 368 |
| micro-ecc | 149 | 5 | 7 | `uECC_decompress` 116 → 548 |
| lwrb | 81 | 4 | 5 | `lwrb_read` 32 → 56 |
| miniz | 148 | 4 | 0 | `mz_uncompress` 408 → 448 |
| heatshrink | 47 | 3 | 1 | `heatshrink_encoder_poll` 608 → 616 |
| nanopb | 149 | 3 | 3 | `pb_encode_submessage` 288 → 640 |
| FreeRTOS kernel | 199 | 1 | 0 | `xTaskGenericNotifyWait` 88 → 96 |
| lwIP | 119 | 1 | 0 | `ip4_input` 464 → 504 |
| minmea | 51 | 1 | 9 | `minmea_sentence_id` 80 → 88 |
| zlib | 149 | 1 | 2 | `inflateSync` 52 → 56 |
| ThreadX | 37 | 0 | 0 | — |
| **All** | **2,748** | **171** | **122** | |

³ Run with a version from shortly before 0.2.0. Its largest growth is pull request 1377, the example in the README.

"Grew" counts commits where at least one entry point needs more stack than before, on a Cortex-M4 at `-Os`. That is 1 commit in
16, so most pull requests get a quiet report. Where an entry point grew, the median is 16 bytes. "New unknowns" includes those of
entry points that are new. 70 other commits could not be built with today's compiler, and 62 are older than the
functions that were followed. The analysis failed on none.

Most entry points here are library functions with a `+ ?`, so these are changes of the known part. Three examples:

- **LZ4** [`364d0b1`](https://github.com/lz4/lz4/commit/364d0b183) guards against pointers that wrap around on 32-bit targets. The
  new helper has a 16 KB local, so `LZ4_compress_destSize_extState`, whose purpose is that the caller supplies this memory,
  can now need 16.6 KB of stack. The path only runs if the input ends near the top of the address space.
- **micro-ecc** [`4889c46`](https://github.com/kmackay/micro-ecc/commit/4889c463c), "Reduce code size", makes `uECC_decompress` need
  548 bytes instead of 116.
- **nanopb** [`afd19b7`](https://github.com/nanopb/nanopb/commit/afd19b7e9), the merge of the 1.0 development version, more than
  doubles `pb_encode_submessage` and adds a recursion.

## Reproduce

```sh
python -m unittest discover -s tests
python tests/fuzz.py 400 5000
python tests/callbacks_check.py 150 9000
python tests/callbacks_check.py --real SOURCES -Os
python tests/tasks_check.py 150 1000
python tests/library_check.py
python tests/real_code.py SOURCES -v -O2 -mcpu=cortex-m3
python tests/freertos_check.py FREERTOS_KERNEL SOURCES -O2
python tools/history.py REPO -c stackdiff.toml -n 200 --build 'COMMAND using $SRC' --path src
```

`SOURCES` is an empty directory at first; the projects are cloned into it at fixed commits. The random checks take a number of
programs and a seed.
