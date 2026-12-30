import argparse
import json
import sys
from pathlib import Path

from . import StackDiffError, __version__
from .analyze import Analysis
from .build import load_build
from .config import Config, load_config
from .diff import compare
from .library import suggest
from .render import as_json, markdown


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stackdiff",
        description="Compare worst-case stack usage between two GCC Cortex-M builds.",
        epilog="Exit status: 0 ok, 1 policy violated, 2 bad input.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    def outputs(command):
        command.add_argument("-c", "--config", default="stackdiff.toml")
        command.add_argument("--markdown", metavar="FILE", help="write Markdown here instead of stdout")
        command.add_argument("--json", metavar="FILE", help="also write JSON here")

    diff = commands.add_parser("diff", help="compare two build directories")
    diff.add_argument("base")
    diff.add_argument("head")
    outputs(diff)
    report = commands.add_parser("report", help="analyse one build directory")
    report.add_argument("build")
    outputs(report)
    roots = commands.add_parser("roots", help="list functions nobody calls: candidate entry points")
    roots.add_argument("build")
    roots.add_argument("-c", "--config", help="optional, for its assume and exclude settings")
    library = commands.add_parser(
        "library", help="measure C library functions a build uses and print [assume] entries for them")
    library.add_argument("build")
    library.add_argument("archives", nargs="+", metavar="ARCHIVE", help="libc.a, libgcc.a, ...")
    library.add_argument("-c", "--config", help="optional, for its exclude setting")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "roots":
            config = load_config(args.config) if args.config else Config()
            analysis = Analysis(load_build(args.build, config.exclude), config)
            rows = []
            for function in analysis.roots():
                unknown = " + ?" if analysis._unknowns([function.id]) else ""
                rows.append((analysis.best[function.id][0], unknown, function.label, function.path))
            for size, unknown, label, location in sorted(rows, key=lambda r: (-r[0], r[2])):
                print(f"{size:6d}{unknown:4s}  {label}  {location}")
            return 0
        if args.command == "library":
            config = load_config(args.config) if args.config else Config()
            print(suggest(load_build(args.build, config.exclude), args.archives))
            return 0
        config = load_config(args.config)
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
    except (StackDiffError, OSError) as error:
        print(f"stackdiff: {error}", file=sys.stderr)
        return 2
