"""The pieces of ``edit`` (docs/interface.md, edit, steps 7 to 13) that are not command wiring.

* ``read_instruction``: the reviewer's text from a file or standard input, bounded and checked
  (``prompt.check_instruction``) before anything else happens; a failure is exit 2 ``usage``
  with ``field: --prompt-file`` and a fixed message (never the text);
* ``launch_for``: the skill preflight, profile and launch of a resume (no ``start`` plan check:
  a resume is checked by ``LaunchGate.resume_plan``);
* ``stored_session``: the kept session's directory from ``status``, only for a session that is
  this proposal's own (``sessioncleanup.label_ok``: exactly one ``owner=self-improve`` and one
  ``proposal=<id>`` label). A session that is gone, or not ours, is ``session_gone`` and is never
  resumed, stopped or forgotten;
* ``revise_step``: steps 12 and 13: stage the live target, context and prompt again with a
  fresh run token, run the resume (``session.run_session``), validate the artifact with the
  new revision number and store the result. A failed revision never changes the proposal's
  state: ``last_revision_error`` is recorded (``session.fail_revision``), except for a refusal.

The reviewer's instruction travels only in the prompt file (``staging.Staged.write_prompt``);
it is never in argv, the environment, the store or the log.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable, Sequence
from typing import Any

from . import (
    artifact,
    config,
    csdocs,
    draft,
    gateway,
    leases,
    prepare,
    prompt,
    proposals,
    session,
    sessioncleanup,
    staging,
    statedir,
)
from .errors import CliError, usage
from .store import Store

FIELD = "--prompt-file"
MAX_INSTRUCTION_BYTES = prompt.INSTRUCTION_MAX_CHARS * 4 + 4
"""Four bytes per character is the most UTF-8 needs; a longer input cannot pass the check."""


# --- the instruction --------------------------------------------------------------------------


def read_instruction(spec: str) -> str:
    """The text of ``--prompt-file``: ``-`` is standard input, anything else a regular file
    (never a link). At most ``MAX_INSTRUCTION_BYTES`` are read; the text must be valid UTF-8 and
    pass ``prompt.check_instruction``. Raises ``usage`` (exit 2) with a fixed message."""
    try:
        if spec == "-":
            data, truncated = gateway.read_stdin(MAX_INSTRUCTION_BYTES)
        else:
            got = gateway.read_nofollow(spec, MAX_INSTRUCTION_BYTES)
            if not got.regular:
                raise usage(FIELD, "The prompt file is not a regular file.")
            data, truncated = got.data, got.truncated
    except OSError:
        raise usage(FIELD, "The prompt file cannot be read.") from None
    except ValueError:  # a path with a NUL
        raise usage(FIELD, "The prompt file cannot be read.") from None
    if truncated:
        raise usage(FIELD, "The instruction is too long.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise usage(FIELD, "The instruction is not valid UTF-8.") from None
    try:
        return prompt.check_instruction(text)
    except prompt.PromptError as exc:
        raise usage(FIELD, str(exc)) from None


# --- the launch and the session ---------------------------------------------------------------


def launch_for(cfg: config.Config, skill: str) -> tuple[draft.Launch, draft.LaunchGate]:
    """The launch of this config (a changed config applies to the next resume) and a gate for the
    resume plan check. Creates the state directory like every drafting command."""
    pre = draft.skill_preflight(cfg, skill)
    profile = draft.read_profile(draft.profile_path(cfg, pre), bundled=pre.bundled)
    launch = draft.launch_of(cfg, pre, profile)
    return launch, draft.LaunchGate(launch, statedir.ensure_state_dir())


def stored_session(
    proposal_id: str, csession_id: object, tick: Callable[[], None] | None = None
) -> csdocs.Status:
    """``status`` of the proposal's kept session, when it is its own and idle.

    Exit 20 ``session_gone`` for a session claude-session no longer knows or that is not this
    proposal's (nothing is touched); 20 ``already_running`` for a live one; 12
    ``claude_session_error`` when ``status`` cannot be read or is not the pinned shape.
    """
    if not isinstance(csession_id, str) or csdocs.SESSION_ID_RE.fullmatch(csession_id) is None:
        raise CliError("refused.session_gone")
    got = sessioncleanup.read_status(csession_id, heartbeat=tick)
    if got == "gone":
        raise CliError("refused.session_gone")
    if isinstance(got, str):  # unknown or invalid
        raise CliError("failed.claude_session_error")
    if not sessioncleanup.label_ok(got, proposal_id, csession_id):
        raise CliError("refused.session_gone")
    if got.run_state in csdocs.LIVE_STATES or got.state in csdocs.LIVE_STATES:
        raise CliError("refused.already_running")
    return got


# --- steps 12 and 13 --------------------------------------------------------------------------


def _committed(db: Store, proposal_id: str, run: int) -> bool:
    """The revision of ``run`` is already stored (a signal after the commit must not note it)."""
    with contextlib.suppress(Exception):
        with db.read() as conn:
            row = proposals.get(conn, proposal_id)
        return row is not None and (row.state == "stale" or row.data["revision"] == run)
    return False


def _note_interrupted(db: Store, lease: leases.Lease, run: int) -> None:
    if _committed(db, lease.object_id, run):
        return
    with contextlib.suppress(Exception):
        session.fail_revision(db, lease, session.interrupted(), run=run)


def store_revision(
    db: Store,
    lease: leases.Lease,
    proposal_id: str,
    found: artifact.Validated | artifact.Failure,
    collected: session.Collected,
    run: int,
    *,
    tier: str,
    warnings: Sequence[str],
    also: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    """Write the result of a validated run: the new edit (``revise_ready`` or
    ``revise_no_change``), ``stale`` when the target changed during the run, or for any other
    failure ``last_revision_error`` with the proposal otherwise unchanged. Fenced on the lease.
    A transition also stores the run's recomputed ``tier`` and context warnings; a failure
    changes neither. ``also`` runs inside the same transaction before the write (recovery closes
    the run record there, so a crash leaves both or neither)."""
    refreshed: dict[str, Any] = {
        "tier": tier,
        "context_warnings": proposals.context_warnings_json(warnings),
    }
    if isinstance(found, artifact.Validated):
        with db.write() as tx:
            if also is not None:
                also(tx)
            proposals.transition(
                tx, proposal_id, found.event, lease=lease, fields={**found.fields, **refreshed}
            )
        return
    if found.reason == "stale":
        costs: dict[str, Any] = dict(refreshed)
        if collected.cost_usd is not None:
            costs["cost_usd"] = collected.cost_usd
        if collected.num_turns is not None:
            costs["num_turns"] = collected.num_turns
        with db.write() as tx:
            if also is not None:
                also(tx)
            proposals.transition(tx, proposal_id, "revise_stale", lease=lease, fields=costs)
        return
    session.fail_revision(
        db, lease, session.Failure(found.reason, CliError("internal")), run=run, also=also
    )


def revise_step(
    prepared: prepare.Prepared,
    *,
    instruction: str,
    csession_id: str,
    csession_dir: str,
    run: int,
) -> None:
    """Stage, resume, validate and store one revision (``run`` is ``runs + 1``).

    Raises the ``CliError`` of a failed revision after it recorded the failure. Cleans the
    staged files in every case. The lease is the caller's to release (after its log write).
    """
    db, lease = prepared.db, prepared.lease
    staged = staging.stage(
        prepared.gate.state,
        proposal_id=prepared.row.id,
        run=run,
        revision=run,
        resolved=prepared.resolved,
        target_class=prepared.resolved.target_class or str(prepared.candidate["target_class"]),
        risk=str(prepared.candidate["risk"]),
        context=prepared.context,
        cfg=prepared.cfg,
        screen=prepare.Screen.of(prepared.cfg),
        carried_warnings=prepared.warnings,
    )
    try:
        staged.write_prompt("revise", candidate=prepared.candidate, instruction=instruction)
        job = session.Job(
            db, lease, prepared.launch, prepared.gate, staged, "edit", (),
            csession_id=csession_id, csession_dir=csession_dir,
        )  # fmt: skip
        try:
            collected = session.run_session(job)
        except session.SessionFailure as exc:
            session.fail_revision(db, lease, exc.failure, run=run)
            raise exc.failure.error from None
        try:
            found = artifact.judge(
                artifact.Basis.of(prepared),
                artifact.Identity.of(staged),
                collected,
                revision=run,
                prefix="revise",
            )
            store_revision(
                db, lease, prepared.row.id, found, collected, run,
                tier=prepared.resolved.tier, warnings=staged.warnings,
            )  # fmt: skip
        except BaseException as signal:
            if not isinstance(signal, Exception):
                _note_interrupted(db, lease, run)
            raise
        failed = isinstance(found, artifact.Failure)
        if not failed or found.reason == "stale":
            # a new edit keeps the session; a stale proposal keeps none (forgotten here)
            # the stored session is read back, not just run: its ownership is checked again
            session._finish(prepared, csession_id, verify=True, release=False)
        if isinstance(found, artifact.Failure):
            raise artifact._error(found)
    finally:
        staged.cleanup()
