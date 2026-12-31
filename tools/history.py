#!/usr/bin/env python3
"""Replay a project's history and list the commits that changed stack usage.

    tools/history.py REPO -c stackdiff.toml --build 'make -C "$SRC" ...' -n 100 --path src/

The build command runs in an empty directory with $SRC pointing at the checked
out commit, and must leave its .ci and .o files there. REPO itself is untouched.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from stackdiff import StackDiffError  # noqa: E402
from stackdiff.build import load_build  # noqa: E402
from stackdiff.config import load_config  # noqa: E402
from stackdiff.diff import compare  # noqa: E402
from stackdiff.render import as_json, markdown  # noqa: E402


def present(config, *builds):
    """The entry points that exist in at least one of the builds: a long history adds and removes some."""
    loaded = [load_build(b) for b in builds]
    return replace(config, entries=[e for e in config.entries if any(b.find(e.name) for b in loaded)])


def git(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("repo")
    parser.add_argument("-c", "--config", required=True)
    parser.add_argument("--build", required=True)
    parser.add_argument("-n", "--count", type=int, default=50)
    parser.add_argument("--out", help="directory for a Markdown and JSON report per changed commit")
    parser.add_argument("--path", dest="paths", nargs="+", default=[], help="only commits touching these paths")
    args = parser.parse_args()
    config = load_config(args.config)
    log = git(args.repo, "log", "--first-parent", f"-n{args.count}", "--format=%H%x09%cs%x09%s", "HEAD",
              "--", *args.paths)
    commits = [line.split("\t", 2) for line in log.splitlines()][::-1]
    totals = dict.fromkeys(("compared", "changed", "grew", "new unknowns", "build failed", "analysis failed",
                            "no entry point yet"), 0)
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp, "src")
        git(args.repo, "worktree", "add", "--detach", str(source), commits[0][0])
        try:
            previous = None
            for number, (commit, date, subject) in enumerate(commits):
                git(source, "checkout", "-q", "--force", commit)
                current = Path(temp, f"build{number}")
                current.mkdir()
                env = {**os.environ, "SRC": str(source)}
                result = subprocess.run(args.build, shell=True, cwd=current, env=env, capture_output=True, text=True)
                if result.returncode:
                    totals["build failed"] += 1
                    print(f"{commit[:9]} {date} build failed: {result.stderr.strip().splitlines()[:1]}", flush=True)
                    shutil.rmtree(current)
                    continue
                if previous:
                    try:
                        here = present(config, previous, current)
                        if not here.entries:
                            totals["no entry point yet"] += 1
                            shutil.rmtree(previous)
                            previous = current
                            continue
                        report = compare(previous, current, here)
                    except StackDiffError as error:
                        totals["analysis failed"] += 1
                        print(f"{commit[:9]} {date} {error}")
                    else:
                        totals["compared"] += 1
                        changed = [e for e in report.entries if e.status != "unchanged"
                                   and (e.delta or e.new_unknowns or e.delta is None)]
                        totals["changed"] += bool(changed)
                        totals["grew"] += any((e.delta or 0) > 0 for e in changed)
                        totals["new unknowns"] += any(e.new_unknowns for e in changed)
                        if changed:
                            print(f"{commit[:9]} {date} {subject[:70]}")
                        for entry in changed:
                            causes = ", ".join(f"{c.label} {c.delta:+d}" for c in entry.causes[:4])
                            before = entry.base.bytes if entry.base else "-"
                            after = entry.head.bytes if entry.head else "-"
                            extra = "".join(f" new:{f.unknown.kind}({f.unknown.function})"
                                            for f in entry.new_unknowns[:3])
                            print(f"    {entry.entry.name}: {before} -> {after}  [{causes}]{extra}")
                        if changed and args.out:
                            Path(args.out).mkdir(parents=True, exist_ok=True)
                            Path(args.out, f"{commit[:9]}.md").write_text(markdown(report))
                            Path(args.out, f"{commit[:9]}.json").write_text(json.dumps(as_json(report), indent=2))
                    shutil.rmtree(previous)
                    sys.stdout.flush()
                previous = current
        finally:
            git(args.repo, "worktree", "remove", "--force", str(source))
    print(", ".join(f"{k}: {v}" for k, v in totals.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
