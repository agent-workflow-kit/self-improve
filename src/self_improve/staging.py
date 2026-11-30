"""Stage the exact bytes a drafting session may read (docs/interface.md, Draft launch item 4).

``stage`` writes ``request.json``, ``target.<ext>`` and ``context-N.<ext>`` for one run into
``<state>/inputs/<proposal_id>/<run>/`` and returns a ``Staged``: the hand-off to the start,
adopt and collect step (#26) and to ``edit`` (#30). ``Staged.write_prompt`` builds the prompt file
(``prompt.py``) under ``<state>/prompts/<proposal_id>/`` once the session directory is known and
``Staged.launch_flags`` returns the per-call flags through ``draft.launch_flags`` (the one builder
of the plan check, the start and the resume). ``Staged.cleanup`` removes every file and directory
this module created; the caller runs it when the run ends, also after a failure.

Rules held here:

* the bytes staged are the bytes the target check read (``opened.data``): no second read, and the
  hash in ``request.json`` is checked against them;
* every staged text is screened again (``secrets.screen``): a hit refuses the target
  (``refused_target``, ``contains_secret``) and skips a context file (``context_skipped``);
* sizes are capped before anything is written: a context file over ``limits.target_max_bytes`` is
  skipped, and the context files together stay within ``CONTEXT_TOTAL_FACTOR`` times that cap
  (a file that does not fit is left out whole, never cut: ``context_truncated``);
* names carry no path: ``<ext>`` is the last suffix of the base name only when it matches
  ``^[A-Za-z0-9]{1,16}$``;
* ``request.json`` holds ids, hashes, counts and enums only and is validated here (the same rules
  as ``schemas/slot/request.json``);
* the directories are 0700 and the files 0600, created ``O_EXCL`` and never following a link,
  relative to descriptors, so nothing is written outside the run's own directories;
* the run token is fresh for every run (``gateway.random_token``).

The prompt is session-relative (``inputs/<run>``, ``work/summary.md``): the session directory is
named in claude-session's bootstrap prompt, which only exists after ``start`` has taken the
prompt file, so the prompt holds no absolute path and ``write_prompt`` needs no directory.

A leftover run directory or prompt file of the same run (a crash before ``cleanup``) is removed
first, descriptor-relative and without following links, when it holds regular files only; anything
else is a ``StagingError``. ``cleanup`` removes only what this ``Staged`` created.

TODO(#26): start, adopt and collect (call ``stage_prepared``, ``write_prompt`` and
``launch_flags``, then ``Staged.cleanup()`` in a ``finally``). Also settle the run number: ``run``
here and in ``request.json`` / ``inputs/<run>/`` must equal claude-session's run number, which
claude-session allocates even when ``start --resume`` fails launch validation, so either count
``runs`` for every started run (launch failure included) or take ``run`` from the start / resume
output.
TODO(#27): artifact validation reads ``Staged.run_token`` and ``Staged.target.sha256``.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import (
    config,
    draft,
    gateway,
    hunks,
    idgrammar,
    prepare,
    prompt,
    proposals,
    resolve,
    targets,
)
from .errors import CliError
from .statedir import StateDir

CONTEXT_TOTAL_FACTOR = 2
"""Context files together may be at most this many times ``limits.target_max_bytes``."""
TOKEN_BYTES = 24
MAX_CONTEXT_FILES = prepare.MAX_CONTEXT_FILES
REQUEST_NAME = "request.json"
WARNINGS = (prepare.WARNING_TRUNCATED, prepare.WARNING_SKIPPED)
"""The closed names of ``context_warnings`` (both are in ``schemas/defs.json`` ``warning``)."""

_EXT = re.compile(r"[A-Za-z0-9]{1,16}", re.ASCII)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,128}", re.ASCII)
_SHA = re.compile(r"[0-9a-f]{64}", re.ASCII)
_CLASSES = ("skill", "instructions_file", "config", "permission_profile", "workflow")
_REQUEST_KEYS = frozenset(
    {
        "proposal_id", "run_token", "revision", "run", "target_name", "target_sha256",
        "target_class", "risk", "limits", "context",
    }
)  # fmt: skip
_LIMIT_KEYS = frozenset(
    {
        "max_pairs", "new_text_max_bytes", "target_max_bytes", "max_changed_ratio",
        "max_changed_lines", "max_diff_lines",
    }
)  # fmt: skip


class StagingError(Exception):
    """Staging failed for a reason of this module (a bug or a damaged state directory). The
    message is fixed text and never holds candidate, target or context text."""


# --- names and request.json -------------------------------------------------------------------


def staged_name(stem: str, path: str) -> str:
    """``<stem>.<ext>`` with ``ext`` the last suffix of the base name of ``path`` when it is
    1 to 16 ASCII letters and digits, else ``<stem>``. The path itself is never exposed."""
    base = posixpath.basename(path)
    suffix = posixpath.splitext(base)[1][1:]
    return f"{stem}.{suffix}" if _EXT.fullmatch(suffix) else stem


def limits_of(cfg: config.Config, target_text: str) -> dict[str, Any]:
    """The ``limits`` object of ``request.json`` for this config and this target text."""
    ratio = cfg.get("limits.max_changed_ratio")
    return {
        "max_pairs": cfg.get("limits.max_pairs"),
        "new_text_max_bytes": cfg.get("limits.new_text_max_bytes"),
        "target_max_bytes": cfg.get("limits.target_max_bytes"),
        "max_changed_ratio": ratio,
        "max_changed_lines": hunks.changed_line_cap(len(target_text.splitlines()), ratio),
        "max_diff_lines": cfg.get("display.max_lines"),
    }


def _int(value: object, low: int, high: int | None = None) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value >= low
        and (high is None or value <= high)
    )


def check_request(doc: object) -> None:
    """``schemas/slot/request.json`` by hand (the tool has no runtime schema library).

    Raises ``StagingError``; the tests also validate real output against the schema file."""
    ok = isinstance(doc, dict) and set(doc) == _REQUEST_KEYS
    if ok:
        assert isinstance(doc, dict)
        limits = doc["limits"]
        context = doc["context"]
        ok = (
            isinstance(doc["proposal_id"], str)
            and idgrammar.PROPOSAL_ID_RE.fullmatch(doc["proposal_id"]) is not None
            and isinstance(doc["run_token"], str)
            and _TOKEN.fullmatch(doc["run_token"]) is not None
            and _int(doc["revision"], 1, 1000)
            and _int(doc["run"], 1, 1000)
            and isinstance(doc["target_name"], str)
            and re.fullmatch(r"target(\.[A-Za-z0-9]{1,16})?", doc["target_name"], re.ASCII)
            is not None
            and isinstance(doc["target_sha256"], str)
            and _SHA.fullmatch(doc["target_sha256"]) is not None
            and doc["target_class"] in _CLASSES
            and doc["risk"] in proposals.RISKS
            and isinstance(limits, dict)
            and set(limits) == _LIMIT_KEYS
            and _int(limits["max_pairs"], 1, 100)
            and _int(limits["new_text_max_bytes"], 1)
            and _int(limits["target_max_bytes"], 1)
            and isinstance(limits["max_changed_ratio"], (int, float))
            and not isinstance(limits["max_changed_ratio"], bool)
            and 0 <= limits["max_changed_ratio"] <= 1
            and _int(limits["max_changed_lines"], 6)
            and _int(limits["max_diff_lines"], 1)
            and isinstance(context, list)
            and len(context) <= MAX_CONTEXT_FILES
            and all(_context_item_ok(i, c) for i, c in enumerate(context, 1))
        )
    if not ok:
        raise StagingError("request.json would not match its schema")


def _context_item_ok(number: int, item: object) -> bool:
    return (
        isinstance(item, dict)
        and set(item) == {"name", "sha256"}
        and isinstance(item["name"], str)
        and re.fullmatch(rf"context-{number}(\.[A-Za-z0-9]{{1,16}})?", item["name"], re.ASCII)
        is not None
        and isinstance(item["sha256"], str)
        and _SHA.fullmatch(item["sha256"]) is not None
    )


def request_bytes(doc: Mapping[str, Any]) -> bytes:
    """The canonical text of ``request.json``: ASCII, sorted keys, two-space indent, final LF."""
    check_request(dict(doc))
    text = json.dumps(doc, ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False)
    return (text + "\n").encode("ascii")


# --- the hand-off -----------------------------------------------------------------------------


@dataclass(frozen=True)
class StagedFile:
    """One file written for the run: its name in the inputs directory, hash and size."""

    name: str
    sha256: str
    size: int


@dataclass
class Staged:
    """What a run staged, and the means to finish with it.

    ``inputs_dir`` is the directory the files are in (the ``--input-file`` sources);
    ``warnings`` are the closed ``context_truncated`` / ``context_skipped`` names of this run.
    """

    state: StateDir
    proposal_id: str
    run: int
    revision: int
    run_token: str
    inputs_dir: str
    request: StagedFile
    target: StagedFile
    context: tuple[StagedFile, ...]
    warnings: tuple[str, ...]
    prompt_path: str | None = None
    _created_inputs: list[str] = field(default_factory=list)
    _created_prompt: list[str] = field(default_factory=list)
    _made_prompt_dir: bool = False
    _made_inputs_dir: bool = False
    _made_run_dir: bool = False

    def input_paths(self) -> list[str]:
        """Absolute paths for ``--input-file``: ``request.json``, the target, then the context."""
        names = [self.request.name, self.target.name, *(c.name for c in self.context)]
        return [posixpath.join(self.inputs_dir, n) for n in names]

    def prompt_dir(self) -> str:
        return str(self.state.root / "prompts" / self.proposal_id)

    def write_prompt(
        self,
        kind: prompt.Kind,
        *,
        candidate: Mapping[str, Any],
        instruction: str | None = None,
    ) -> str:
        """Build the prompt (``prompt.build``) and write it 0600 under ``prompts/<proposal_id>/``.

        The text is session-relative and does not depend on the session directory (see the module
        docstring). The returned path is the ``--prompt-file`` of the start or the resume. A second
        call for the same run fails (``FileExistsError``): a prompt is written once.
        """
        text = prompt.build(
            kind,
            run=self.run,
            proposal_id=self.proposal_id,
            candidate=candidate,
            instruction=instruction,
        )
        name = f"run-{self.run}.md"
        root_fd = gateway.open_private_dir(str(self.state.root))
        try:
            top = gateway.open_private_dir_at(root_fd, "prompts")
        finally:
            gateway.close_fd(root_fd)
        try:
            mine, made = _ensure_dir(top, self.proposal_id)
            self._made_prompt_dir = self._made_prompt_dir or made
            try:
                gateway.write_private_file_at(mine, name, text.encode("utf-8"))
            finally:
                gateway.close_fd(mine)
        finally:
            gateway.close_fd(top)
        self._created_prompt.append(name)
        self.prompt_path = posixpath.join(self.prompt_dir(), name)
        return self.prompt_path

    def launch_flags(
        self, launch: draft.Launch, *, labels: Sequence[str] = (), resume: bool = False
    ) -> list[str]:
        """The per-call flags of the real ``start`` (or ``resume``): ``draft.launch_flags`` with
        this run's prompt and staged inputs. The prompt must have been written."""
        if self.prompt_path is None:
            raise StagingError("the prompt file is not written yet")
        return draft.launch_flags(
            launch,
            prompt_file=self.prompt_path,
            input_files=self.input_paths(),
            proposal_id=self.proposal_id,
            labels=labels,
            resume=resume,
        )

    def cleanup(self) -> None:
        """Remove the prompt file and the staged inputs of this run and their directories when
        empty. Idempotent; only names this module created are removed; a failure of one step
        does not stop the others."""
        _remove(
            self.state, "prompts", self.proposal_id, None, self._created_prompt,
            made_run=False, made_proposal=self._made_prompt_dir,
        )  # fmt: skip
        self._created_prompt.clear()
        self._made_prompt_dir = False
        _remove(
            self.state, "inputs", self.proposal_id, str(self.run), self._created_inputs,
            made_run=self._made_run_dir, made_proposal=self._made_inputs_dir,
        )  # fmt: skip
        self._created_inputs.clear()
        self._made_run_dir = self._made_inputs_dir = False
        self.prompt_path = None


def _ensure_dir(parent_fd: int, name: str) -> tuple[int, bool]:
    """The private directory ``name`` below ``parent_fd`` and whether this call created it."""
    try:
        return gateway.make_private_dir_at(parent_fd, name), True
    except FileExistsError:
        return gateway.open_private_dir_at(parent_fd, name), False


def _remove(
    state: StateDir,
    top: str,
    proposal_id: str,
    run: str | None,
    names: Sequence[str],
    *,
    made_run: bool,
    made_proposal: bool,
) -> None:
    try:
        root_fd = gateway.open_private_dir(str(state.root))
    except OSError:
        return
    try:
        top_fd = gateway.open_private_dir_at(root_fd, top)
    except OSError:
        gateway.close_fd(root_fd)
        return
    gateway.close_fd(root_fd)
    try:
        try:
            mine = gateway.open_private_dir_at(top_fd, proposal_id)
        except OSError:
            return
        try:
            if run is None:
                for name in names:
                    _quiet(gateway.unlink_at, mine, name)
            else:
                try:
                    run_fd = gateway.open_private_dir_at(mine, run)
                except OSError:
                    run_fd = None
                if run_fd is not None:
                    try:
                        for name in names:
                            _quiet(gateway.unlink_at, run_fd, name)
                    finally:
                        gateway.close_fd(run_fd)
                    if made_run:
                        _quiet(gateway.rmdir_at, mine, run)
        finally:
            gateway.close_fd(mine)
        if made_proposal:
            _quiet(gateway.rmdir_at, top_fd, proposal_id)
    finally:
        gateway.close_fd(top_fd)


def _quiet(fn: Any, *args: Any) -> None:
    try:
        fn(*args)
    except OSError:
        pass  # cleanup is best effort: what stays is private, bounded and found by prune


# --- staging ----------------------------------------------------------------------------------


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text_of(opened: targets.OpenedTarget) -> str:
    """The opened file's decoded text; staging opens with the content checks."""
    if opened.target is None:
        raise ValueError("staging opens its files with the content checks")
    return opened.target.text


def _screened(screen: prepare.Screen, text: str) -> bool:
    try:
        screen.check(text)
    except CliError:
        return False
    return True


def select_context(
    context: Sequence[prepare.ContextFile],
    *,
    screen: prepare.Screen,
    target_max_bytes: int,
) -> tuple[list[tuple[prepare.ContextFile, str]], tuple[str, ...]]:
    """The context files that are staged, in order, each with its staged name, and the warnings.

    A file is skipped (``context_skipped``) when its bytes are over the per-file cap, do not match
    the hash it was opened with, or fail the secret screen. A file that would take the total over
    ``CONTEXT_TOTAL_FACTOR * target_max_bytes`` or the file count over four is left out whole
    (``context_truncated``). A skipped file never takes a name: staged names are contiguous.
    """
    chosen: list[tuple[prepare.ContextFile, str]] = []
    skipped = truncated = False
    total = 0
    for item in context:
        data = item.opened.data
        if (
            len(data) > target_max_bytes
            or _sha(data) != item.sha256
            or not _screened(screen, _text_of(item.opened))
        ):
            skipped = True
            continue
        if len(chosen) >= MAX_CONTEXT_FILES or total + len(data) > CONTEXT_TOTAL_FACTOR * (
            target_max_bytes
        ):
            truncated = True
            continue
        total += len(data)
        chosen.append((item, staged_name(f"context-{len(chosen) + 1}", item.path)))
    warnings = tuple(w for w, hit in ((prepare.WARNING_TRUNCATED, truncated),
                                      (prepare.WARNING_SKIPPED, skipped)) if hit)  # fmt: skip
    return chosen, warnings


def stage(
    state: StateDir,
    *,
    proposal_id: str,
    run: int,
    revision: int,
    resolved: resolve.Resolved,
    target_class: str,
    risk: str,
    context: Sequence[prepare.ContextFile],
    cfg: config.Config,
    screen: prepare.Screen,
    carried_warnings: Sequence[str] = (),
) -> Staged:
    """Stage one run's inputs. Writes nothing when a check fails.

    Raises ``CliError`` ``refused_target`` (rule ``contains_secret``, ``target_too_large`` or
    ``target_changed``) when the target itself may not be staged; context problems are warnings.
    ``carried_warnings`` are the selection-time ``context_*`` names of the caller
    (``Prepared.warnings``); the result joins them with this call's.
    """
    opened = resolved.opened
    target_max = int(cfg.get("limits.target_max_bytes"))
    if len(opened.data) > target_max:
        raise prepare.refused_error(prepare.TOO_LARGE_RULE)
    if _sha(opened.data) != opened.identity.sha256:
        # the bytes of the target check are the only bytes staged; anything else is a bug
        raise prepare.refused_error("target_changed")
    screen.check(_text_of(opened))
    chosen, warnings = select_context(context, screen=screen, target_max_bytes=target_max)
    target_name = staged_name("target", resolved.path)
    token = gateway.random_token(TOKEN_BYTES)
    request = {
        "proposal_id": proposal_id,
        "run_token": token,
        "revision": revision,
        "run": run,
        "target_name": target_name,
        "target_sha256": opened.identity.sha256,
        "target_class": target_class,
        "risk": risk,
        "limits": limits_of(cfg, _text_of(opened)),
        "context": [{"name": name, "sha256": c.sha256} for c, name in chosen],
    }
    request_data = request_bytes(request)

    files: list[tuple[str, bytes]] = [(REQUEST_NAME, request_data), (target_name, opened.data)]
    files += [(name, c.opened.data) for c, name in chosen]
    names = [n for n, _ in files]
    if len(set(names)) != len(names):
        raise StagingError("staged file names collide")

    staged = Staged(
        state=state,
        proposal_id=proposal_id,
        run=run,
        revision=revision,
        run_token=token,
        inputs_dir=str(state.root / "inputs" / proposal_id / str(run)),
        request=StagedFile(REQUEST_NAME, _sha(request_data), len(request_data)),
        target=StagedFile(target_name, opened.identity.sha256, len(opened.data)),
        context=tuple(StagedFile(name, c.sha256, len(c.opened.data)) for c, name in chosen),
        warnings=tuple(dict.fromkeys([*(w for w in carried_warnings if w in WARNINGS), *warnings])),
    )
    try:
        _clear_stale(state, proposal_id, run)
        _write_inputs(staged, state, files)
    except BaseException:
        staged.cleanup()
        raise
    return staged


def _write_inputs(staged: Staged, state: StateDir, files: Sequence[tuple[str, bytes]]) -> None:
    root_fd = gateway.open_private_dir(str(state.root))
    try:
        top = gateway.open_private_dir_at(root_fd, "inputs")
    finally:
        gateway.close_fd(root_fd)
    try:
        mine, made = _ensure_dir(top, staged.proposal_id)
        staged._made_inputs_dir = made
        try:
            run_fd = gateway.make_private_dir_at(mine, str(staged.run))
            staged._made_run_dir = True
            try:
                for name, data in files:
                    gateway.write_private_file_at(run_fd, name, data)
                    staged._created_inputs.append(name)
            finally:
                gateway.close_fd(run_fd)
        finally:
            gateway.close_fd(mine)
    finally:
        gateway.close_fd(top)


def _clear_stale(state: StateDir, proposal_id: str, run: int) -> None:
    """Remove a leftover run directory and prompt file of this run (a crash before cleanup).

    Descriptor-relative and never through a link; a directory is removed only when it holds
    regular files alone. Anything else (a link, a subdirectory, a device) is a ``StagingError``
    and nothing past it is touched."""
    try:
        root_fd = gateway.open_private_dir(str(state.root))
    except OSError:
        return  # the write that follows reports the damaged state directory
    try:
        _clear_stale_under(root_fd, "inputs", proposal_id, str(run), is_dir=True)
        _clear_stale_under(root_fd, "prompts", proposal_id, f"run-{run}.md", is_dir=False)
    finally:
        gateway.close_fd(root_fd)


def _clear_stale_under(
    root_fd: int, top: str, proposal_id: str, name: str, *, is_dir: bool
) -> None:
    try:
        top_fd = gateway.open_private_dir_at(root_fd, top)
    except OSError:
        return
    try:
        try:
            mine = gateway.open_private_dir_at(top_fd, proposal_id)
        except FileNotFoundError:
            return
        except OSError:
            raise StagingError("a leftover proposal directory is not a private directory") from None
        try:
            try:
                info = gateway.lstat_at(mine, name)
            except FileNotFoundError:
                return
            except OSError:
                raise StagingError("a leftover run entry could not be inspected") from None
            if not is_dir:
                if not stat.S_ISREG(info.st_mode):
                    raise StagingError("a leftover prompt file is not a regular file")
                try:
                    gateway.unlink_at(mine, name)
                except OSError:
                    raise StagingError("a leftover prompt file could not be removed") from None
                return
            _clear_stale_dir(mine, name)
        finally:
            gateway.close_fd(mine)
    finally:
        gateway.close_fd(top_fd)


def _clear_stale_dir(parent_fd: int, name: str) -> None:
    try:
        run_fd = gateway.open_private_dir_at(parent_fd, name)
    except OSError:
        raise StagingError("a leftover run directory is not a private directory") from None
    try:
        try:
            names = gateway.list_dir_at(run_fd)
            for entry in names:  # check everything before removing anything
                if not stat.S_ISREG(gateway.lstat_at(run_fd, entry).st_mode):
                    raise StagingError("a leftover run directory holds more than regular files")
            for entry in names:
                gateway.unlink_at(run_fd, entry)
        except OSError:
            raise StagingError("a leftover run directory could not be cleared") from None
    finally:
        gateway.close_fd(run_fd)
    try:
        removed = gateway.rmdir_at(parent_fd, name)
    except OSError:
        removed = False
    if not removed:
        raise StagingError("a leftover run directory could not be removed")


def stage_prepared(
    prepared: prepare.Prepared, *, run: int = 1, revision: int = 1, state: StateDir | None = None
) -> Staged:
    """Stage the first run of a ``Prepared`` (the hand-off of ``propose``) and record the context
    warnings on the row (fenced on the lease). The bytes are ``prepared.resolved`` and
    ``prepared.context``: nothing is read again."""
    candidate = prepared.candidate
    resolved = prepared.resolved
    staged = stage(
        state if state is not None else prepared.gate.state,
        proposal_id=prepared.row.id,
        run=run,
        revision=revision,
        resolved=resolved,
        target_class=resolved.target_class or str(candidate["target_class"]),
        risk=str(candidate["risk"]),
        context=prepared.context,
        cfg=prepared.cfg,
        screen=prepare.Screen.of(prepared.cfg),
        carried_warnings=prepared.warnings,
    )
    try:
        with prepared.db.write() as tx:
            proposals.set_context_warnings(
                tx, prepared.row.id, staged.warnings, lease=prepared.lease
            )
    except BaseException:
        staged.cleanup()
        raise
    return staged


__all__ = [
    "Staged",
    "StagedFile",
    "StagingError",
    "check_request",
    "request_bytes",
    "select_context",
    "stage",
    "stage_prepared",
    "staged_name",
]
