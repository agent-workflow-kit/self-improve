"""Shared engine of the fake sibling tools (a test helper, not a copy of any sibling's code).

A fake reads a script (JSON, path in ``SELF_IMPROVE_FAKE_CONFIG``, written by
``tests/fakes.py``) that maps ``"<tool>:<step>"`` to a spec or a list of specs, and records
every call as a JSON line in the script's ``log``. Default documents are valid against the
schemas pinned in ``schemas/pinned/``.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import time
from typing import Any

CONFIG_ENV = "SELF_IMPROVE_FAKE_CONFIG"
TS = "2026-01-01T00:00:00Z"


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


def respond(tool: str, step: str, argv: list[str], default_doc: Any, stdin: str = "") -> int:
    """Log the call, apply the scripted spec and print the document; return the exit code."""
    config = load_config()
    spec = pick_spec(config, tool, step, record(config, tool, step, argv, stdin))
    if spec.get("delay"):
        time.sleep(float(spec["delay"]))
    if spec.get("stderr"):
        sys.stderr.write(spec["stderr"])
    code = int(spec.get("exit", 0))
    if "raw" in spec:
        sys.stdout.write(spec["raw"])
    elif default_doc is not None and ("doc" in spec or code == 0):
        sys.stdout.write(json.dumps(deep_merge(default_doc, spec.get("doc", {})), indent=2) + "\n")
    sys.stdout.flush()
    return code


def flag_value(argv: list[str], flag: str, default: str | None = None) -> str | None:
    for i, arg in enumerate(argv[:-1]):
        if arg == flag:
            return argv[i + 1]
    return default
