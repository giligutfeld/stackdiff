import argparse
import json
import os
import sys
from pathlib import Path

from . import StackDiffError, __version__
from .analyze import Analysis
from .config import Config, load_config
from .diff import compare
from .init import automatic, starter
from .library import load
from .render import as_json, markdown


_CONFIG = "stackdiff.toml"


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
        command.add_argument("-c", "--config", help="default: stackdiff.toml; without one, main, tasks and interrupt handlers "
                             "are found in the linked image")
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
    init.add_argument("-o", "--output", default=_CONFIG, metavar="FILE")
    libraries(init)
    roots = commands.add_parser("roots", help="list functions nobody calls: candidate entry points")
    roots.add_argument("build")
    roots.add_argument("-c", "--config", help="optional, for its assume, exclude and libraries settings")
    libraries(roots)
    return parser


def _libraries(paths: list[str], root: str) -> list[str]:
    """Files of a build are named from its directory, so that each build uses its own."""
    result, root = [], Path(root).resolve()
    for path in paths:
        full = Path(path).resolve()
        inside = full.relative_to(root) if full.is_relative_to(root) else Path(path)
        result.append(inside.as_posix() if (root / inside).is_file() else str(full))
    return result


def _show(text: str) -> None:
    """Print to an output that may be closed early: stackdiff report build | head."""
    try:
        print(text, flush=True)
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "init":
            if Path(args.output).exists():
                raise StackDiffError(f"{args.output} already exists")
            text, summary = starter(args.build, _libraries(args.library, args.build))
            Path(args.output).write_text(text, "utf-8")
            _show(f"wrote {args.output}: {summary}")
            return 0
        build = args.head if args.command == "diff" else args.build
        libraries = _libraries(args.library, build)
        path = args.config or (_CONFIG if args.command != "roots" and Path(_CONFIG).exists() else None)
        analysis = None
        if path or args.command == "roots":
            config = load_config(path) if path else Config()
            config.libraries += libraries
        else:
            config, analysis = automatic(build, libraries)
        if args.command == "roots":
            analysis = Analysis(load(args.build, config), config)
            rows = []
            for function in analysis.roots():
                unknown = " + ?" if analysis.unknowns([function.id]) else ""
                rows.append((analysis.best[function.id][0], unknown, function.label, function.path))
            _show("\n".join(f"{size:6d}{unknown:4s}  {label}  {location}"
                            for size, unknown, label, location in sorted(rows, key=lambda r: (-r[0], r[2]))))
            return 0
        report = compare(args.base if args.command == "diff" else None, build, config, analysis)
        text = markdown(report)
        if args.json:
            Path(args.json).write_text(json.dumps(as_json(report), indent=2) + "\n", "utf-8")
        if args.markdown:
            Path(args.markdown).write_text(text, "utf-8")
        else:
            _show(text)
        return int(report.failed)
    except (StackDiffError, OSError) as error:
        print(f"stackdiff: {error}", file=sys.stderr)
        return 2
