"""Hand-computed cases. Frames are written in the .ci text, so no compiler is needed,
except for ObjectTests, which are skipped without arm-none-eabi-gcc."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from stackdiff import StackDiffError  # noqa: E402
from stackdiff.analyze import Analysis  # noqa: E402
from stackdiff.build import load_build  # noqa: E402
from stackdiff.ci import parse_ci  # noqa: E402
from stackdiff.cli import main  # noqa: E402
from stackdiff.config import parse_config  # noqa: E402
from stackdiff.diff import compare  # noqa: E402
from stackdiff.init import starter  # noqa: E402
from stackdiff.render import as_json, markdown  # noqa: E402

MAIN = '[[entry]]\nname = "main"\n'
LTO = ["-flto"]
if shutil.which("arm-none-eabi-gcc"):
    if subprocess.run(["arm-none-eabi-gcc", "-dumpversion"], capture_output=True, text=True).stdout.startswith("10."):
        LTO.append("-save-temps")  # else it deletes the stack data of the link


def ci(functions: dict[str, object], edges: str, file: str = "a.c") -> str:
    """functions: name -> frame or (frame, qualifier); edges: 'main>f f>g f>*'."""
    lines = [f'graph: {{ title: "{file}"']
    for number, (name, frame) in enumerate(functions.items(), 1):
        size, qualifier = frame if isinstance(frame, tuple) else (frame, "static")
        lines.append(f'node: {{ title: "{name}" label: "{name.split(":")[-1]}\\n{file}:{number}:1\\n'
                     f'{size} bytes ({qualifier})" }}')
    for number, edge in enumerate(edges.split(), 1):
        source, target = edge.split("=>" if "=>" in edge else ">")
        target = "__indirect_call" if target == "*" else target
        lines.append(f'edge: {{ sourcename: "{source}" targetname: "{target}" label: "{file}:{number}:9" }}')
    return "\n".join([*lines, "}"]) + "\n"


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def build(self, name: str, **files: str) -> Path:
        folder = self.root / name
        folder.mkdir()
        for file, text in files.items():
            (folder / f"{file}.ci").write_text(text)
        return folder

    def entry(self, head: Path, base: Path | None = None, config: str = MAIN):
        return compare(base, head, parse_config(config)).entries[0]

    def kinds(self, depth) -> set[str]:
        return {f.unknown.kind for f in depth.unknowns} - {"unverified"}


class DepthTests(Case):
    def test_deepest_chain_wins_over_largest_frame(self):
        head = self.build("h", a=ci({"main": 16, "big": 200, "mid": 100, "leaf": 120},
                                    "main>big main>mid mid>leaf"))
        depth = self.entry(head).head
        self.assertEqual(depth.bytes, 16 + 100 + 120)
        self.assertEqual([s.label for s in depth.chain], ["main", "mid", "leaf"])
        self.assertEqual(self.kinds(depth), set())

    def test_same_named_statics_stay_apart(self):
        head = self.build("h", a=ci({"main": 8, "a.c:helper": 40}, "main>a.c:helper main>other"),
                          b=ci({"other": 0, "b.c:helper": 80}, "other>b.c:helper", "b.c"))
        self.assertEqual(self.entry(head).head.bytes, 88)

    def test_interrupt_overhead_is_added(self):
        head = self.build("h", a=ci({"main": 8}, ""))
        self.assertEqual(self.entry(head, config=MAIN + "overhead = 104\n").head.bytes, 112)

    def test_without_object_files_assembly_is_unverified(self):
        head = self.build("h", a=ci({"main": 8}, ""))
        self.assertEqual([f.unknown.kind for f in self.entry(head).head.unknowns], ["unverified"])

    def test_weak_or_static_is_ambiguous_without_objects(self):
        head = self.build("h", a=ci({"main": 8, "a.c:hook": 4}, "main>a.c:hook"),
                          b=ci({"hook": 60}, "", "b.c"))
        depth = self.entry(head).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (68, {"ambiguous"}))


class UnknownTests(Case):
    def test_each_kind_is_reported_and_can_be_resolved(self):
        cases = {
            "recursion": (ci({"main": 8, "f": 24, "g": 8}, "main>f f>g g>f"), "recursion = 3", 8 + 3 * 32),
            "indirect": (ci({"main": 8, "f": 24, "g": 100}, "main>f f>*"), 'calls = ["g"]', 132),
            "dynamic": (ci({"main": 8, "f": (24, "dynamic")}, "main>f"), "frame = 88", 96),
            "external": (ci({"main": 8}, "main>f"), "stack = 50", 58),
        }
        for kind, (text, fact, expected) in cases.items():
            with self.subTest(kind):
                head = self.build(kind, a=text)
                self.assertEqual(self.kinds(self.entry(head).head), {kind})
                known = self.entry(head, config=MAIN + f"[assume.f]\n{fact}\n").head
                self.assertEqual((known.bytes, self.kinds(known)), (expected, set()))

    def test_bounded_dynamic_frame_is_known(self):
        head = self.build("h", a=ci({"main": (64, "dynamic,bounded")}, ""))
        self.assertEqual(self.kinds(self.entry(head).head), set())

    def test_recursive_group_counts_each_function_once(self):
        head = self.build("h", a=ci({"main": 8, "f": 24, "g": 16, "leaf": 100}, "main>f f>g g>f f>leaf g>leaf"))
        self.assertEqual(self.entry(head).head.bytes, 8 + 24 + 16 + 100)

    def test_recursion_limit_does_not_cover_other_cycles(self):
        head = self.build("h", a=ci({"main": 8, "f": 8, "g": 8, "h": 8}, "main>f f>g g>f g>h h>g"))
        self.assertEqual(self.kinds(self.entry(head, config=MAIN + "[assume.f]\nrecursion = 1\n").head), {"recursion"})
        config = MAIN + "[assume.f]\nrecursion = 1\n[assume.h]\nrecursion = 5\n"
        self.assertEqual(self.kinds(self.entry(head, config=config).head), set())

    def test_recursion_entered_beside_the_limited_function(self):
        head = self.build("h", a=ci({"main": 8, "f": 100, "g": 10}, "main>g g>f f>g"))
        self.assertEqual(self.entry(head, config=MAIN + "[assume.f]\nrecursion = 1\n").head.bytes, 8 + 10 + 100 + 10)

    def test_limited_recursion_takes_the_deepest_order_of_calls(self):
        head = self.build("h", a=ci({"main": 8, "f": 10, "g": 20, "h": 50, "leaf": 100},
                                    "main>f f>g g>f f>h h>f g>leaf"))
        depth = self.entry(head, config=MAIN + "[assume.f]\nrecursion = 2\n").head
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 10 + 50 + 10 + 20 + 100, set()))
        self.assertEqual([(s.label, s.bytes) for s in depth.chain],
                         [("main", 8), ("f", 2 * 10), ("h", 50), ("g", 20), ("leaf", 100)])

    def test_frame_of_a_missing_function_does_not_cover_its_callees(self):
        depth = self.entry(self.build("h", a=ci({"main": 8}, "main>f")), config=MAIN + "[assume.f]\nframe = 8\n").head
        self.assertEqual((depth.bytes, self.kinds(depth)), (16, {"external"}))

    def test_pattern_covers_every_match_but_a_name_wins(self):
        head = self.build("h", a=ci({"main": 8, "spi_a": 16, "spi_b": 16, "spi_c": 60, "cb_x": 40, "cb_y": 80},
                                    "main>spi_a main>spi_b main>spi_c spi_a>* spi_b>*"))
        config = '[[entry]]\nname = "%s"\n[assume."spi_*"]\ncalls = ["cb_*"]\n[assume.spi_b]\ncalls = ["cb_x"]\n'
        for name, expected in ("spi_a", 96), ("spi_b", 56), ("spi_c", 60):
            with self.subTest(name):
                depth = self.entry(head, config=config % name).head
                self.assertEqual((depth.bytes, self.kinds(depth)), (expected, set()))

    def test_failed_assertion_on_the_deepest_chain_warns_until_left_out(self):
        head = self.build("h", a=ci({"main": 8, "work": 40, "__assert_func": 200}, "main>work main>__assert_func"))
        self.assertTrue(any("assertion" in w for w in compare(None, head, parse_config(MAIN)).warnings))
        report = compare(None, head, parse_config(MAIN + "[assume.__assert_func]\nstack = 0\n"))
        self.assertEqual(report.entries[0].head.bytes, 48)
        self.assertFalse(any("assertion" in w for w in report.warnings))

    def test_callee_added_by_the_change_is_only_missing_from_head(self):
        base = self.build("b", a=ci({"main": 8, "old": 40}, "main>*"))
        head = self.build("h", a=ci({"main": 8, "old": 40, "new": 90}, "main>*"))
        config = MAIN + '[assume.main]\ncalls = ["old", "new"]\n'
        entry = self.entry(head, base, config)
        self.assertEqual((entry.base.bytes, entry.head.bytes, self.kinds(entry.base), self.kinds(entry.head)), (48, 98, set(), set()))
        entry = self.entry(base, head, config)
        self.assertEqual((entry.head.bytes, self.kinds(entry.head)), (48, {"indirect"}))
        self.assertEqual([f.unknown.kind for f in entry.new_unknowns], ["indirect"])

    def test_callee_missing_from_both_builds_is_not_news(self):
        base = self.build("b", a=ci({"main": 8, "old": 40}, "main>*"))
        entry = self.entry(base, base, MAIN + '[assume.main]\ncalls = ["old", "gone"]\n')
        self.assertEqual((self.kinds(entry.head), entry.new_unknowns, entry.status), ({"indirect"}, [], "unchanged"))

    def test_stale_assumption_warns(self):
        head = self.build("h", a=ci({"main": 8}, ""))
        report = compare(None, head, parse_config(MAIN + "[assume.gone]\nstack = 1\n"))
        self.assertTrue(any("gone" in w for w in report.warnings))


class DiffTests(Case):
    def test_budget_exceeded_before_the_change_says_so(self):
        small, base, head = (self.build(n, a=ci({"main": size}, "")) for n, size in (("s", 40), ("b", 80), ("h", 88)))
        config = MAIN + "budget = 64\n"
        self.assertEqual(self.entry(head, base, config).problems, ["24 bytes over budget; 16 over before this change"])
        self.assertEqual(self.entry(head, small, config).problems, ["24 bytes over budget"])

    def test_causes_explain_the_whole_delta(self):
        base = self.build("b", a=ci({"main": 16, "f": 40, "g": 30}, "main>f main>g"))
        head = self.build("h", a=ci({"main": 24, "f": 40, "g": 30, "new": 64}, "main>f main>g g>new"))
        entry = self.entry(head, base)
        self.assertEqual((entry.delta, entry.status), (62, "grew"))
        self.assertEqual([(c.label, c.delta) for c in entry.causes],
                         [("new", 64), ("g", 30), ("main", 8), ("f", -40)])

    def test_rename_is_not_growth_or_a_new_unknown(self):
        base = self.build("b", a=ci({"main": 16, "old": 40}, "main>old old>*"))
        head = self.build("h", a=ci({"main": 16, "renamed": 40}, "main>renamed renamed>*"))
        entry = self.entry(head, base)
        self.assertEqual((entry.delta, entry.new_unknowns, len(entry.moved_unknowns)), (0, [], 1))
        self.assertEqual([(c.label, c.replaces) for c in entry.causes], [("renamed", "old")])

    def test_additional_pointer_call_is_a_new_unknown(self):
        base = self.build("b", a=ci({"main": 16, "f": 8}, "main>f f>*"))
        head = self.build("h", a=ci({"main": 16, "f": 8, "g": 8}, "main>f f>* main>g g>*"))
        self.assertEqual([f.unknown.function for f in self.entry(head, base).new_unknowns], ["g"])

    def test_second_pointer_call_in_the_same_function_is_new(self):
        base = self.build("b", a=ci({"main": 8}, "main>*"))
        head = self.build("h", a=ci({"main": 8}, "main>* main>*"))
        self.assertEqual(len(self.entry(head, base).new_unknowns), 1)

    def test_unknowns_of_a_new_entry_are_new(self):
        base = self.build("b", a=ci({"other": 8}, ""))
        head = self.build("h", a=ci({"main": 8}, "main>*"))
        self.assertTrue(compare(base, head, parse_config(MAIN + '[policy]\nfail_on = ["unknown"]')).failed)

    def test_statics_in_equally_named_files_are_not_mixed_up(self):
        builds = []
        for name, called in (("b", "first"), ("h", "second")):
            builds.append(self.build(
                name, m=ci({"main": 8}, f"main>{called}", "m.c"),
                one=ci({"first": 0, "a.c:helper": 40}, "first>a.c:helper", "one/a.c"),
                two=ci({"second": 0, "a.c:helper": 80}, "second>a.c:helper", "two/a.c")))
        entry = self.entry(builds[1], builds[0])
        self.assertEqual([(c.label, c.before, c.after) for c in entry.causes if c.delta],
                         [("helper", None, 80), ("helper", 40, None)])
        self.assertEqual(self.entry(builds[1], config='[[entry]]\nname = "two/a.c:helper"').head.bytes, 80)
        with self.assertRaisesRegex(StackDiffError, "one/a.c:helper, two/a.c:helper"):
            self.entry(builds[1], config='[[entry]]\nname = "a.c:helper"')

    def test_specialised_clone_is_the_same_function(self):
        base = self.build("b", a=ci({"main": 8, "a.c:f": 40}, "main>a.c:f"))
        head = self.build("h", a=ci({"main": 8, "a.c:f.constprop.0": 48}, "main>a.c:f.constprop.0"))
        self.assertEqual([(c.before, c.after) for c in self.entry(head, base).causes], [(40, 48)])

    def test_growth_outside_entries_is_mentioned(self):
        base = self.build("b", a=ci({"main": 8, "isr": 8}, ""))
        head = self.build("h", a=ci({"main": 8, "isr": 80}, ""))
        report = compare(base, head, parse_config(MAIN))
        self.assertEqual([c.label for c in report.uncovered], ["isr"])

    def test_policy(self):
        base = self.build("b", a=ci({"main": 90}, ""))
        head = self.build("h", a=ci({"main": 100}, "main>*"))
        for policy, budget, failed in (("", 100, False), ("", 99, True), ('fail_on = ["growth"]', 100, True),
                                       ('fail_on = ["growth"]\ngrowth_bytes = 10', 99, False),
                                       ('fail_on = ["unknown"]', 100, True), ("fail_on = []", 1, False)):
            with self.subTest(policy=policy, budget=budget):
                text = f"{MAIN}budget = {budget}\n[policy]\n{policy}\n"
                self.assertEqual(compare(base, head, parse_config(text)).failed, failed)

    def test_vanished_entry_fails(self):
        base = self.build("b", a=ci({"main": 8}, ""))
        head = self.build("h", a=ci({"other": 8}, ""))
        self.assertTrue(compare(base, head, parse_config(MAIN)).failed)


class InputTests(Case):
    def test_cpp_label_with_quotes(self):
        unit = parse_ci('node: { title: "_Zli2_sPKcj" label: "S operator""_s(const char*, unsigned)'
                        '\\nx.cpp:1:3\\n16 bytes (static)" }\n')
        self.assertEqual(unit.nodes["_Zli2_sPKcj"].frame, 16)
        self.assertEqual(unit.bad_lines, [])

    def test_su_file_fills_in_missing_sizes(self):
        head = self.build("h", a='node: { title: "main" label: "main\\na.c:1:5" }\n')
        (head / "a.su").write_text("a.c:1:5:main\t72\tstatic\n")
        self.assertEqual(self.entry(head).head.bytes, 72)

    def test_config_mistakes_are_rejected(self):
        for text in ("[[entry]]\nbudget = 1", MAIN + "budget = -1", MAIN + "bugdet = 1", MAIN + MAIN,
                     MAIN + "budget = true", "[assume.f]\nrecursion = 0", '[policy]\nfail_on = ["x"]',
                     "[assume.f]\nstack = 1\nframe = 1", "entry = 1", "nonsense"):
            with self.subTest(text), self.assertRaises(StackDiffError):
                parse_config(text)

    def test_ambiguous_entry_lists_choices(self):
        head = self.build("h", a=ci({"a.c:run": 8}, ""), b=ci({"b.c:run": 16}, "", "b.c"))
        with self.assertRaisesRegex(StackDiffError, "a.c:run, b.c:run"):
            self.entry(head, config='[[entry]]\nname = "run"')
        self.assertEqual(self.entry(head, config='[[entry]]\nname = "b.c:run"').head.bytes, 16)

    def test_cli_exit_codes_and_files(self):
        head = self.build("h", a=ci({"main": 100}, ""))
        config, out, data = self.root / "c.toml", self.root / "o.md", self.root / "o.json"
        arguments = ["report", str(head), "-c", str(config), "--markdown", str(out), "--json", str(data)]
        for budget, code in ((100, 0), (99, 1)):
            config.write_text(f"{MAIN}budget = {budget}\n")
            self.assertEqual(main(arguments), code)
        self.assertEqual(json.loads(data.read_text())["entries"][0]["head"]["bytes"], 100)
        self.assertTrue(out.read_text().startswith("<!-- stackdiff -->"))
        (self.root / "empty").mkdir()
        self.assertEqual(main(["report", str(self.root / "empty"), "-c", str(config)]), 2)

    def test_a_failure_is_not_lost_when_the_output_is_closed(self):
        head = self.build("h", a=ci({"main": 100}, ""))
        for budget, code in ((100, 0), (99, 1)):
            (self.root / "stackdiff.toml").write_text(f"{MAIN}budget = {budget}\n")
            reader, writer = os.pipe()
            os.close(reader)
            done = subprocess.run([sys.executable, "-m", "stackdiff", "report", str(head)], cwd=self.root, stdout=writer,
                                  stderr=subprocess.PIPE, text=True,
                                  env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)})
            os.close(writer)
            self.assertEqual((done.returncode, done.stderr), (code, ""))

    def test_init_writes_a_config_that_works_once_answered(self):
        head = self.build("h", a=ci({"main": 8, "SysTick_Handler": 40, "f": 16, "g": 24, "a.c:job": 64},
                                    "main>f f>g g>f g>*"), b=ci({"b.c:job": 32}, "", "b.c"))
        config = self.root / "stackdiff.toml"
        self.assertEqual(main(["init", str(head), "-o", str(config)]), 0)
        text = config.read_text()
        self.assertEqual(main(["init", str(head), "-o", str(config)]), 2)
        self.assertEqual(config.read_text(), text)
        report = compare(None, head, parse_config(text))
        self.assertEqual([e.entry.name for e in report.entries], ["main", "SysTick_Handler", "a.c:job", "b.c:job"])

        for line in ('[assume."g"]', "recursion = ?", 'calls = ["?"]'):
            self.assertIn("# " + line, text)
            text = text.replace("# " + line, line)
        with self.assertRaises(StackDiffError):
            parse_config(text)
        text = text.replace("recursion = ?", "recursion = 1")
        self.assertEqual(self.kinds(compare(None, head, parse_config(text)).entries[0].head), {"indirect"})
        text = text.replace('["?"]', '["b.c:job"]')
        depth = compare(None, head, parse_config(text)).entries[0].head
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 16 + 24 + 32, set()))

    def test_markdown_states_a_shared_cause_once(self):
        names = ["a", "b", "c", "own", *(f"same{i}" for i in range(4))]
        config = "".join(f'[[entry]]\nname = "{n}"\n' for n in names)
        calls = "a>deep b>deep c>deep own>other"
        base = self.build("b", a=ci({**dict.fromkeys(names, 8), "deep": 16, "other": 16}, calls))
        head = self.build("h", a=ci({**dict.fromkeys(names, 8), "deep": 48, "other": 24}, calls))
        text = markdown(compare(base, head, parse_config(config)))
        self.assertEqual(text.count("`deep` 16 → 48 bytes"), 1)
        self.assertIn("### `a`, `b`, `c`\n", text)
        self.assertIn("### `own`\n", text)
        visible = text.split("<details>")[0]
        self.assertIn("| `own` | 24 + ? | 32 + ? | +8 |", visible)
        self.assertNotIn("same0", visible)
        self.assertIn("4 unchanged entry points", text)

    def test_markdown_survives_hostile_names_and_huge_reports(self):
        names = {f"f{i}|`<b>": 10 for i in range(3000)}
        chain = " ".join(f"{a}=>{b}" for a, b in zip(["main", *names], names))
        report = compare(None, self.build("h", a=ci({"main": 8, **names}, chain)), parse_config(MAIN))
        text = markdown(report)
        self.assertLess(len(text), 65536)
        self.assertEqual(text.count("<details>"), text.count("</details>"))
        self.assertNotIn("0|`<b>", text)
        self.assertEqual(as_json(report)["entries"][0]["head"]["bytes"], 30008)


@unittest.skipUnless(shutil.which("arm-none-eabi-gcc"), "needs arm-none-eabi-gcc")
class ObjectTests(Case):
    def test_restoring_a_saved_sp_is_not_an_unknown(self):
        head = self.compile("h", a='void f(void) { __asm__ volatile ("mov r8, sp\\n push {r0-r3}\\n mov sp, r8" ::: "r8"); }'
                            'void g(int x) { __asm__ volatile ("mov r8, sp\\n mov r8, %0\\n mov sp, r8" :: "r" (x) : "r8"); }')
        found = {f.name: {u.detail for u in f.unknowns} for f in load_build(head).functions.values()}
        self.assertNotIn("SP set from a register", found["f"])
        self.assertIn("SP set from a register", found["g"])

    def test_partial_links_are_not_counted_twice(self):
        head = self.compile("h", a="void b(void); void a(void) { b(); } static __attribute__((used)) void s(void) {}",
                            b="void b(void) {}")
        subprocess.run(["arm-none-eabi-ld", "-r", "a.o", "b.o", "-o", "built-in.o"], cwd=head, check=True)
        build = load_build(head)
        self.assertEqual((sorted(f.name for f in build.functions.values()), build.warnings), (["a", "b", "s"], []))

    def test_programs_cmake_compiles_to_probe_the_compiler_are_ignored(self):
        head = self.compile("h", a="int main(void) { return 0; }")
        probe = head / "CMakeFiles/3.28.3/CompilerIdC"
        probe.mkdir(parents=True)
        for file in "a.o", "a.ci", "a.su":
            shutil.copy(head / file, probe / file)
        build = load_build(head)
        self.assertEqual((len(build.find("main")), build.warnings), (1, []))

    def test_init_points_out_failure_handlers(self):
        head = self.compile("h", a="__attribute__((noinline)) void die(void) { volatile char t[16]; for (;;) t[0] = 1; }"
                            "void a(void) { die(); } void b(void) { die(); } void c(void) { die(); }")
        text, _ = starter(str(head), [])
        self.assertIn('# 3 callers, now 16\n# [assume."die"]\n# stack = 0', text)

    def test_init_with_handlers_that_share_a_name(self):
        head = self.compile("h", a="void __attribute__((weak)) Tick_Handler(void) {} void __attribute__((weak)) Bus_Handler(void) {}",
                            b="void Tick_Handler(void) {}", c="static __attribute__((used)) void Bus_Handler(void) {}",
                            d="void go(void (*)(void)); static void cb(void) {} static void task(void) {}"
                              "extern volatile int x; static void loop(void) { for (;;) x++; }"
                              "void (*const table[])(void) = {cb}; void start(void) { go(task); go(loop); }")
        text, _ = starter(str(head), [])
        names = [e.name for e in parse_config(text.replace("budget = ?", "budget = 1")).entries]
        self.assertEqual(names, ["loop", "Bus_Handler", "c.c:Bus_Handler", "Tick_Handler", "task", "cb", "start"])

    def compile(self, name: str, cpu: str = "cortex-m4", level: str = "-Os", extra: tuple = (), **sources: str) -> Path:
        folder = self.root / name
        folder.mkdir()
        for file, text in sources.items():
            suffix = ".S" if file.startswith("asm") else ".c"
            (folder / (file + suffix)).write_text(text + "\n")
            subprocess.run(["arm-none-eabi-gcc", f"-mcpu={cpu}", "-mthumb", level, "-fstack-usage", "-w",
                            "-fcallgraph-info=su", *extra, "-c", file + suffix], cwd=folder, check=True)
        return folder

    def test_assembly_hidden_from_the_compiler_is_flagged(self):
        cases = {
            "inline": 'int main(void) { __asm volatile("sub sp, #64\\n add sp, #64"); return 0; }',
            "naked": '__attribute__((naked)) int main(void) { __asm("push {r0-r7}\\n pop {r0-r7}\\n bx lr"); }',
            "add.w": 'int main(void) { __asm volatile("movs r0, #32\\n negs r0, r0\\n add.w sp, sp, r0\\n add sp, #32" ::: "r0"); return 0; }',
            "mov": 'int main(void) { volatile int a = 1; __asm volatile("mov r3, sp\\n subs r3, #32\\n mov sp, r3\\n add sp, #32" ::: "r3"); return a; }',
            "r7": '__attribute__((naked)) int main(void) { __asm("mov r7, sp\\n subs r7, #32\\n mov sp, r7\\n add sp, #32\\n bx lr"); }',
            "changed constant": 'int main(void) { __asm volatile("movs r3, #4\\n subs r3, #8\\n add sp, r3\\n add sp, #4" ::: "r3"); return 0; }',
            "conditional": 'int main(void) { __asm volatile("mvn r3, #7\\n cmp r0, #0\\n it eq\\n moveq r3, #4\\n add sp, r3" ::: "r3"); return 0; }',
            "store": 'int main(void) { __asm volatile("strb r0, [sp, #-32]!\\n add sp, #32"); return 0; }',
            "renamed": 'int main(void) __asm("entry"); int main(void) { __asm volatile("sub sp, #32\\n add sp, #32"); return 0; }',
            "msp": 'int main(void) { __asm volatile("msr msp, r0"); return 0; }',
        }
        for name, source in cases.items():
            with self.subTest(name):
                self.assertEqual(self.kinds(self.entry(self.compile(name, a=source)).head), {"assembly"})

    def test_naked_function_running_into_the_next_one(self):
        source = ('__attribute__((naked)) void main(void) { __asm("nop"); }'
                  "__attribute__((noinline)) int helper(void) { volatile char a[64]; a[0] = 1; return a[0]; }")
        depth = self.entry(self.compile("fall", level="-O1", a=source)).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (64, {"assembly"}))

    def test_naked_function_ending_in_a_call(self):
        source = ('__attribute__((noinline)) void leaf(void) { __asm(""); }'
                  '__attribute__((naked)) void main(void) { __asm("bl leaf"); }'
                  "int after(void) { volatile char a[128]; a[0] = 1; return a[0]; }")
        depth = self.entry(self.compile("call", level="-O1", a=source)).head
        self.assertEqual(self.kinds(depth), {"assembly"})

    def test_interrupt_handler_realigns_the_stack(self):
        head = self.compile("isr", "cortex-m3", a="volatile int g; __attribute__((interrupt)) void main(void) { g++; }")
        depth = self.entry(head).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 4, set()))

    def test_frame_pointer_moved_by_assembly(self):
        source = ('int main(void) { volatile char a[8]; __asm volatile("subs r7, #128\\n adds r7, #0\\n mov sp, r7\\n'
                  ' adds r7, #128\\n mov sp, r7"); a[0] = 0; return a[0]; }')
        self.assertEqual(self.kinds(self.entry(self.compile("fp", level="-O0", a=source)).head), {"assembly"})

    def test_jumps_through_registers(self):
        for name, jump in (("mov", "ldr r0, =helper\\n mov pc, r0"), ("ldr", "ldr pc, =helper"),
                           ("indexed", "ldr pc, [r0, r1, lsl #2]")):
            with self.subTest(name):
                source = f'int helper(void) {{ return 1; }} int main(void) {{ __asm volatile("{jump}" ::: "r0"); return 0; }}'
                self.assertEqual(self.kinds(self.entry(self.compile(name, a=source)).head), {"indirect"})

    def test_ordinary_code_is_not_flagged(self):
        cases = ";".join(f"case {i}: g({i * 7}); g({i}); break" for i in range(12))
        flags = "-fno-omit-frame-pointer", "-fstack-protector-all", "-ffunction-sections"
        source = (f"float s(float a, int x) {{ if (x) return a * x; return a / 3; }} __attribute__((noinline)) void g(int x) {{ volatile int y = x; }} void die(void) {{ for (;;) g(1); }}"
                  f"int main(int n) {{ volatile char b[600]; b[n] = 1; switch (n) {{ {cases}; }} if (n > 50) die(); return b[1]; }}")
        for cpu in ("cortex-m0", "cortex-m3", "cortex-m7", "cortex-m33"):
            for level in ("-O0", "-O1", "-Os", "-O2", "-O3"):
                with self.subTest(cpu=cpu, level=level):
                    for number, extra in enumerate(((), flags)):
                        head = self.compile(f"{cpu}{level}{number}", cpu, level, extra, a=source)
                        found = {u for f in load_build(head).functions.values() for u in f.unknowns}
                        self.assertEqual({u for u in found if u.kind != "external"}, set())

    def test_frames_come_from_su_files_when_ci_files_have_none(self):
        """As with Zephyr's CONFIG_CALLGRAPH_INFO. A part split off a function shares its location."""
        head = self.build("h", a="""graph: { title: "a.c"
            node: { title: "main" label: "main\\na.c:1:5" }
            node: { title: "f" label: "f\\na.c:2:6" }
            node: { title: "a.c:f.part.0" label: "f.part.0\\na.c:2:6" }
            edge: { sourcename: "main" targetname: "f" label: "a.c:1:20" }
            edge: { sourcename: "f" targetname: "a.c:f.part.0" label: "a.c:3:9" }
            }""")
        (head / "a.su").write_text("a.c:2:6:f.part\t64\tstatic\na.c:2:6:f\t8\tstatic\na.c:1:5:main\t16\tstatic\n")
        depth = self.entry(head).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (88, set()))

    def test_stale_ci_does_not_hide_a_vanished_entry(self):
        base = self.compile("b", a="int main(void) { return 0; }")
        head = self.compile("h", a="int other(void) { return 1; }")
        for suffix in (".ci", ".su"):
            shutil.copy(base / f"a{suffix}", head / f"a{suffix}")
        report = compare(base, head, parse_config(MAIN))
        self.assertTrue(report.failed)
        self.assertTrue(any("stale" in w for w in report.warnings))

    def archive(self, name: str = "lib", **sources: str) -> Path:
        folder = self.compile(name, **sources)
        subprocess.run(["arm-none-eabi-ar", "rc", "l.a", *(f"{n}.o" for n in sources)], cwd=folder, check=True)
        return folder / "l.a"

    def test_library_covers_weak_and_strong_definitions(self):
        library = self.archive(a="__attribute__((weak)) int f(void) { return 0; }",
                               b="int f(void) { volatile char a[64]; a[0] = 1; return a[0]; }")
        head = self.compile("h", a="int f(void); int main(void) { return f() + 1; }")
        depth = self.entry(head, config=f'libraries = ["{library}"]\n' + MAIN).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 64, set()))

    def test_library_code_calls_back_into_the_build(self):
        library = self.archive(
            a="int hook(int); static __attribute__((noinline)) int in(int x) { volatile char b[32]; b[x] = 1; return hook(x) + b[0]; }"
              " int alloc(int x) { return in(x) + 1; }",
            b="int hook(int x) { volatile char b[500]; b[x] = 1; return b[0]; }")
        head = self.compile("h", a="int alloc(int); int hook(int x) { volatile char b[96]; b[x] = 1; return b[0]; }"
                                   "int main(void) { return alloc(1) + 1; }")
        self.assertEqual(self.kinds(self.entry(head).head), {"external"})
        config = f'libraries = ["{library}"]\n' + MAIN
        depth = self.entry(head, config=config).head
        self.assertEqual([s.label for s in depth.chain], ["main", "alloc", "in", "hook"])
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 8 + 40 + 96, set()))

    def test_library_can_be_the_linked_image_of_each_build(self):
        app = "int f(void); int main(void) { return f() + 1; }"
        builds = []
        for name, size in (("b", 64), ("h", 160)):
            head = self.compile(name, a=app)
            asm = f".syntax unified\n.thumb\n.global f\n.thumb_func\nf: push {{r4,lr}}\n sub sp, #{size}\n add sp, #{size}\n pop {{r4,pc}}\n"
            subprocess.run(["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-nostdlib", "-Wl,-emain", "-x", "assembler", "-",
                            "-x", "none", "a.o", "-o", "app.elf"], cwd=head, input=asm, text=True, check=True)
            builds.append(head)
        entry = self.entry(builds[1], builds[0], 'libraries = ["app.elf"]\n' + MAIN)
        self.assertEqual((entry.base.bytes, entry.head.bytes), (8 + 8 + 64, 8 + 8 + 160))
        self.assertEqual([(c.label, c.delta) for c in entry.causes], [("f", 96)])
        self.assertEqual(self.kinds(entry.head), set())

    def test_library_functions_are_measured_with_link_time_optimisation(self):
        head = self.root / "h"
        head.mkdir()
        (head / "a.c").write_text("""#include <stdio.h>
            #include <stdlib.h>
            #include <string.h>
            int cmp(const void *a, const void *b) { return *(const char *)a - *(const char *)b; }
            int main(int n, char **v) { char b[64]; memset(b, n, sizeof b); qsort(v[0], n, 1, cmp);
                return snprintf(b, sizeof b, "%d", n) + b[1]; }""")
        flags = ["-mcpu=cortex-m4", "-mthumb", "-Os", *LTO, "-fstack-usage", "-fcallgraph-info=su"]
        subprocess.run(["arm-none-eabi-gcc", *flags, "--specs=nano.specs", "--specs=nosys.specs", "a.c", "-o", "app.elf"],
                       cwd=head, check=True, stderr=subprocess.DEVNULL)
        entry = self.entry(head, config='libraries = ["app.elf"]\n' + MAIN)
        self.assertNotIn("external", self.kinds(entry.head))
        self.assertTrue(any("printf" in step.label for step in entry.head.chain))
        self.assertIn("external", self.kinds(self.entry(head).head))

    def test_library_code_that_cannot_be_measured_stays_unknown(self):
        for name, body in (("loop", "1: push {r0}\n subs r0, #1\n bne 1b\n mov sp, r1\n bx lr"),
                           ("alloca", "sub sp, r0\n bx lr"), ("pointer", "bx r0")):
            with self.subTest(name):
                head = self.compile(name, a="void f(int); int main(void) { f(3); return 1; }")
                asm = f".syntax unified\n.thumb\n.global f\n.thumb_func\nf: {body}\n"
                subprocess.run(["arm-none-eabi-as", "-mcpu=cortex-m4", "-o", "f.lib"], cwd=head, input=asm, text=True, check=True)
                kinds = self.kinds(self.entry(head, config='libraries = ["f.lib"]\n' + MAIN).head)
                self.assertEqual(kinds, {"indirect" if name == "pointer" else "assembly"})

    def test_pointer_targets_may_be_library_functions(self):
        library = self.archive(a="int put(int x) { volatile char b[88]; b[x] = 1; return b[0]; }")
        head = self.compile("h", a="extern int (*volatile out)(int); int main(void) { return out(1) + 1; }")
        config = f'libraries = ["{library}"]\n{MAIN}[assume.main]\ncalls = ["put"]\n'
        depth = self.entry(head, config=config).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 88, set()))

    def test_newlib_stream_pointer_is_followed_unless_someone_can_change_it(self):
        close = "int __sclose(void *c) { volatile char b[64]; b[0] = 1; return b[0]; }"
        user = "int _fclose_r(void *, void *); int main(void) { return _fclose_r(0, 0) + 1; }"
        for name, parts, app, kinds in (
                ("known", {"b": close}, user, set()),
                ("other_library", {}, user, {"indirect"}),
                ("replaced", {"b": close}, user + "void *funopen(void); void *open(void) { return funopen(); }", {"indirect"})):
            with self.subTest(name):
                library = self.archive(name + "_lib", a="int _fclose_r(void *r, int (**f)(void *)) { return (*f)(f) + 1; }", **parts)
                depth = self.entry(self.compile(name, a=app), config=f'libraries = ["{library}"]\n' + MAIN).head
                self.assertEqual(self.kinds(depth), kinds)
                self.assertEqual(depth.bytes, 8 + 8 + (0 if kinds else 64))

    def test_newlib_recursion_is_bounded_only_inside_the_library(self):
        library = self.archive(
            a="int __sbprintf(int), _write(int); int _vfprintf_r(int x) { return x ? __sbprintf(x) + 1 : _write(x) + 1; }",
            b="int _vfprintf_r(int); int __sbprintf(int x) { volatile char b[88]; b[x] = 1; return _vfprintf_r(0) + b[0]; }")
        user = "int _vfprintf_r(int); int main(void) { return _vfprintf_r(1) + 1; } int _write(int x) { return %s; }"
        config = f'libraries = ["{library}"]\n' + MAIN
        depth = self.entry(self.compile("plain", a=user % "x"), config=config).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 8 + (88 + 8) + 8, set()))
        depth = self.entry(self.compile("reentrant", a=user % "_vfprintf_r(x) + 1"), config=config).head
        self.assertEqual(self.kinds(depth), {"recursion"})

    def test_equally_named_statics_of_a_linked_image_stay_apart(self):
        helper = "static __attribute__((noinline)) int in(int x) { volatile char b[%d]; b[x] = 1; return b[0]; }"
        library = self.compile("lib", a=helper % 32 + "int one(int x) { return in(x) + 1; }",
                               b=helper % 160 + "int two(int x) { return in(x) + 1; }")
        subprocess.run(["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-nostdlib", "-Wl,-eone", "a.o", "b.o",
                        "-o", "app.elf"], cwd=library, check=True)
        head = self.compile("h", a="int one(int), two(int); int main(void) { return one(1) + 1; } int task(void) { return two(1) + 1; }")
        config = f'libraries = ["{library}/app.elf"]\n{MAIN}[[entry]]\nname = "task"\n'
        report = compare(None, head, parse_config(config))
        self.assertEqual([e.head.bytes for e in report.entries], [8 + 8 + 32, 8 + 8 + 160])
        self.assertEqual(report.measured, 4)

    def test_init_asks_once_about_a_pointer_inlined_into_several_functions(self):
        head = self.compile("h", level="-O2", a="""struct ops { int (*go)(int); }; extern const struct ops *o;
            static inline int go(int x) { return o->go(x) + 1; } int one(int x) { return go(x); } int two(int x) { return go(x + 1); }
            __attribute__((used)) static int target(int x) { volatile char b[40]; b[0] = x; return b[0]; }""")
        text = starter(str(head), [])[0]
        self.assertIn("# 2 affected: indirect at a.c:2, in 2 functions", text)
        for line in '[assume."a.c:*"]', 'calls = ["?"]':
            text = text.replace("# " + line, line)
        for answer, expected in ("?", {"indirect"}), ("target", set()):
            entries = compare(None, head, parse_config(text.replace('["?"]', f'["{answer}"]'))).entries
            self.assertEqual({k for e in entries for k in self.kinds(e.head)}, expected)

    def test_computed_goto_is_not_a_call(self):
        source = """void use(int *); int main(void) { extern const unsigned char *p; extern int (*f)(int); int x = 0;
            static const void *const t[] = {&&a, &&b, &&c}; goto *t[*p++];
            a: use(&x); goto *t[*p++]; b: x *= 5; goto *t[*p++]; c: return %s; }"""
        for cpu in "cortex-m0", "cortex-m4":
            for name, result, expected in ("plain", "x", set()), ("call", "f(x)", {"indirect"}):
                with self.subTest(cpu=cpu, name=name):
                    function = load_build(self.compile(cpu + name, cpu, a=source % result)).find("main")[0]
                    self.assertEqual({u.kind for u in function.unknowns}, expected)

    def test_measured_frame_answers_for_assembly(self):
        source = "int f(void) { __asm(\"push {r0-r%d}\\n add sp, #%d\" ::: \"cc\"); return 1; } int main(void) { return f() + 1; }"
        facts = parse_config(MAIN + '[assume.f]\nframe = "measured"\n')
        base, head = (self.compile(n, a="__attribute__((noinline)) " + source % (r, 4 * r + 4)) for n, r in (("b", 1), ("h", 5)))
        entry = compare(base, head, facts).entries[0]
        self.assertEqual((entry.head.bytes - entry.base.bytes, self.kinds(entry.head)), (16, set()))

    def test_init_recognises_the_vector_table(self):
        head = self.compile("h", a="""void tick(void) {} void job(void) {} void unused(void) {} int main(void) { return 0; }
            __attribute__((section(".isr_vector"))) void (*const table[])(void) = { tick };
            void (*volatile task)(void) = job;""")
        config = self.root / "c.toml"
        main(["init", str(head), "-o", str(config)])
        names = [e.name for e in parse_config(config.read_text()).entries]
        self.assertEqual(names, ["main", "tick", "job", "unused"])
        self.assertEqual(config.read_text().count("overhead"), 1)

    def test_init_groups_functions_of_an_image_without_relocations(self):
        """Link-time optimisation leaves only the image, with the vector table merged into .text."""
        source = """typedef void f(void); extern int stack; volatile int n; f *volatile started;
            void reset(void) { for (;;) n++; } void tick_isr(void) { n++; } void worker(void) { for (;;) n--; }
            void hook(void) { n = 3; } f *const volatile hooks[] = { hook };
            __attribute__((section(".text.tick_isr2"))) void own(void) { started = hook; }
            __attribute__((section(".first"), used)) f *const table[20] = { (f *)0x20001000, reset, reset, reset, tick_isr };
            int main(void) { started = worker; hooks[n](); own(); return 0; }"""
        script = "SECTIONS { .text 0x8000000 : { KEEP(*(.first)) *(.text*) *(.rodata*) } .data 0x20000000 : { *(.data* .bss* COMMON) } }"
        for name, flags in (("plain", []), ("lto", LTO)):
            with self.subTest(name):
                head = self.root / name
                head.mkdir()
                (head / "a.c").write_text(source)
                (head / "a.ld").write_text(script)
                gcc = ["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-Os", "-fstack-usage", "-fcallgraph-info=su", *flags]
                subprocess.run([*gcc, "-c", "a.c"], cwd=head, check=True)
                subprocess.run([*gcc, "-nostdlib", "-Ta.ld", "-Wl,-emain", "a.o", "-o", "app.elf"], cwd=head, check=True)
                main(["init", str(head), "-o", str(head / "c.toml")])
                text = (head / "c.toml").read_text()
                groups = {part.split(":")[0].split("\n")[0]: sorted(re.findall('name = "(.*?)"', part))
                          for part in text.split("# --- ")[1:]}
                self.assertEqual(groups["Tasks"], ["worker"])
                self.assertEqual(groups["Interrupt handlers"], ["reset", "tick_isr"])
                self.assertEqual(groups["Address used in code"], ["hook"])

    def stacks(self, build, config):
        """By entry point: its budget, and what does not come from its own code."""
        entries = compare(None, build, parse_config(config)).entries
        return {e.entry.name: (e.budget, sum(s.bytes for s in e.head.chain if s.key.startswith("("))) for e in entries}

    def rtos(self, name, size="100", big=8, more=""):
        """A linked image with one task."""
        head = self.compile(name, a=f"""volatile int n; int memory[400];
            __attribute__((noipa)) void xTaskCreate(void (*f)(void *), const char *name, unsigned depth) {{ n = (int)f + depth; }}
            void job(void *p) {{ volatile char b[{big}]; for (;;) b[n] = n; }} {more}
            int main(void) {{ xTaskCreate(job, "j", {size}); return 0; }}""")
        subprocess.run(["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-nostdlib", "-Wl,-emain", "a.o", "-o", "app.elf"],
                       cwd=head, check=True)
        return head

    def test_image_budget_follows_the_code(self):
        config = parse_config('libraries = ["app.elf"]\n[[entry]]\nname = "job"\nbudget = "image"\n')
        base, smaller, unknown = self.rtos("b", 100, 200), self.rtos("s", 60, 200), self.rtos("u", "n", 200)
        report = compare(base, smaller, config)
        entry, text = report.entries[0], markdown(report)
        self.assertEqual((entry.base_budget, entry.budget, entry.delta, entry.problems),
                         (400, 240, 0, [f"{entry.head.bytes - 240} bytes over budget"]))
        self.assertIn("| 0 | 400 → 240 | ❌ over budget |", text)
        self.assertIn("- 📏 Its stack went from 400 to 240 bytes", text)
        self.assertEqual(compare(smaller, base, config).entries[0].status, "resized")
        lost = compare(base, unknown, config)
        self.assertTrue(lost.failed)
        self.assertIn("no longer found", lost.entries[0].problems[0])
        never = compare(None, unknown, config)
        self.assertFalse(never.failed)
        self.assertTrue(any("'job' was not found in the image" in w for w in never.warnings))
        with self.assertRaisesRegex(StackDiffError, "needs the linked ELF"):
            parse_config('[[entry]]\nname = "job"\nbudget = "image"\n')

    def test_without_a_config_the_image_tells_what_to_compare(self):
        base = self.rtos("b", 100)
        head = self.rtos("h", 60, 200, more="void other(void *p) { for (;;) n++; } void add(void) { xTaskCreate(other, 0, 50); }")
        code, text = self.run_without_config("diff", str(base), str(head))
        self.assertEqual(code, 0)  # it only tells
        self.assertRegex(text, r"\| `job` \| 8[08] \| 2\d\d \| \+\d+ \| 400 → 240 \| ❌ over budget \|")
        self.assertRegex(text, r"\| `other` \| — \| \d+ \| — \| 200 \| 🆕 new \|")
        self.assertIn("covers `main` and 2 tasks of `app.elf`", text)
        self.assertNotIn("`add`", text)
        code, text = self.run_without_config("report", str(self.compile("l", a="int f(void) { return 1; } int g(void) { return 2; }")))
        self.assertIn("covers the 2 functions that nothing here calls", text)
        code, text = self.run_without_config("diff", str(base), str(head), "-c", "none.toml")
        self.assertEqual(code, 2)

    def run_without_config(self, *arguments):
        repository = Path(__file__).resolve().parent.parent
        done = subprocess.run([sys.executable, "-m", "stackdiff", *arguments], cwd=self.root, capture_output=True, text=True,
                              env={**os.environ, "PYTHONPATH": str(repository)})
        return done.returncode, done.stdout

    def test_init_reads_task_stack_sizes_from_the_image(self):
        source = """typedef void (*fn)(void *); typedef unsigned u32; volatile u32 n; int memory[3][512];
            #define N __attribute__((noinline))
            N void my_assert(const char *text) { volatile char big[900]; big[0] = *text; for (;;) n++; }
            N void *memset(void *to, int c, unsigned long size) { n = size; return to; }
            N void xTaskCreateStatic(fn f, const char *name, u32 depth, void *p, u32 prio, void *stack, void *tcb)
            { memset(stack, 0xa5, depth * 4); n = (u32)f + *name + (u32)p + prio + (u32)tcb; }
            N void z_impl_k_thread_create(void *thread, void *stack, u32 size, fn f) { n = (u32)f + size + (u32)thread + (u32)stack; }
            void small(void *p) { if (n == 7) my_assert("a"); for (;;) n++; }
            void large(void *p) { volatile char b[600]; if (n == 9) my_assert("b"); for (;;) b[n] = n; }
            static void unknown(void *p) { if (n == 8) my_assert("c"); for (;;) n--; }
            void zephyr(void *p) { for (;;) n += 2; }
            struct { void *thread, *stack; u32 size; fn entry; } const _k_thread_data_x __attribute__((used)) = { 0, 0, 640, zephyr };
            void once(void *p) { n = 1; }
            int main(void) {
                xTaskCreateStatic(small, "s", 128, 0, 5, memory[0], &memory[2][0]);
                xTaskCreateStatic(large, "l", 100, 0, 6, memory[1], &memory[2][90]);
                xTaskCreateStatic(unknown, "u", n, 0, 6, memory[1], &memory[2][90]);
                z_impl_k_thread_create(memory[1], memory[2], 768, once);
                for (;;) n++; }"""
        for flags in [], LTO, ["-O0"]:
            with self.subTest(flags):
                head = self.root / "-".join(["b", *flags])
                head.mkdir()
                (head / "a.c").write_text(source)
                gcc = ["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-Os", "-w", "-fstack-usage", "-fcallgraph-info=su", *flags]
                subprocess.run([*gcc, "-c", "a.c"], cwd=head, check=True)
                subprocess.run([*gcc, "-nostdlib", "-Wl,-emain", "-Wl,-Ttext=0x8000000", "-Wl,-Tdata=0x20000000",
                                "-Wl,--defsym=_Min_Stack_Size=0x400", "a.o", "-o", "app.elf"], cwd=head, check=True)
                text, summary = starter(str(head), [])
                tasks = {name: self.stacks(head, text)[name] for name in ("small", "large", "unknown", "zephyr", "once")}
                self.assertEqual(tasks, {"small": (512, 80), "large": (400, 80), "unknown": (None, 80), "zephyr": (640, 36),
                                         "once": (None, 0) if flags == LTO else (768, 36)})
                self.assertIn("# budget = 1024", text)
                self.assertRegex(summary, r"(?s)worst first:\n  large +\d+ +of +400 +\d+%  over\n.*program: my_assert$")
                self.assertRegex(summary, r"small +\d\d +of +512")

    def test_init_tells_apart_tasks_whose_creating_calls_were_merged(self):
        cases = " ".join(f"case {n}: xTaskCreateStatic(t{n}, 0, {100 + 50 * n}, 0, 1, memory[{n}], 0); break;" for n in range(6))
        tasks = " ".join(f"void t{n}(void *p) {{ for (;;) n += {n + 2}; }}" for n in range(6))
        head = self.compile("h", a=f"""volatile int n; int memory[6][400]; {tasks}
            __attribute__((noipa)) void xTaskCreateStatic(void (*f)(void *), const char *name, unsigned depth, void *p,
                unsigned prio, void *stack, void *tcb) {{ n = (int)f + depth + (int)stack; }}
            void start(int which) {{ switch (which) {{ {cases} }} n = 1; }} int main(void) {{ start(n); return 0; }}""")
        subprocess.run(["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-nostdlib", "-Wl,-emain", "a.o", "-o", "app.elf"],
                       cwd=head, check=True)
        stacks = self.stacks(head, starter(str(head), [])[0])
        self.assertEqual([stacks[f"t{n}"][0] for n in range(6)], [400 + 200 * n for n in range(6)])

    def test_init_counts_fpu_registers_only_where_they_are_used(self):
        source = """float sinf(float); volatile int n; volatile float x; int memory[3][400];
            __attribute__((noipa)) void xTaskCreateStatic(void (*f)(void *), const char *name, unsigned depth, void *p,
                unsigned prio, void *stack, void *tcb) { n = (int)f + depth + (int)stack; }
            void whole(void *p) { for (;;) n++; } void part(void *p) { for (;;) x *= 3; } void angle(void *p) { for (;;) x = sinf(x); }
            int main(void) { xTaskCreateStatic(whole, 0, 100, 0, 1, memory[0], 0); xTaskCreateStatic(part, 0, 100, 0, 1, memory[1], 0);
                xTaskCreateStatic(angle, 0, 100, 0, 1, memory[2], 0); return 0; }"""
        for abi, needs in ("hard", {"whole": 80, "part": 216}), ("soft", {"whole": 80}):
            with self.subTest(abi):
                extra = f"-mfloat-abi={abi}", *(["-mfpu=fpv4-sp-d16"] if abi == "hard" else [])
                head = self.compile(abi, extra=extra, a=source)
                subprocess.run(["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", *extra, "-nostartfiles", "-specs=nosys.specs",
                                "-Wl,-emain", "a.o", "-lm", "-o", "app.elf"], cwd=head, check=True, capture_output=True)
                text, summary = starter(str(head), [])
                stacks = self.stacks(head, text)
                self.assertEqual([stacks[name] for name in ("whole", "part")], [(400, 80), (400, 216 if abi == "hard" else 80)])
                for name, need in needs.items():
                    self.assertRegex(summary, rf"\n  {name} +{need} +of +400 .*%\n")
                self.assertRegex(markdown(compare(None, head, parse_config(text))), r"ℹ️ 4\d\d of these bytes .* above 201 radians")
                self.assertRegex(summary, r"\n  angle .*  \*\n(?s:.*)\n\* includes __kernel_rem_pio2f,")

    def test_fpu_registers_count_from_the_first_use(self):
        source = "void out(int); volatile int n; %s void step(void) { out(0); n++; } void task(void) { for (;;) step(); }"
        floating = "__attribute__((noinline)) void scale(void) { n = n * 1.5f; }"
        fpu = "-mfpu=fpv4-sp-d16", "-mfloat-abi=hard"
        base = self.compile("b", extra=fpu, a=source % "")
        head = self.compile("h", extra=fpu, a=(source % floating).replace("n++;", "scale(); n++;"))
        entry = '[[entry]]\nname = "task"\noverhead = 80\nfpu_overhead = 136\n'
        report = compare(base, head, parse_config(entry))
        item = report.entries[0]  # what 'out' does is not known, which the total says already
        self.assertEqual([(c.label, c.before, c.after, c.location) for c in item.causes if c.delta > 99],
                         [("FPU registers", None, 136, "scale")])
        self.assertIn("- +136: `FPU registers` now saved too, because `scale` uses the FPU", markdown(report))
        self.assertIn("| `FPU registers` | 136 | — | used by `scale` |", markdown(report))
        for stack, counted in ((0, False), (40, True)):
            depth = Analysis(load_build(head), parse_config(f"{entry}[assume.step]\nstack = {stack}\n")).depth("task", 80, 136)
            self.assertEqual("FPU registers" in [s.label for s in depth.chain], counted)

    def test_registers_saved_for_variadic_and_struct_arguments_are_counted(self):
        """GCC's own figures leave these registers out."""
        source = """#include <stdarg.h>
            struct s { int a[6]; }; int use(void *); int list(int, va_list);
            int variadic(int n, ...) { va_list v; va_start(v, n); int r = list(n, v); va_end(v); return r; }
            int by_value(struct s s) { return use(&s) + 1; }"""
        for cpu in "cortex-m0", "cortex-m4":
            build = load_build(self.compile(cpu, cpu, a=source))
            for name, bytes_ in (("variadic", 16 + 16), ("by_value", 8 + 16)):
                with self.subTest(cpu=cpu, name=name):
                    function = build.find(name)[0]
                    self.assertEqual((function.frame, function.unknowns), (bytes_, set()))

    def test_large_cortex_m0_frame_does_not_hide_assembly(self):
        body = 'volatile char b[2000]; b[0] = 1; %s return b[0];'
        clean = self.compile("clean", "cortex-m0", a="int main(void) {" + body % "" + "}")
        dirty = self.compile("dirty", "cortex-m0", a="int main(void) {" + body % '__asm("push {r0-r3}\\n add sp, #16");' + "}")
        self.assertEqual(self.kinds(self.entry(clean).head), set())
        self.assertEqual(self.kinds(self.entry(dirty).head), {"assembly"})

    def test_assembly_source_is_flagged_and_followed(self):
        head = self.compile("s", a="void f(void); void g(void) { volatile char b[40]; b[0] = 1; } int main(void) { f(); return 1; }",
                            asm=".syntax unified\n.thumb\n.global f\n.thumb_func\nf: push {r4,lr}\n bl g\n pop {r4,pc}")
        depth = self.entry(head).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 40, {"assembly"}))

    def test_strong_definition_overrides_weak(self):
        head = self.compile("w", a="__attribute__((weak, noinline)) void hook(void) { volatile char b[400]; b[0] = 1; }"
                                   "int main(void) { hook(); return 1; }",
                            b="void hook(void) { volatile char b[40]; b[0] = 1; }")
        depth = self.entry(head).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (48, set()))

    def test_tail_call_releases_the_frame(self):
        head = self.compile("t", a="int g(int x); int main(void) { volatile char b[96]; b[0] = 1; return g(1); }",
                            b="int g(int x) { volatile char b[200]; b[0] = x; return b[0]; }")
        self.assertEqual(self.entry(head).head.bytes, 200)

    def link(self, name, level="-Os", extra=(), cpu="cortex-m4", **sources):
        """A build with its linked image app.elf."""
        head = self.compile(name, cpu, level=level, extra=extra, **sources)
        subprocess.run(["arm-none-eabi-gcc", f"-mcpu={cpu}", "-mthumb", *extra, "-nostdlib", "-Wl,-emain",
                        *(f"{file}.o" for file in sources), "-o", "app.elf"], cwd=head, check=True, capture_output=True)
        return head

    def callbacks(self, name, source, **more):
        """What main needs, the kinds of unknowns below it, and what is reached through pointers."""
        head = self.link(name, a="#define N __attribute__((noipa))\nvolatile int n;\n" + source, **more)
        depth = self.entry(head, config='libraries = ["app.elf"]\n' + MAIN).head
        return depth.bytes, self.kinds(depth), {s.label for s in depth.chain}

    def test_a_callback_is_followed_only_when_the_image_proves_it(self):
        bodies = """N int small(int c) { return n = c; } N int large(int c) { volatile char b[200]; b[n] = c; return b[0]; }
            typedef int put(int); """
        proven = {
            "argument": "N int print(put *p, int c) { return p(c) + 1; } int main(void) { return print(small, 1) + print(large, 2); }",
            "handed on": """N int digit(put *p, int c) { return p(c) + 1; } N int print(int c, put *p) { return digit(p, c) + 1; }
                int main(void) { return print(1, small) + print(2, large); }""",
            "on the stack": """N int print(int a, int b, int c, int d, put *p) { return p(a + b + c + d) + 1; }
                int main(void) { return print(1, 2, 3, 4, small) + print(1, 2, 3, 4, large); }""",
            "constant driver": """struct driver { int id; put *out; } const uart = { 7, large };
                N int print(const struct driver *d, int c) { return d->out(c) + d->id; } int main(void) { return print(&uart, 1) + 1; }""",
            "driver from a function": """struct driver { int id; put *out; } const uart = { 7, large };
                N const struct driver *get(void) { return &uart; } int main(void) { return get()->out(1) + 1; }""",
        }
        for name, source in proven.items():
            with self.subTest(name):
                bytes_, kinds, chain = self.callbacks(name.replace(" ", "_"), bodies + source)
                self.assertEqual(kinds, set())
                self.assertIn("large", chain)
                self.assertGreater(bytes_, 200)
        open_ = {
            "in RAM": "put *hook = large; N int print(int c) { return hook(c) + 1; } int main(void) { return print(1) + 1; }",
            "also called through a table": """N int print(put *p, int c) { return p(c) + 1; } int (*const volatile table[])(put *, int) = { print };
                int main(void) { return print(small, 1) + table[n](large, 1); }""",
            "changed through its address": """N void set(put **p) { if (n) *p = large; }
                int main(void) { put *p = small; set(&p); return p(1) + 1; }""",
            "chosen at run time": """put *const table[] = { small, large }; N int print(put *p, int c) { return p(c) + 1; }
                int main(void) { return print(table[n], 1) + 1; }""",
            "called through its even address": """N __attribute__((section(".print"))) int print(put *p, int c) { return p(c) + 1; }
                extern const char even;
                const char *const volatile table[] = { &even };
                int main(void) { return print(small, 1) + ((int (*)(put *, int))(table[0] + 1))(large, 1); }""",
        }
        open_ |= {
            "chosen by setjmp": """void __aeabi_unwind_cpp_pr0(void) {} int setjmp(void *); void longjmp(void *, int);
                long long context[30]; put *const table[] = { small, large };
                N int run(void) { int again = setjmp(context); int r = table[again](1); if (!again) longjmp(context, 1); return r + 1; }
                int main(void) { return run() + 1; }""",
            "read through address 0": """struct driver { int id; put *out; } const uart = { 7, small };
                __asm(".pushsection .vectors, \\"a\\"\\n.word 0x20001000, large\\n.popsection");
                N int print(const struct driver *d) { return d->out(1) + 1; } int main(void) { return print(&uart) + print(0); }""",
        }
        open_["read from writable memory at address 0"] = open_["read through address 0"].replace('\\"a\\"', '\\"aw\\"')
        linking = {"called through its even address": ("-Wl,--section-start=.print=0x40000,--defsym=even=0x40000",),
                   "read through address 0": ("-Wl,--section-start=.vectors=0",),
                   "read from writable memory at address 0": ("-Wl,--section-start=.vectors=0",),
                   "chosen by setjmp": ("-Wl,-u,setjmp,-u,longjmp", "-lc")}
        for name, source in open_.items():
            with self.subTest(name):
                extra = linking.get(name, ())
                self.assertEqual(self.callbacks(name.replace(" ", "_"), bodies + source, extra=extra)[1], {"indirect"})

    def test_a_callback_from_assembly_is_followed_only_when_the_image_proves_it(self):
        start = """volatile int n; __attribute__((noipa)) int small(void) { return n; }
            __attribute__((noipa)) int large(void) { volatile char b[200]; b[n] = 1; return b[0]; } typedef int put(void); """
        function = ".syntax unified\n.thumb\n.global {0}\n.type {0},%function\n.thumb_func\n{0}:\n{1}\n.size {0},.-{0}\n"
        run = "int run(int); int main(void) { return run(0) + 1; }"
        condition = "ldr r3, =small\n movs r2, #0\n cmp r0, #0\n ittt eq\n ldreq r3, =large\n {}\n ldreq r3, =small\n bx r3\n .ltorg"
        cases = {
            "added to zero": (start + """__attribute__((noipa)) int run(unsigned x) { return ((put *)((unsigned)large + x))() + 1; }
                int main(void) { return run(0) + 1; }""", ""),
            "flags written": (start + run, function.format("run", condition.format("msreq APSR_nzcvq, r2"))),
            "flags shifted": (start + run, function.format("run", condition.format("lslseq.w r2, r2, r2"))),
            "constant in RAM": (start + "extern put *slot; int run(void); int main(void) { slot = large; return run() + 1; }",
                                '.section .ramcode,"awx",%progbits\n' + function.format("run", "ldr r3, slot\n bx r3")
                                + ".balign 4\n.global slot\nslot: .word small\n"),
            "getter that runs on": (start + "put *get(int); int main(void) { return get(1)() + 1; }",
                                    function.format("get", "cmp r0, #0\n ldr r0, 1f\n it eq\n bxeq lr")
                                    + function.format("other", "ldr r0, 2f\n bx lr") + ".balign 4\n1: .word small\n2: .word large\n"),
            "argument from the code before": (start + "int before(void), run(put *); int main(void) { return before() + run(small); }",
                                              function.format("before", "ldr r0, =large") + function.format("run", "bx r0\n .ltorg")),
        }
        for name, (source, assembly) in cases.items():
            with self.subTest(name):
                head = self.link(name.replace(" ", "_"), a=source, asm=assembly)
                depth = self.entry(head, config='libraries = ["app.elf"]\n' + MAIN).head
                self.assertTrue(depth.bytes > 200 or "indirect" in self.kinds(depth), depth)

    def test_targets_from_the_config_replace_those_of_the_image(self):
        head = self.link("h", a="""volatile int n; __attribute__((noipa)) int small(int c) { return n = c; }
            __attribute__((noipa)) int large(int c) { volatile char b[200]; b[n] = c; return b[0]; }
            __attribute__((noipa)) int print(int (*p)(int), int c) { return p(c) + 1; } int main(void) { return print(large, 2) + 1; }""")
        config = f'libraries = ["app.elf"]\n{MAIN}'
        self.assertEqual(self.entry(head, config=config).head.bytes, 8 + 8 + 200)
        self.assertEqual(self.entry(head, config=config + '[assume.print]\ncalls = ["small"]\n').head.bytes, 8 + 8)

    def test_task_sizes_are_found_behind_wrappers(self):
        source = """typedef void fn(void *); typedef struct { const char *name; fn *entry; int priority; unsigned instances, words; } def_t;
            volatile unsigned n; int memory[400];
            __attribute__((noipa)) int xTaskCreate(fn *f, const char *name, unsigned short words, void *p, unsigned priority, void **handle)
            { n = (unsigned)f + words; return 1; }
            __attribute__((noinline)) void *osThreadCreate(const def_t *d, void *p)
            { void *handle; return xTaskCreate(d->entry, d->name, d->words, p, d->priority, &handle) == 1 ? handle : 0; }
            __attribute__((noinline)) int spawn(int priority, unsigned bytes, fn *f)
            { return xTaskCreate(f, "", bytes / 4, 0, priority, 0) + 1; }
            void blink(void *p) { for (;;) n++; } void radio(void *p) { for (;;) n += 2; } void log_(void *p) { for (;;) n += 3; }
            const def_t blink_def = { "blink", blink, 3, 0, 128 }, radio_def = { "radio", radio, 3, 0, 300 };
            int main(void) { osThreadCreate(&blink_def, 0); osThreadCreate(&radio_def, 0); return spawn(2, 2048, log_) + 1; }"""
        for level in "-O0", "-Os", "-O2":
            with self.subTest(level):
                head = self.link("w" + level, level, a=source)
                stacks = self.stacks(head, starter(str(head), [])[0])
                self.assertEqual({name: stacks[name][0] for name in ("blink", "radio", "log_")},
                                 {"blink": 512, "radio": 1200, "log_": 2048})

    def test_a_size_that_could_be_something_else_is_left_open(self):
        attributes = "typedef struct { const char *name; unsigned bits; void *cb; unsigned cb_size; void *mem; unsigned size; } attr_t; "
        cases = {
            "changed attributes": attributes + """attr_t attr = { .size = 1024 }; N void *osThreadNew(void *f, void *p, const attr_t *a) { n = a->size; return 0; }
                int main(void) { attr.size = 256; osThreadNew(one, 0, &attr); osThreadNew(two, 0, &attr); return n; }""",
            "multiplied priority": """N void *pvPortMalloc(unsigned size) { n = size; return 0; }
                static __attribute__((noinline)) int xTaskCreate(void *f, const char *name, unsigned words, void *p, unsigned priority)
                { pvPortMalloc(words * 4); n = (unsigned)f + priority * 4; return 1; }
                int main(void) { xTaskCreate(one, 0, 100, 0, 128); xTaskCreate(two, 0, 100, 0, 256); return n; }""",
            "larger buffers": """char s1[512], s2[1024], t1[90], t2[90]; static __attribute__((noinline)) void *xTaskCreateStatic(void *f, const char *name,
                unsigned words, void *p, unsigned priority, void *stack, void *tcb) { n = words * 4; n = (int)f + (int)p + (int)stack; return tcb; }
                int main(void) { xTaskCreateStatic(one, 0, 100, (void *)128, 1, s1, t1); xTaskCreateStatic(two, 0, 100, (void *)256, 1, s2, t2); return n; }""",
            "time slice": """char s1[1000], s2[2000], t1[90], t2[90]; static __attribute__((noinline)) int _tx_thread_create(void *t, char *name, void *f,
                unsigned p, void *stack, unsigned size, unsigned priority, unsigned threshold, unsigned slice, unsigned start)
                { n = size; n = (int)t + (int)f + p + (int)stack + slice + priority + threshold + start; return 0; }
                int main(void) { _tx_thread_create(t1, "", one, 1, s1, 512, 9, 9, 1000, 1); _tx_thread_create(t2, "", two, 2, s2, 512, 9, 9, 2000, 1); return n; }""",
            "context like attributes": attributes + """const attr_t attr = { .size = 256 }; struct { int a[5], other; } const volatile
                c1 = { {0}, 1024 }, c2 = { {0}, 2048 }; static __attribute__((noinline)) void *osThreadNew(void *f, void *p, const attr_t *a)
                { n = a->size; n = (int)f + ((const volatile int *)p)[5]; return p; }
                int main(void) { osThreadNew(one, (void *)&c1, &attr); osThreadNew(two, (void *)&c2, &attr); return n; }""",
            "same handle": """void *volatile hook = two; void *handle; N int xTaskCreate(void *f, const char *name, unsigned words, void *p, unsigned priority, void **to)
                { n = words; *to = f; return 1; }
                int main(void) { xTaskCreate(one, "one", 256, 0, 1, &handle); xTaskCreate(hook, "hook", 64, 0, 1, &handle); xTaskCreate(two, "", n, 0, 1, 0); return n; }""",
            "created again by a call that hides it": """void *volatile again = one; N int xTaskCreate(void *f, const char *name, unsigned words)
                { n = words + (int)f + *name; return 1; }
                int main(void) { xTaskCreate(one, "one", 256); xTaskCreate(again, "one", 64); xTaskCreate(two, "two", n); return n; }""",
        }
        for name, source in cases.items():
            with self.subTest(name):
                head = self.link(name.replace(" ", "_"), a="""#define N __attribute__((noipa))
                    volatile unsigned n; void one(void *p) { for (;;) n++; } void two(void *p) { for (;;) n--; } """ + source)
                stacks = self.stacks(head, starter(str(head), [])[0])
                self.assertEqual({task: stacks[task][0] for task in ("one", "two")},
                                 {"one": 1024 if name == "same handle" else None, "two": None})

    def test_a_size_is_not_given_to_a_task_of_the_same_name(self):
        one = """static __attribute__((used)) void task(void *p) { volatile char b[%d]; for (;;) b[0]++; } int xTaskCreate(void *, const char *, unsigned);
            __attribute__((noinline)) int start%d(void) { return xTaskCreate(task, "", %d) + 1; }"""
        head = self.link("h", a=one % (8, 1, 100), b=one % (300, 2, 200), c="""volatile int n; int start1(void), start2(void);
            __attribute__((noipa)) int xTaskCreate(void *f, const char *name, unsigned words) { return n = (int)f + words; }
            int main(void) { return start1() + start2(); }""")
        stacks = self.stacks(head, starter(str(head), [])[0])
        self.assertEqual({name: budget for name, (budget, _) in stacks.items() if "task" in name},
                         {"a.c:task": 400, "b.c:task": 800})

    def test_a_weak_default_gives_way_to_the_definition_in_the_image(self):
        library = self.root / "lib.s"
        library.write_text(".syntax unified\n.thumb\n.text\n.global hook\n.thumb_func\n.type hook,%function\nhook: push {r0-r7,lr}\n"
                           " sub sp, #92\n add sp, #92\n pop {r0-r7,pc}\n.size hook,.-hook\n")
        head = self.compile("h", a="__attribute__((weak, noipa)) void hook(void) {} int main(void) { hook(); return 1; }")
        subprocess.run(["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-nostdlib", "-Wl,-emain", "a.o", str(library), "-o", "app.elf"],
                       cwd=head, check=True)
        self.assertEqual(self.entry(head).head.bytes, 8)
        depth = self.entry(head, config='libraries = ["app.elf"]\n' + MAIN).head
        self.assertEqual((depth.bytes, self.kinds(depth)), (8 + 36 + 92, set()))

    def test_vector_instructions_are_not_mistaken_for_calls(self):
        source = """void scale(float *restrict a, const float *restrict b, int n) { for (int i = 0; i < n; i++) a[i] = a[i] * b[i] + 1; }
            int main(void) { static float a[64], b[64]; scale(a, b, 64); return a[3]; }"""
        head = self.link("h", "-O3", ("-mfloat-abi=hard",), "cortex-m55", a=source)
        depth = self.entry(head, config='libraries = ["app.elf"]\n' + MAIN).head
        self.assertEqual(self.kinds(depth), set())

    def test_a_size_given_for_unknown_code_may_include_the_fpu(self):
        fpu = "-mfpu=fpv4-sp-d16", "-mfloat-abi=hard"
        entry = '[[entry]]\nname = "task"\noverhead = 80\nfpu_overhead = 136\n[assume.%s]\nstack = %d\n'
        head = self.compile("h", extra=fpu, a="""extern void (*hook)(void); __attribute__((noipa)) void known(void) {}
            __attribute__((noipa)) void step(void) { hook(); known(); } void task(void) { for (;;) { step(); known(); } }""")
        for name, stack, counted in ("step", 40, True), ("step", 0, False), ("known", 40, False):
            with self.subTest(name=name, stack=stack):
                depth = Analysis(load_build(head), parse_config(entry % (name, stack))).depth("task", 80, 136)
                self.assertEqual("FPU registers" in [s.label for s in depth.chain], counted)

    def test_init_prepares_for_the_first_use_of_the_fpu(self):
        fpu = "-mfpu=fpv4-sp-d16", "-mfloat-abi=hard"
        for extra, expected in (fpu, True), (("-mfloat-abi=soft",), False):
            with self.subTest(expected):
                head = self.link(f"h{expected}", extra=extra, a="""volatile int n; __attribute__((noipa)) void xTaskCreate(void *f, char *s, int d) { n = d; }
                    void job(void *p) { for (;;) n++; } int main(void) { xTaskCreate(job, 0, n); return 0; }""")
                self.assertEqual("\nfpu_overhead = 136" in starter(str(head), [])[0], expected)

    def test_init_writes_a_name_once(self):
        header = """static __attribute__((noinline, used)) void helper(int x) { volatile char b[%d]; b[0] = x; }
            static __attribute__((noinline, used)) void my_assert(int x) { for (;;) helper(x); }"""
        head = self.root / "h"
        head.mkdir()
        (head / "shared.h").write_text(header % 8)
        for name in "a", "b":
            calls = "".join(f"void {name}{n}(int x) {{ if (x > {n}) my_assert(x); }}" for n in range(4))
            (head / f"{name}.c").write_text(f'#include "shared.h"\n{calls}static __attribute__((used)) void unused(void) {{}}')
            subprocess.run(["arm-none-eabi-gcc", "-mcpu=cortex-m4", "-mthumb", "-Os", "-c", "-fstack-usage", "-fcallgraph-info=su",
                            f"{name}.c"], cwd=head, check=True)
        text = starter(str(head), [])[0]
        parse_config(text)
        parse_config(text.replace("# [assume", "[assume").replace("# stack = 0", "stack = 0"))

    def test_different_causes_of_fpu_registers_are_told_apart(self):
        source = """volatile float x; volatile int n; __attribute__((noipa)) void one(void) { %s; } __attribute__((noipa)) void two(void) { %s; }
            void first(void) { for (;;) one(); } void second(void) { for (;;) two(); }"""
        fpu = "-mfpu=fpv4-sp-d16", "-mfloat-abi=hard"
        base, head = (self.compile(name, extra=fpu, a=source % (body, body)) for name, body in (("b", "n++"), ("h", "x *= 3")))
        config = "".join(f'[[entry]]\nname = "{name}"\noverhead = 80\nfpu_overhead = 136\n' for name in ("first", "second"))
        text = markdown(compare(base, head, parse_config(config)))
        self.assertIn("because `one` uses the FPU", text)
        self.assertIn("because `two` uses the FPU", text)

    def test_debug_information_alone_is_not_an_image(self):
        head = self.link("h", extra=("-g",), a="int main(void) { return 1; }")
        subprocess.run(["arm-none-eabi-objcopy", "--only-keep-debug", "app.elf", "app.debug"], cwd=head, check=True)
        with self.assertRaisesRegex(StackDiffError, "only debug information"):
            compare(None, head, parse_config('libraries = ["app.debug"]\n' + MAIN))
        self.assertIn('libraries = ["app.elf"]', starter(str(head), [])[0])


if __name__ == "__main__":
    unittest.main()
