"""stackdiff.toml: entry points, budgets, policy and user-supplied facts."""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import StackDiffError

FAIL_CHOICES = ("budget", "growth", "unknown")


IMAGE = "image"  # budget = "image": the size each build gives the stack of this task
MEASURED = "measured"  # frame = "measured": what the machine code shows is right


@dataclass
class Entry:
    name: str
    budget: int | str | None = None
    overhead: int | None = None  # None: what the RTOS needs with budget = "image", else 0
    fpu_overhead: int | None = None  # added when the code reached from here uses the FPU


@dataclass
class Assumption:
    stack: int | None = None
    frame: int | str | None = None
    calls: list[str] | None = None
    recursion: int | None = None


@dataclass
class Config:
    entries: list[Entry] = field(default_factory=list)
    assume: dict[str, Assumption] = field(default_factory=dict)
    exclude: list[str] = field(default_factory=list)
    libraries: list[str] = field(default_factory=list)
    fail_on: list[str] = field(default_factory=lambda: ["budget"])
    growth_bytes: int = 0
    origin: str = ""  # where the entries come from, when there is no config file


def _check_keys(table, allowed: set[str], where: str) -> None:
    if not isinstance(table, dict):
        raise StackDiffError(f"{where} must be a table")
    if extra := sorted(set(table) - allowed):
        raise StackDiffError(f"unknown key in {where}: {', '.join(extra)}")


def _size(table: dict, key: str, where: str, default=None, minimum: int = 0):
    value = table.get(key, default)
    if value is default:
        return default
    if type(value) is not int or value < minimum:
        raise StackDiffError(f"{where}: '{key}' must be an integer >= {minimum}")
    return value


def _names(table: dict, key: str, where: str, default):
    value = table.get(key, default)
    if value is not default and not (
        isinstance(value, list) and all(isinstance(item, str) for item in value)
    ):
        raise StackDiffError(f"{where}: '{key}' must be a list of strings")
    return value


def parse_config(text: str) -> Config:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise StackDiffError(f"invalid config: {error}") from None
    _check_keys(raw, {"entry", "assume", "exclude", "libraries", "policy"}, "config")
    config = Config(exclude=_names(raw, "exclude", "config", []),
                    libraries=_names(raw, "libraries", "config", []))

    entries = raw.get("entry", [])
    if not isinstance(entries, list):
        raise StackDiffError("entry points are written as [[entry]]")
    for item in entries:
        _check_keys(item, {"name", "budget", "overhead", "fpu_overhead"}, "[[entry]]")
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise StackDiffError("every [[entry]] needs a name")
        if any(entry.name == name for entry in config.entries):
            raise StackDiffError(f"entry '{name}' is listed twice")
        where = f"entry '{name}'"
        config.entries.append(
            Entry(name, IMAGE if item.get("budget") == IMAGE else _size(item, "budget", where),
                  _size(item, "overhead", where), _size(item, "fpu_overhead", where))
        )

    if not config.libraries and any(entry.budget == IMAGE for entry in config.entries):
        raise StackDiffError("budget = \"image\" needs the linked ELF in 'libraries'")

    assume = raw.get("assume", {})
    _check_keys(assume, set(assume) if isinstance(assume, dict) else set(), "[assume]")
    for name, item in assume.items():
        where = f"assume '{name}'"
        _check_keys(item, {"stack", "frame", "calls", "recursion"}, where)
        if "stack" in item and len(item) > 1:
            raise StackDiffError(f"{where}: 'stack' already covers everything below the function")
        config.assume[name] = Assumption(
            _size(item, "stack", where),
            MEASURED if item.get("frame") == MEASURED else _size(item, "frame", where),
            _names(item, "calls", where, None),
            _size(item, "recursion", where, None, 1),
        )

    policy = raw.get("policy", {})
    _check_keys(policy, {"fail_on", "growth_bytes"}, "[policy]")
    config.fail_on = _names(policy, "fail_on", "[policy]", ["budget"])
    if bad := sorted(set(config.fail_on) - set(FAIL_CHOICES)):
        raise StackDiffError(f"[policy]: fail_on accepts {', '.join(FAIL_CHOICES)}; got {', '.join(bad)}")
    config.growth_bytes = _size(policy, "growth_bytes", "[policy]", 0)
    return config


def load_config(path: str | Path) -> Config:
    try:
        return parse_config(Path(path).read_text("utf-8"))
    except FileNotFoundError:
        raise StackDiffError(f"no config at {path}; 'stackdiff init BUILD' writes a first one") from None
    except (OSError, UnicodeDecodeError) as error:
        raise StackDiffError(f"cannot read config {path}: {error}") from None
