"""What ``propose`` settles before the model step: opened targets, context files and the hand-off.

``docs/interface.md`` (Order of checks, steps 6 and 7, and propose) is normative. This module has
no command logic; it joins ``resolve`` (which opens one file and decides its final tier), the
secret screen and the closed rules of the context files:

* ``checked_target``: a ``Resolved`` target that also passed the secret screen, or the
  ``CliError`` that refuses it (the caller stores a ``refused`` row from it);
* ``explicit_context``: ``--context-file`` paths. Each must be ordinary tier, pass the target
  checks and the screen and fit the cap, else exit 20 ``refused_target`` before any row exists;
* ``automatic_context``: the ``references/*.md`` files of a ``SKILL.md`` target, sorted by name,
  skipped (not failed) when they do not pass, at most four context files in all;
* ``Prepared``: the hand-off to the model step (issues #25, #26 and #29): the stored row, its
  lease, the resolved target, the context files and the launch gate. The model step owns the
  lease from there: it renews and releases it and leaves the row in its final state.

Nothing here prints, stores a row or echoes a path, hint or file text in an error: refusals carry
closed rule ids only. Every file is opened through ``resolve`` (the safe open); the automatic
``references`` directory is listed through descriptors opened with ``O_NOFOLLOW``.
"""

from __future__ import annotations

import os
import posixpath
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import config, draft, gateway, parse, proposals, resolve, secrets, store, targets
from .errors import CliError
from .leases import Lease

MAX_CONTEXT_FILES = 4
"""Explicit and automatic context files together."""
REFERENCES_DIR = "references"
SKILL_FILE = "SKILL.md"
MAX_REFERENCE_ENTRIES = 4096
"""Directory entries looked at in ``references/``; more means the automatic context is skipped."""
MAX_NAME_BYTES = 255
MAX_LOOKAHEAD = 8
"""Automatic context files looked at beyond the cap to decide ``context_truncated``."""
_READ_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

CONTEXT_TIER_RULE = "context_tier"
TOO_LARGE_RULE = "target_too_large"
_REFUSED_KINDS = ("refused_target", "plugin_cache")

WARNING_TRUNCATED = "context_truncated"
WARNING_SKIPPED = "context_skipped"


# --- refusals ---------------------------------------------------------------------------------


def is_refusal(exc: CliError) -> bool:
    """A refusal of the target itself (stored as a ``refused`` row), not another failure."""
    return exc.details.get("reason") in _REFUSED_KINDS


def refusal_object(exc: CliError) -> dict[str, Any]:
    """The ``refusal`` of a stored row: ``{rule, plugin, version, source}`` from a refusal.

    A ``plugin_cache`` refusal carries its rule id ``plugin_cache`` and the plugin, version and
    source the edit belongs to. Anything outside the stored bounds shrinks to the bare rule.
    """
    reason = exc.details.get("reason")
    rule = "plugin_cache" if reason == "plugin_cache" else exc.details.get("rule")
    found: dict[str, Any] = {
        "rule": rule,
        "plugin": exc.details.get("plugin") if reason == "plugin_cache" else None,
        "version": exc.details.get("version") if reason == "plugin_cache" else None,
        "source": exc.details.get("source") if reason == "plugin_cache" else None,
    }
    try:
        return proposals.check_refusal(found)
    except ValueError:
        return {"rule": rule if isinstance(rule, str) else "unreadable",
                "plugin": None, "version": None, "source": None}  # fmt: skip


def refused_error(rule: str) -> CliError:
    return CliError("refused.refused_target", rule=rule)


# --- the secret screen ------------------------------------------------------------------------


@dataclass(frozen=True)
class Screen:
    """What ``secrets.screen`` needs, taken once per command (the caller's own environment)."""

    env: Mapping[str, str]
    mask_env: tuple[str, ...]
    home: str

    @classmethod
    def of(cls, cfg: config.Config) -> Screen:
        return cls(dict(os.environ), tuple(cfg.get("redaction.mask_env")), gateway.home_dir())

    def check(self, text: str) -> None:
        """Raise ``refused_target`` (``contains_secret`` or ``target_too_large``) for text that
        holds a secret or is too long to screen (never let it pass unscreened)."""
        try:
            hit = secrets.screen(text, env=self.env, mask_env=self.mask_env, home=self.home)
        except ValueError:
            raise refused_error(TOO_LARGE_RULE) from None
        if hit is not None:
            raise refused_error(secrets.RULE)


def _target_text(resolved: resolve.Resolved) -> str:
    """The opened target's text; propose always opens with its content checks."""
    if resolved.opened.target is None:
        raise ValueError("propose opens the target with its content checks")
    return resolved.opened.target.text


def checked_target(
    ctx: resolve.TargetContext, opener: Callable[[], resolve.Resolved], screen: Screen
) -> resolve.Resolved:
    """Open a target (``opener`` is a ``resolve`` call) and screen its text once.

    Raises the refusal (``CliError``) of the plugin-cache rule, a target check, the tier or the
    screen; ``resolve`` returns only ``ordinary`` and ``sensitive`` targets.
    """
    del ctx
    resolved = opener()
    screen.check(_target_text(resolved))
    return resolved


# --- context files ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ContextFile:
    """A context file read once: its normalized path and the opened bytes."""

    path: str
    explicit: bool
    opened: targets.OpenedTarget

    @property
    def sha256(self) -> str:
        return self.opened.identity.sha256


def _open_context(
    ctx: resolve.TargetContext, screen: Screen, path: str, *, explicit: bool
) -> ContextFile:
    """Open one context file; ``CliError`` ``refused_target`` when it may not be staged."""
    try:
        resolved = resolve.resolve_flag(ctx, path, field="--context-file")
    except CliError as exc:
        if not is_refusal(exc):
            raise
        # A context file is never a target: a plugin-cache path has no ``plugin_cache`` exit here,
        # and every tier refusal is ``context_tier``; only a target check names its own rule.
        rule = exc.details.get("rule") if exc.details.get("reason") == "refused_target" else None
        if isinstance(exc, resolve.TierRefusal) or rule == "tier_input_invalid":
            rule = None
        raise refused_error(str(rule or CONTEXT_TIER_RULE)) from None
    if resolved.tier != "ordinary":
        raise refused_error(CONTEXT_TIER_RULE)
    screen.check(_target_text(resolved))
    return ContextFile(resolved.path, explicit, resolved.opened)


def explicit_context(
    ctx: resolve.TargetContext, screen: Screen, paths: Sequence[str]
) -> tuple[ContextFile, ...]:
    """The ``--context-file`` paths (already normalized), in the order given.

    Any failure is exit 20 ``refused_target`` and happens before a row is stored.
    """
    if len(paths) > MAX_CONTEXT_FILES:
        raise ValueError("at most 4 context files")
    return tuple(_open_context(ctx, screen, path, explicit=True) for path in paths)


def _walk_directory(directory: str) -> int:
    """A descriptor for ``directory`` opened component by component without following a link."""
    fd = gateway.open_root_dir()
    try:
        for part in directory.strip("/").split("/"):
            if not part:
                continue
            nxt = gateway.open_dir_at(fd, part)
            gateway.close_fd(fd)
            fd = nxt
        return fd
    except BaseException:
        gateway.close_fd(fd)
        raise


def reference_names(skill_dir: str) -> tuple[list[str], bool]:
    """The regular ``*.md`` files directly in ``<skill_dir>/references/``, sorted by name.

    Returns ``(names, complete)``; ``complete`` is false when the directory could not be read
    safely (a link, an error, too many entries) and the automatic context is skipped. A missing
    directory is complete and empty.
    """
    try:
        walked = _walk_directory(posixpath.join(skill_dir, REFERENCES_DIR))
        try:
            # the walk uses O_PATH descriptors, which cannot be listed: reopen the leaf itself
            fd = os.open(".", _READ_DIR, dir_fd=walked)
        finally:
            gateway.close_fd(walked)
    except FileNotFoundError:
        return [], True
    except OSError:
        return [], False
    names: list[str] = []
    try:
        with os.scandir(fd) as entries:
            for count, entry in enumerate(entries, 1):
                if count > MAX_REFERENCE_ENTRIES:
                    return [], False
                name = entry.name
                size = len(name.encode("utf-8", "surrogatepass"))
                if not name.endswith(".md") or size > MAX_NAME_BYTES:
                    continue
                try:
                    info = gateway.lstat_at(fd, name)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    names.append(name)
    except OSError:
        return [], False
    finally:
        gateway.close_fd(fd)
    return sorted(names), True


def automatic_context(
    ctx: resolve.TargetContext,
    screen: Screen,
    target_path: str,
    explicit: Sequence[ContextFile],
) -> tuple[tuple[ContextFile, ...], tuple[str, ...]]:
    """The automatic ``references/*.md`` files of a ``SKILL.md`` target and the warnings.

    Sorted by name, after the explicit files, at most ``MAX_CONTEXT_FILES`` in all. A file that
    fails the tier, a check, the screen or the cap is skipped (``context_skipped``); files that
    do not fit are dropped (``context_truncated``, only when a dropped file would have passed).
    Never raises for a file.
    """
    if posixpath.basename(target_path) != SKILL_FILE:
        return (), ()
    names, complete = reference_names(posixpath.dirname(target_path))
    warnings: list[str] = [] if complete else [WARNING_SKIPPED]
    taken = {c.path for c in explicit}
    room = MAX_CONTEXT_FILES - len(explicit)
    found: list[ContextFile] = []
    skipped = truncated = False
    looked_ahead = 0
    for name in names:
        path = posixpath.join(posixpath.dirname(target_path), REFERENCES_DIR, name)
        if path in taken:
            continue
        full = len(found) >= room
        if full:
            # Beyond the cap: warn only when a later file would really have been accepted, and
            # look at no more than MAX_LOOKAHEAD of them.
            looked_ahead += 1
            if looked_ahead > MAX_LOOKAHEAD:
                break
        if targets.path_error(path) is not None:
            skipped = skipped or not full
            continue
        try:
            opened = _open_context(ctx, screen, path, explicit=False)
        except CliError as exc:
            if not is_refusal(exc):
                raise
            skipped = skipped or not full
            continue
        if full:
            truncated = True
            break
        found.append(opened)
    if skipped:
        warnings.append(WARNING_SKIPPED)
    if truncated:
        warnings.append(WARNING_TRUNCATED)
    return tuple(found), tuple(dict.fromkeys(warnings))


# --- the hand-off to the model step -----------------------------------------------------------


@dataclass
class Prepared:
    """Everything the model step (issues #25, #26 and #29) gets for one drafting row.

    The row exists in state ``drafting`` and ``lease`` is held by this process: the model step
    renews it every ``leases.RENEW_SECONDS``, writes the final state with
    ``proposals.transition(..., lease=lease)`` and releases the lease. ``resolved`` carries the
    final tier and the target bytes read once at step 7; ``context`` the context files read once
    (explicit first); nothing else may be re-read or re-derived from the candidate's text.
    ``gate`` is the one ``LaunchGate`` of the call (``start_plan`` is cached, ``resume_plan`` is
    not). ``budget`` is the one ``ParseBudget`` of the command (pass it to ``edit.apply_pairs``).
    """

    db: store.Store
    row: proposals.Proposal
    lease: Lease
    candidate: Mapping[str, Any]
    resolved: resolve.Resolved
    context: tuple[ContextFile, ...]
    warnings: tuple[str, ...]
    launch: draft.Launch
    gate: draft.LaunchGate
    cfg: config.Config
    budget: parse.ParseBudget
    labels: tuple[str, ...]
    """The user's ``--label`` values (not the system labels)."""
    model: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)
    tick: Callable[[], None] | None = None
    """``scan``'s renewal of its own lease (raises ``session.LeaseLost``); ``None`` otherwise."""


ModelStep = Callable[[Prepared], None]
"""``model_step(prepared)``: runs steps 11 to 13. It leaves the row in its final state, releases
the lease and raises the ``CliError`` of a non-zero candidate (exit 11, 12, 13 or 14 to 18)."""
