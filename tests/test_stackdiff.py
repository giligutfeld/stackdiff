"""Hand-computed cases. Frames are written in the .ci text, so no compiler is needed,
except for ObjectTests, which are skipped without arm-none-eabi-gcc."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from stackdiff import StackDiffError  # noqa: E402
from stackdiff.build import load_build  # noqa: E402
from stackdiff.ci import parse_ci  # noqa: E402
from stackdiff.cli import main  # noqa: E402
from stackdiff.config import parse_config  # noqa: E402
from stackdiff.diff import compare  # noqa: E402
from stackdiff.render import as_json, markdown  # noqa: E402

MAIN = '[[entry]]\nname = "main"\n'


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

    def test_stale_assumption_warns(self):
        head = self.build("h", a=ci({"main": 8}, ""))
        report = compare(None, head, parse_config(MAIN + "[assume.gone]\nstack = 1\n"))
        self.assertTrue(any("gone" in w for w in report.warnings))


class DiffTests(Case):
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
    def compile(self, name: str, cpu: str = "cortex-m4", **sources: str) -> Path:
        folder = self.root / name
        folder.mkdir()
        for file, text in sources.items():
            suffix = ".S" if file.startswith("asm") else ".c"
            (folder / (file + suffix)).write_text(text + "\n")
            subprocess.run(["arm-none-eabi-gcc", f"-mcpu={cpu}", "-mthumb", "-Os", "-fstack-usage", "-w",
                            "-fcallgraph-info=su", "-c", file + suffix], cwd=folder, check=True)
        return folder

    def test_assembly_hidden_from_the_compiler_is_flagged(self):
        cases = {
            "inline": 'int main(void) { __asm volatile("sub sp, #64\\n add sp, #64"); return 0; }',
            "naked": '__attribute__((naked)) int main(void) { __asm("push {r0-r7}\\n pop {r0-r7}\\n bx lr"); }',
            "msp": 'int main(void) { __asm volatile("msr msp, r0"); return 0; }',
        }
        for name, source in cases.items():
            with self.subTest(name):
                self.assertEqual(self.kinds(self.entry(self.compile(name, a=source)).head), {"assembly"})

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


if __name__ == "__main__":
    unittest.main()
