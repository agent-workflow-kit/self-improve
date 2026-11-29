"""Shared engine of the fake sibling tools (a test helper, not a copy of any sibling's code).

A fake reads a script (JSON, path in ``SELF_IMPROVE_FAKE_CONFIG``, written by
``tests/fakes.py``) that maps ``"<tool>:<step>"`` to a spec or a list of specs, and records
every call as a JSON line in the script's ``log``, before it answers and also when it rejects
the call. Default documents are valid against the schemas pinned in ``schemas/pinned/``.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import time
from collections.abc import Callable
from typing import Any

CONFIG_ENV = "SELF_IMPROVE_FAKE_CONFIG"
TS = "2026-01-01T00:00:00Z"
REJECTED = "rejected"
"""The step name logged for a call whose argv the fake refuses (a usage error)."""


class Usage(Exception):
    """The call's argv breaks the tool's grammar; the message never repeats argument text."""


def deep_merge(base: Any, over: Any) -> Any:
    if isinstance(base, dict) and isinstance(over, dict):
        merged = dict(base)
        for key, value in over.items():
            merged[key] = deep_merge(base.get(key), value) if key in base else copy.deepcopy(value)
        return merged
    return copy.deepcopy(over)


def load_config() -> dict[str, Any]:
    path = os.environ.get(CONFIG_ENV)
    if not path:
        return {"log": None, "steps": {}}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def pick_spec(config: dict[str, Any], tool: str, step: str, call_index: int) -> dict[str, Any]:
    spec = config["steps"].get(f"{tool}:{step}", {})
    if isinstance(spec, list):
        return spec[min(call_index, len(spec) - 1)]
    return spec


def record(config: dict[str, Any], tool: str, step: str, argv: list[str], stdin: str) -> int:
    """Append the call to the log and return how many earlier calls had the same step."""
    log = config.get("log")
    if not log:
        return 0
    earlier = 0
    if os.path.exists(log):
        with open(log, encoding="utf-8") as fh:
            earlier = sum(
                1
                for line in fh
                if line.strip()
                and json.loads(line)["tool"] == tool
                and json.loads(line)["step"] == step
            )
    row = {"tool": tool, "step": step, "argv": argv, "stdin": stdin}
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    return earlier


def begin(tool: str, step: str, argv: list[str], stdin: str = "") -> dict[str, Any]:
    """Log the call and return the scripted spec for it (``{}`` when unscripted)."""
    config = load_config()
    return pick_spec(config, tool, step, record(config, tool, step, argv, stdin))


def emit(
    spec: dict[str, Any],
    default_doc: Any,
    *,
    default_exit: int = 0,
    text: str | None = None,
    failure: Callable[[int], Any] | None = None,
    check: Callable[[int, Any], str | None] | None = None,
) -> tuple[int, Any]:
    """Apply ``spec`` and print the answer; return ``(exit code, document printed or None)``.

    On exit 0 the answer is ``default_doc`` (or ``text``) with the spec's ``doc`` merged in. On any
    other exit it is ``failure(code)``, the document the real tool prints for that exit (``None``
    when it prints none), with ``doc`` merged in. ``raw`` replaces stdout verbatim. ``check``
    may veto the final document and code (a message makes the fake refuse the script, exit 99).
    """
    if spec.get("delay"):
        time.sleep(float(spec["delay"]))
    code = int(spec.get("exit", default_exit))
    if "raw" in spec:
        doc = None
    elif code == default_exit:
        doc = default_doc if "doc" not in spec else deep_merge(default_doc, spec["doc"])
    else:
        base = failure(code) if failure is not None else None
        if "doc" in spec:
            base = deep_merge(default_doc if base is None else base, spec["doc"])
        doc = base
    if check is not None and "raw" not in spec:
        problem = check(code, doc)
        if problem:
            sys.stderr.write(f"fake: inconsistent script: {problem}\n")
            return 99, None
    if spec.get("stderr"):
        sys.stderr.write(spec["stderr"])
    if "raw" in spec:
        sys.stdout.write(spec["raw"])
    elif doc is not None:
        sys.stdout.write(json.dumps(doc, indent=2) + "\n")
    elif text is not None and code == default_exit:
        sys.stdout.write(text + "\n")
    sys.stdout.flush()
    return code, doc


def reject(tool: str, argv: list[str], stdin: str, message: str, envelope: Any) -> int:
    """Log a refused call, then print the usage error (the envelope on stdout with ``--json``)."""
    begin(tool, REJECTED, argv, stdin)
    if "--json" in argv:
        sys.stdout.write(json.dumps(envelope, indent=2) + "\n")
    else:
        sys.stderr.write(f"usage error: {message}\n")
    sys.stdout.flush()
    return 2


def parse_args(
    argv: list[str], values: set[str], flags: set[str]
) -> tuple[dict[str, list[str]], list[str]]:
    """Split ``argv`` into ``({flag: [values]}, positionals)``; reject what is not allowed."""
    given: dict[str, list[str]] = {}
    positional: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1
        if not arg.startswith("--") or arg == "--":
            positional.append(arg)
            continue
        name, eq, inline = arg.partition("=")
        if name in values:
            if eq:
                given.setdefault(name, []).append(inline)
            elif i < len(argv):
                given.setdefault(name, []).append(argv[i])
                i += 1
            else:
                raise Usage("a flag is missing its value")
        elif name in flags and not eq:
            given.setdefault(name, [])
        else:
            raise Usage("unknown flag")
    return given, positional


def flag_value(argv: list[str], flag: str, default: str | None = None) -> str | None:
    for i, arg in enumerate(argv[:-1]):
        if arg == flag:
            return argv[i + 1]
    return default
