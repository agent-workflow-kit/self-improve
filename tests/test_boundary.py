"""Only gateway.py may run subprocesses, read the home, the clock or the terminal.

The checker resolves import aliases (``import datetime as dt``, ``from os.path import
expanduser``, ``P = Path``) before matching, so renaming does not hide a banned call. It is a
tripwire against accidents, not a sandbox: it cannot see through ``getattr`` tricks, ``eval`` or
text built at run time.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "self_improve"
GATEWAY = "gateway.py"

BANNED_MODULES = {"subprocess", "pwd", "pty", "pexpect", "multiprocessing", "ctypes"}
BANNED_CALLS = {
    "os.getlogin", "os.system", "os.popen", "os.fork", "os.forkpty",
    "os.posix_spawn", "os.posix_spawnp",
    "os.execv", "os.execve", "os.execvp", "os.execvpe",
    "os.execl", "os.execle", "os.execlp", "os.execlpe",
    "os.spawnv", "os.spawnve", "os.spawnvp", "os.spawnvpe",
    "os.spawnl", "os.spawnle", "os.spawnlp", "os.spawnlpe",
    "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell",
    "getpass.getuser",
    "time.time", "time.time_ns", "time.monotonic", "time.monotonic_ns",
    "time.localtime", "time.gmtime", "time.clock_gettime", "time.clock_gettime_ns",
    "datetime.datetime.now", "datetime.datetime.utcnow", "datetime.datetime.today",
    "datetime.date.today",
    "pathlib.Path.home", "os.path.expanduser", "os.path.expandvars",
}  # fmt: skip
BANNED_METHODS = {"expanduser"}
BANNED_STRINGS = ("/dev/tty",)
IMPORTERS = {"__import__", "importlib.import_module"}
OPENERS = {"open", "io.open", "os.open"}
ENV_READERS = {"os.getenv", "os.environ.get"}
ENV_MAPPING = "os.environ"
HOME_KEY = "HOME"


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Map every locally bound name to the dotted name it stands for (scopes are ignored)."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    aliases[a.asname] = a.name
                else:
                    root = a.name.split(".")[0]
                    aliases[root] = root
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for a in node.names:
                aliases[a.asname or a.name] = f"{node.module}.{a.name}"
    for node in ast.walk(tree):  # simple renames: P = Path, f = os.system
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], _dotted(node.value)
            if isinstance(target, ast.Name) and value is not None:
                head = value.split(".")[0]
                if head in aliases:
                    aliases[target.id] = _resolve(value, aliases)
    return aliases


def _resolve(dotted: str, aliases: dict[str, str]) -> str:
    head, _, rest = dotted.partition(".")
    if head in aliases:
        return aliases[head] + ("." + rest if rest else "")
    return dotted


def _name(node: ast.AST, aliases: dict[str, str]) -> str | None:
    dotted = _dotted(node)
    return None if dotted is None else _resolve(dotted, aliases)


def _text_pieces(node: ast.AST) -> str:
    """All literal text inside an expression (str, bytes, f-string parts), concatenated."""
    pieces = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Constant):
            if isinstance(sub.value, str):
                pieces.append(sub.value)
            elif isinstance(sub.value, bytes):
                pieces.append(sub.value.decode("latin-1"))
    return "".join(pieces)


def _is_home_key(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value in (HOME_KEY, HOME_KEY.encode())


def _call_violations(node: ast.Call, aliases: dict[str, str], where: str) -> list[str]:
    name = _name(node.func, aliases)
    first = node.args[0] if node.args else None
    found: list[str] = []
    if name is not None and name.split(".")[0] in BANNED_MODULES:
        found.append(f"{where} calls {name}")
    elif isinstance(node.func, ast.Attribute) and node.func.attr in BANNED_METHODS:
        found.append(f"{where} calls .{node.func.attr}")
    if name in IMPORTERS:
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            found.append(f"{where} imports a module by a computed name")
        elif first.value.split(".")[0] in BANNED_MODULES:
            found.append(f"{where} imports {first.value}")
    if name in OPENERS and first is not None:
        text = _text_pieces(first)
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            found.append(f"{where} opens a path that is not a plain string constant")
        elif "/dev/" in text and "tty" in text:
            found.append(f"{where} opens a terminal device")
    if name in ENV_READERS and first is not None and _is_home_key(first):
        found.append(f"{where} reads $HOME")
    return found


def violations_in(source: str, label: str) -> list[str]:
    tree = ast.parse(source)
    aliases = _aliases(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        where = f"{label}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Import):
            found += [
                f"{where} imports {a.name}"
                for a in node.names
                if a.name.split(".")[0] in BANNED_MODULES
            ]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0 and module.split(".")[0] in BANNED_MODULES:
                found.append(f"{where} imports from {module}")
            for alias in node.names:
                if alias.name == "*" and node.level == 0:
                    found.append(f"{where} star-imports {module}")
                elif node.level == 0 and f"{module}.{alias.name}" in BANNED_CALLS:
                    found.append(f"{where} imports {module}.{alias.name}")
        elif isinstance(node, ast.Call):
            found += _call_violations(node, aliases, where)
        elif isinstance(node, ast.Subscript):
            if _name(node.value, aliases) == ENV_MAPPING and _is_home_key(node.slice):
                found.append(f"{where} reads $HOME")
        elif isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            text = node.value if isinstance(node.value, str) else node.value.decode("latin-1")
            found += [f"{where} mentions {s}" for s in BANNED_STRINGS if s in text]
        if isinstance(node, (ast.Attribute, ast.Name)) and isinstance(node.ctx, ast.Load):
            name = _name(node, aliases)
            if name in BANNED_CALLS:
                found.append(f"{where} uses {name}")
    return found


def find_violations(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path.name == GATEWAY and path.parent == root:
            continue
        found += violations_in(path.read_text(encoding="utf-8"), str(path.relative_to(root)))
    return found


def test_no_module_other_than_the_gateway_crosses_the_boundary() -> None:
    assert find_violations(SRC) == []


EVASIONS = [
    "import subprocess",
    "import subprocess as sp",
    "from subprocess import run",
    "import pwd",
    "import multiprocessing",
    "from multiprocessing import Pool",
    "import ctypes",
    "import os\nos.getlogin()",
    "import os\nos.system('x')",
    "import os\nos.popen('x')",
    "import os\nos.spawnl(0, 'x')",
    "import os\nos.posix_spawn('x', [], {})",
    "import os as o\no.system('x')",
    "from os import system\nsystem('x')",
    "from os import system as s\ns('x')",
    "import os\nf = os.system\nf('x')",
    "import asyncio\nasyncio.create_subprocess_exec('x')",
    "import asyncio as a\na.create_subprocess_shell('x')",
    "import getpass\ngetpass.getuser()",
    "open('/dev/tty')",
    "open(b'/dev/tty')",
    "path = '/dev/' + 'tty'\nopen(path)",
    "import os\nos.open('/dev/' + 'tty', 0)",
    "name = 'tty'\nopen(f'/dev/{name}')",
    "open(some_path)",
    "import os\nos.open(some_path, 0)",
    "import time\ntime.time()",
    "import time as t\nt.time()",
    "from time import time\ntime()",
    "import time\ntime.localtime()",
    "import time\ntime.gmtime()",
    "import time\ntime.clock_gettime(0)",
    "import time\ntime.time_ns()",
    "import datetime\ndatetime.datetime.now()",
    "import datetime as dt\ndt.datetime.now()",
    "import datetime as dt\ndt.datetime.utcnow()",
    "import datetime as dt\ndt.datetime.today()",
    "import datetime as dt\ndt.date.today()",
    "from datetime import datetime as D\nD.now()",
    "from datetime import datetime\ndatetime.today()",
    "from pathlib import Path\nPath.home()",
    "from pathlib import Path as P\nP.home()",
    "import pathlib as pl\npl.Path.home()",
    "from pathlib import Path\nPath('~').expanduser()",
    "import os\nos.path.expanduser('~')",
    "from os.path import expanduser\nexpanduser('~')",
    "from os import path\npath.expanduser('~')",
    "import os.path as op\nop.expandvars('$HOME')",
    "import os\nos.environ['HOME']",
    "import os\nos.environ.get('HOME')",
    "import os\nos.getenv('HOME')",
    "from os import environ\nenviron['HOME']",
    "from os import environ\nenviron.get('HOME')",
    "from os import getenv\ngetenv('HOME', '/')",
    "__import__('subprocess')",
    "import importlib\nimportlib.import_module('pwd')",
    "from importlib import import_module\nimport_module('ctypes')",
    "__import__(name)",
    "from os import *",
]
CLEAN = [
    "import os\nos.path.join('a', 'b')",
    "import os\nos.environ.get('PATH')",
    "import os\nos.getenv('EDITOR')",
    "from os import environ\nenviron['LANG']",
    "import time\ntime.sleep(1)",
    "import datetime\ndatetime.timedelta(days=1)",
    "from datetime import datetime\ndatetime.fromisoformat('2026-01-01T00:00:00')",
    "from pathlib import Path\nPath('x').read_text()",
    "open('config.yaml')",
    "x = '/dev/null'",
    "import importlib\nimportlib.import_module('json')",
    "__import__('json')",
    "from . import gateway\ngateway.now()",
    "from .gateway import now\nnow()",
    "import json\njson.dumps({})",
]


@pytest.mark.parametrize("source", EVASIONS)
def test_the_checker_catches_each_kind_of_violation(tmp_path: Path, source: str) -> None:
    (tmp_path / "other.py").write_text(source)
    assert find_violations(tmp_path), source


@pytest.mark.parametrize("source", CLEAN)
def test_the_checker_leaves_ordinary_code_alone(tmp_path: Path, source: str) -> None:
    (tmp_path / "other.py").write_text(source)
    assert find_violations(tmp_path) == [], source


def test_the_checker_catches_a_deliberate_import_outside_the_gateway(tmp_path: Path) -> None:
    (tmp_path / "gateway.py").write_text("import subprocess\n")
    (tmp_path / "sneaky.py").write_text("import subprocess\n")
    assert find_violations(tmp_path) == ["sneaky.py:1 imports subprocess"]
