"""``validate``: offline checks; ``--probe`` adds live ones.

The checks live in ``validatechecks`` (one registry entry each). The one check that reads the
retro reader's constants, ``session_audit``, is registered here.
"""

from __future__ import annotations

import argparse
import unicodedata
from typing import Any

from .. import draft, retro, validatechecks
from .base import CONFIG, Command, Invocation


def configure(parser: argparse.ArgumentParser, _common: argparse.ArgumentParser) -> None:
    parser.add_argument("--probe", action="store_true", help="add live checks")


@validatechecks.check("session_audit")
def _check_session_audit(_ctx: validatechecks.Context) -> validatechecks.Result:
    retro.check_version()
    return validatechecks.passed("session_audit")


def _dotted(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


# TODO(#41): `--probe` registers the launch_plan (LaunchGate.start_plan, once) and retro_list
# checks with @validatechecks.check; TODO(#34): weaker_apply_guarantee is one @warning rule.


def document(report: validatechecks.Report) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "ok": report.first_failure is None,
        "checks": [{"name": r.name, "ok": r.ok, "reason": r.reason} for r in report.results],
        "warnings": report.warnings,
        "unicode_version": unicodedata.unidata_version,
        "pinned": {
            "claude_session": _dotted(draft.MIN_VERSION),
            "session_audit": _dotted(retro.MIN_VERSION),
        },
    }
    first = report.first_failure
    if first is not None:
        doc["error"] = {"code": first.code, "message": first.message or "A check failed."}
    return doc


def run(inv: Invocation) -> int:
    ctx = validatechecks.Context(
        config_path=getattr(inv.args, "config", None), probe=bool(inv.args.probe)
    )
    report = validatechecks.run(ctx)
    doc = document(report)
    code = report.exit_code
    if inv.json:
        inv.emit(doc)
        return code
    for result in report.results:
        mark = "ok  " if result.ok else "FAIL"
        suffix = f" ({result.reason})" if result.reason else ""
        inv.say(f"{mark} {result.name}{suffix}")
    for name in report.warnings:
        inv.say(f"warning: {name}")
    inv.say(f"unicode {doc['unicode_version']}")
    inv.say(
        f"pinned claude-session {doc['pinned']['claude_session']}, "
        f"session-audit {doc['pinned']['session_audit']}"
    )
    if report.first_failure is not None:
        inv.note(f"validate: {doc['error']['code']}: {doc['error']['message']}")
    return code


COMMAND = Command(
    name="validate",
    help="check the config, state directory and dependencies",
    order=110,
    configure=configure,
    run=run,
    flags=frozenset({CONFIG}),
    # --config is accepted without --probe only.
    config_allowed=lambda args: not args.probe,
)
