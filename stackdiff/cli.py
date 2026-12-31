import argparse
import json
import os
import sys
from pathlib import Path

from . import StackDiffError, __version__
from .analyze import Analysis
from .config import Config, load_config
from .diff import compare
from .init import starter
from .library import load
from .render import as_json, markdown


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stackdiff",
        description="Compare worst-case stack usage between two GCC Cortex-M builds.",
        epilog="Exit status: 0 ok, 1 policy violated, 2 bad input.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    def libraries(command):
        command.add_argument("--library", action="append", default=[], metavar="FILE",
                             help="libc.a, firmware.elf, ...: measure functions without compiler data here")

    def outputs(command):
        command.add_argument("-c", "--config", default="stackdiff.toml")
        libraries(command)
        command.add_argument("--markdown", metavar="FILE", help="write Markdown here instead of stdout")
        command.add_argument("--json", metavar="FILE", help="also write JSON here")

    diff = commands.add_parser("diff", help="compare two build directories")
    diff.add_argument("base")
    diff.add_argument("head")
    outputs(diff)
    report = commands.add_parser("report", help="analyse one build directory")
    report.add_argument("build")
    outputs(report)
    init = commands.add_parser("init", help="write a first stackdiff.toml for a build")
    init.add_argument("build")
    init.add_argument("-o", "--output", default="stackdiff.toml", metavar="FILE")
    libraries(init)
    roots = commands.add_parser("roots", help="list functions nobody calls: candidate entry points")
    roots.add_argument("build")
    roots.add_argument("-c", "--config", help="optional, for its assume, exclude and libraries settings")
    libraries(roots)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "init":
            if Path(args.output).exists():
                raise StackDiffError(f"{args.output} already exists")
            text, summary = starter(args.build, [str(Path(path).resolve()) for path in args.library])
            Path(args.output).write_text(text, "utf-8")
            print(f"wrote {args.output}: {summary}")
            return 0
        config = load_config(args.config) if args.config else Config()
        config.libraries += [str(Path(path).resolve()) for path in args.library]
        if args.command == "roots":
            analysis = Analysis(load(args.build, config), config)
            rows = []
            for function in analysis.roots():
                unknown = " + ?" if analysis.unknowns([function.id]) else ""
                rows.append((analysis.best[function.id][0], unknown, function.label, function.path))
            for size, unknown, label, location in sorted(rows, key=lambda r: (-r[0], r[2])):
                print(f"{size:6d}{unknown:4s}  {label}  {location}")
            return 0
        base, head = (args.base, args.head) if args.command == "diff" else (None, args.build)
        report = compare(base, head, config)
        text = markdown(report)
        if args.json:
            Path(args.json).write_text(json.dumps(as_json(report), indent=2) + "\n", "utf-8")
        if args.markdown:
            Path(args.markdown).write_text(text, "utf-8")
        else:
            print(text)
        return int(report.failed)
    except BrokenPipeError:  # stackdiff roots build | head
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except (StackDiffError, OSError) as error:
        print(f"stackdiff: {error}", file=sys.stderr)
        return 2
