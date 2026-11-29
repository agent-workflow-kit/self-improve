"""Only gateway.py may run subprocesses, read the home, the clock or the terminal."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "self_improve"
GATEWAY = "gateway.py"

BANNED_MODULES = {"subprocess", "pwd", "pty", "pexpect"}
BANNED_CALLS = {
    "os.getlogin", "os.system", "os.popen", "os.fork", "os.forkpty", "os.posix_spawn",
    "os.posix_spawnp", "os.execv", "os.execve", "os.execvp", "os.execvpe", "os.execl",
    "os.execle", "os.execlp", "os.execlpe", "time.time", "time.time_ns", "time.monotonic",
    "datetime.now", "datetime.utcnow", "datetime.datetime.now", "datetime.datetime.utcnow",
    "date.today", "datetime.date.today", "Path.home", "pathlib.Path.home",
    "os.path.expanduser", "os.path.expandvars",
}  # fmt: skip
BANNED_METHODS = {"expanduser"}
BANNED_STRINGS = ("/dev/tty",)


def _dotted(node: ast.AST) -> str | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def violations_in(source: str, label: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        where = f"{label}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Import):
            found += [
                f"{where} imports {a.name}"
                for a in node.names
                if a.name.split(".")[0] in BANNED_MODULES
            ]
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in BANNED_MODULES:
                found.append(f"{where} imports from {node.module}")
            for alias in node.names:
                if f"{root}.{alias.name}" in BANNED_CALLS:
                    found.append(f"{where} imports {root}.{alias.name}")
        elif isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name in BANNED_CALLS:
                found.append(f"{where} calls {name}")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in BANNED_METHODS:
                found.append(f"{where} calls .{node.func.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found += [f"{where} mentions {s}" for s in BANNED_STRINGS if s in node.value]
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


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess",
        "import subprocess as sp",
        "from subprocess import run",
        "import pwd",
        "import os\nos.getlogin()",
        "import os\nos.system('x')",
        "open('/dev/tty')",
        "import time\ntime.time()",
        "import datetime\ndatetime.datetime.now()",
        "from pathlib import Path\nPath.home()",
        "from pathlib import Path\nPath('~').expanduser()",
    ],
)
def test_the_checker_catches_each_kind_of_violation(tmp_path: Path, source: str) -> None:
    (tmp_path / "other.py").write_text(source)
    assert find_violations(tmp_path), source


def test_the_checker_catches_a_deliberate_import_outside_the_gateway(tmp_path: Path) -> None:
    (tmp_path / "gateway.py").write_text("import subprocess\n")
    (tmp_path / "sneaky.py").write_text("import subprocess\n")
    assert find_violations(tmp_path) == ["sneaky.py:1 imports subprocess"]
