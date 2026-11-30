"""The two live checks of ``validate --probe``: ``launch_plan`` and ``retro_list``.

Each calls a sibling once, read-only, and starts no session: ``claude-session start --dry-run``
prints the plan and ``session-audit retro list --json --limit 1`` prints one row. They find a
sibling change that breaks a field this tool reads (docs/interface.md, validate). Nothing a
sibling prints is echoed: failures are the fixed reasons of ``draft.LaunchGate`` and
``retro_list_mismatch``. The plan check's placeholder files live in a private temporary
directory (0700) and never touch the state directory, so ``validate`` stays read-only.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

from . import draft, parse, retro, validatechecks
from .statedir import StateDir

LIST_ARGV = ["retro", "list", "--json", "--limit", "1"]


def _private_state() -> tuple[StateDir, str, str]:
    root = tempfile.mkdtemp(prefix="self-improve-probe-")  # 0700
    scratch = os.path.join(root, "tmp")
    os.mkdir(scratch, 0o700)
    return StateDir(Path(root)), root, scratch


@validatechecks.check("launch_plan")
def check_launch_plan(ctx: validatechecks.Context) -> validatechecks.Result:
    cfg = ctx.config()
    pre = draft.skill_preflight(cfg, draft.check_skill_flag(None, cfg))
    profile = draft.read_profile(draft.profile_path(cfg, pre), bundled=pre.bundled)
    launch = draft.launch_of(cfg, pre, profile)
    state, root, scratch = _private_state()
    try:
        draft.LaunchGate(launch, state).start_plan()
    finally:
        for path in (scratch, root):
            with contextlib.suppress(OSError):
                os.rmdir(path)
    return validatechecks.passed("launch_plan")


def _mismatch() -> validatechecks.Result:
    return validatechecks.failed(
        "retro_list",
        "retro_list_mismatch",
        "session-audit retro list does not match the pinned schema.",
    )


@validatechecks.check("retro_list")
def check_retro_list(_ctx: validatechecks.Context) -> validatechecks.Result:
    result = retro._call(LIST_ARGV, timeout=retro.CALL_TIMEOUT, max_bytes=retro.LIST_MAX_BYTES)
    if result.timed_out or result.truncated or result.returncode != 0:
        raise retro._failed("session_audit_error")
    try:
        document = retro._document(result, max_bytes=retro.LIST_MAX_BYTES)
        rows = retro._array(retro._field(document, "retros"), 0, 1)
        retro._need(isinstance(retro._field(document, "truncated"), bool))
        for row in rows:
            retro._need(isinstance(row, dict))
            retro._matching(retro._field(row, "key"), retro._SHA256)
            retro._need(isinstance(retro._field(row, "superseded"), bool))
    except (retro._Mismatch, parse.ParseError):
        return _mismatch()
    return validatechecks.passed("retro_list", None if rows else "no_rows")
