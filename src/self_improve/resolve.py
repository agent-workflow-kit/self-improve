"""Target resolution: from ``--target`` or a candidate's hint to one opened file and its tier.

``docs/interface.md`` (Target resolution, Tiers, Safe open) is normative. This module joins the
pure pieces of ``targets.py`` (path normalization, tier decision, safe open) with the values only
a command knows: the home from the password database, ``$XDG_STATE_HOME``, the runtime roots (the
installed package, the bundled and configured plugin directories, the permission profile), the
config lists and the ``targets`` entries.

API, in the order a command uses it:

* ``build_context(cfg)``: once per command. Stats the identity roots once.
* ``resolve_flag(ctx, raw)``: ``--target PATH``.
* ``resolve_hint(ctx, target_class, hint)``: a candidate's ``target_class`` and ``target_hint``
  through the ``targets`` config. Returns ``Unresolved`` (exit 0, store ``unresolved``, no model
  run) when no or several entries match.
* ``recheck(ctx, path, expected, source=..., target_class=..., require_entry=...)``: accept,
  apply (``require_entry=True``) and undo, recovery (``False``).

Both ``resolve_*`` functions return a ``Resolved``: the path, the file read once through the safe
open and the final tier (the stricter of the string tier, recomputed with the real execute bit,
and the identity tier). A refusal raises ``CliError`` ``refused_target`` (``plugin_cache`` for a
plugin cache). The result is frozen and no later step re-derives a tier from the candidate's
class, risk or any model text.

The caller, not this module, runs ``secrets.screen`` on ``resolved.opened.target.text`` (with its
environment, ``redaction.mask_env`` and the home): resolution decides which file is meant, the
screen decides whether its text may reach a model. ``Resolved.tier`` of ``refused`` never
returns: it is raised.

Nothing here echoes a hint, a name or a path in an error: messages are fixed, rule ids are
closed snake_case words and ``Unresolved.reason`` is one of ``NO_HINT``, ``NO_MATCH`` or
``AMBIGUOUS``. Names, aliases and hints are compared by ``targets.fold_name``; stored paths are
compared exactly. ``~`` is expanded only from ``gateway.home_dir()``; ``$VAR`` never is.
"""

from __future__ import annotations

import os
import posixpath
import re
import stat
from dataclasses import dataclass

from self_improve import config, draft, gateway, targets
from self_improve.errors import CliError

MAX_HINT_CHARS = 200  # schemas/defs.json target_hint maxLength
NO_HINT = "no_hint"
NO_MATCH = "no_match"
AMBIGUOUS = "ambiguous"
UNCONFIGURED_RULE = "target_unconfigured"

_SKILL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SOURCES = ("flag", "config")


@dataclass(frozen=True)
class Entry:
    """One ``targets`` entry with its path expanded and re-checked (index in the config list)."""

    index: int
    name: str | None
    aliases: tuple[str, ...]
    path: str
    target_class: str


@dataclass(frozen=True)
class TargetContext:
    """Everything a command passes to resolution; built once per command."""

    home: str
    max_bytes: int
    runtime_refused: tuple[str, ...]
    xdg_state_home: str | None
    refuse: tuple[str, ...]
    sensitive: tuple[str, ...]
    ordinary: tuple[str, ...]
    entries: tuple[Entry, ...]
    roots: tuple[targets.IdentityRoot, ...]


@dataclass(frozen=True)
class Resolved:
    """A target that passed every check; ``tier`` and ``rule`` are final (never ``refused``)."""

    path: str
    source: str  # ``flag`` or ``config``
    entry_index: int | None  # the ``targets`` entry for ``config``
    target_class: str | None  # the entry's class for ``config``; never a tier input
    tier: str  # ``ordinary`` or ``sensitive``
    rule: str
    opened: targets.OpenedTarget


@dataclass(frozen=True)
class Unresolved:
    reason: str  # NO_HINT, NO_MATCH or AMBIGUOUS


def _tier_failure() -> CliError:
    return CliError("refused.refused_target", rule="tier_input_invalid")


def _expand(raw: str, home: str) -> str:
    return targets.normalize_path(raw, home=home, cwd="/")


def _runtime_roots(cfg: config.Config, home: str) -> tuple[str, ...]:
    package = os.path.dirname(os.path.realpath(targets.__file__))
    found = [package, draft.bundled_plugin_dir()]
    for configured in cfg.get("draft.plugin_dirs"):
        found.append(_expand(configured, home))
    profile = cfg.get("draft.permission_profile")
    if profile is not None:
        found.append(_expand(profile, home))
    return tuple(dict.fromkeys(found))


def _entries(cfg: config.Config, home: str) -> tuple[Entry, ...]:
    found: list[Entry] = []
    for index, raw in enumerate(cfg.get("targets")):
        try:
            path = _expand(raw["path"], home)  # the size caps apply after ``~/`` expansion
        except targets.PathError:
            raise CliError("config_invalid", field=f"targets[{index}].path") from None
        found.append(
            Entry(
                index,
                raw.get("name"),
                tuple(raw.get("aliases", ())),
                path,
                raw["class"],
            )
        )
    return tuple(found)


def build_context(cfg: config.Config) -> TargetContext:
    """The per-command values; stat'ing the identity roots happens here, once.

    Raises ``config_invalid`` (``targets[i].path``) for an entry whose expanded path breaks the
    caps, and ``refused_target`` with rule ``tier_input_invalid`` for an unusable home or runtime
    root (fail closed).
    """
    home = gateway.home_dir()
    try:
        runtime = _runtime_roots(cfg, home)
        entries = _entries(cfg, home)
        xdg = gateway.xdg_state_home()
        refuse = tuple(cfg.get("refuse_paths"))
        sensitive = tuple(cfg.get("sensitive_paths"))
        roots = targets.identity_roots(
            home=home,
            runtime_refused=runtime,
            xdg_state_home=xdg,
            refuse=refuse,
            sensitive=sensitive,
        )
    except (targets.PathError, ValueError):
        raise _tier_failure() from None
    return TargetContext(
        home=home,
        max_bytes=cfg.get("limits.target_max_bytes"),
        runtime_refused=runtime,
        xdg_state_home=xdg,
        refuse=refuse,
        sensitive=sensitive,
        ordinary=tuple(cfg.get("ordinary_paths")),
        entries=entries,
        roots=roots,
    )


# --- opening -----------------------------------------------------------------------------------


def _decide(ctx: TargetContext, path: str, *, executable: bool) -> targets.TierDecision:
    return targets.decide_tier(
        path,
        home=ctx.home,
        executable=executable,
        runtime_refused=ctx.runtime_refused,
        xdg_state_home=ctx.xdg_state_home,
        refuse=ctx.refuse,
        sensitive=ctx.sensitive,
        ordinary=ctx.ordinary,
    )


class TierRefusal(CliError):
    """A ``refused_target`` raised by the tier decision (not by a target check)."""


def _refuse_if_refused(decision: targets.TierDecision) -> None:
    if decision.tier == "refused":
        raise TierRefusal("refused.refused_target", rule=decision.rule)


def _final_tier(ctx: TargetContext, opened: targets.OpenedTarget) -> targets.TierDecision:
    decision = targets.escalate(
        _decide(ctx, opened.path, executable=opened.executable), opened.identity_tier
    )
    _refuse_if_refused(decision)
    return decision


def _open(ctx: TargetContext, path: str, source: str, entry: Entry | None) -> Resolved:
    """The plugin-cache rule, the string tier (a refused path is never opened), the safe open,
    then the final tier with the real execute bit and the identity tier."""
    plugin = targets.plugin_cache_refusal(path)
    if plugin is not None:
        raise plugin
    _refuse_if_refused(_decide(ctx, path, executable=False))
    opened = targets.safe_open(path, max_bytes=ctx.max_bytes, roots=ctx.roots)
    return _resolved(ctx, opened, source, entry)


def _resolved(
    ctx: TargetContext, opened: targets.OpenedTarget, source: str, entry: Entry | None
) -> Resolved:
    decision = _final_tier(ctx, opened)
    return Resolved(
        path=opened.path,
        source=source,
        entry_index=None if entry is None else entry.index,
        target_class=None if entry is None else entry.target_class,
        tier=decision.tier,
        rule=decision.rule,
        opened=opened,
    )


def resolve_flag(ctx: TargetContext, raw: str, *, field: str = "--target") -> Resolved:
    """``--target`` / ``resolve --target``: normalize (exit 2 ``field``), check, open."""
    path = targets.normalize_target(raw, home=ctx.home, cwd=gateway.cwd(), field=field)
    return _open(ctx, path, "flag", None)


# --- hints -------------------------------------------------------------------------------------


def _exists(path: str) -> bool:
    """Whether ``path`` names something (links followed). Only used to pick a skill directory
    match; the open that follows never follows a link. Only a successful stat counts as present:
    any error (EACCES, ELOOP, ...) is not a match, so an unreadable directory cannot match every
    hint. A real match still goes through ``targets.safe_open``."""
    try:
        return gateway.stat_follow(path) is not None
    except OSError:
        return False


def _is_directory(path: str) -> bool | None:
    """True for a directory, False for a missing or non-directory path, ``None`` when the stat
    fails for another reason (EACCES, ELOOP, ...): the path is then neither known nor matchable."""
    try:
        found = gateway.stat_follow(path)
    except OSError:
        return None
    return found is not None and stat.S_ISDIR(found.st_mode)


def _entry_paths(entry: Entry, key: str, hint: str, target_class: str) -> set[str]:
    found: set[str] = set()
    is_directory = _is_directory(entry.path) if target_class == "skill" else False
    if is_directory is None:
        # an unreadable entry path never matches by name (it would be refused at open)
        is_directory = True
    if target_class == "skill" and is_directory:
        # a directory entry is never itself the target: only <dir>/<hint>/SKILL.md can match
        if _SKILL_NAME.fullmatch(hint):
            candidate = f"{entry.path}/{hint}/SKILL.md"
            if targets.path_error(candidate) is None and _exists(candidate):
                found.add(candidate)
        return found
    names = [entry.name, *entry.aliases, posixpath.basename(entry.path)]
    if any(name is not None and targets.fold_name(name) == key for name in names):
        found.add(entry.path)
    return found


def match_hint(
    ctx: TargetContext, target_class: str, hint: str | None
) -> tuple[Entry, str] | Unresolved:
    """The one ``(entry, path)`` a hint names, or ``Unresolved``. Nothing is opened here.

    An entry matches when its class equals ``target_class`` and the folded hint equals its folded
    name, one alias or the base name of its path, except a ``skill`` entry whose path is a
    directory: that matches only ``<path>/<hint>/SKILL.md`` (when the hint fully matches
    ``[a-z0-9][a-z0-9-]{0,63}`` and the file exists). Exactly
    one entry with exactly one path resolves. Several entries (also two entries naming the same
    path) or one entry reaching two paths are ``ambiguous``.
    """
    if not isinstance(hint, str) or len(hint) > MAX_HINT_CHARS:
        return Unresolved(NO_HINT)
    key = targets.fold_name(hint)
    if not key or targets.name_error(key) is not None or targets.name_error(hint) is not None:
        return Unresolved(NO_HINT)
    matches: list[tuple[Entry, str]] = []
    for entry in ctx.entries:
        if entry.target_class != target_class:
            continue
        paths = _entry_paths(entry, key, hint, target_class)
        if len(paths) > 1:
            return Unresolved(AMBIGUOUS)
        matches.extend((entry, path) for path in paths)
    if not matches:
        return Unresolved(NO_MATCH)
    if len(matches) > 1:
        return Unresolved(AMBIGUOUS)
    return matches[0]


def resolve_hint(ctx: TargetContext, target_class: str, hint: str | None) -> Resolved | Unresolved:
    """A candidate's hint through the ``targets`` config, then the same checks as a flag.

    ``Unresolved`` is a normal outcome (no model runs); a unique match that fails a check raises
    ``CliError`` like ``resolve_flag`` does. An entry never changes a tier.
    """
    matched = match_hint(ctx, target_class, hint)
    if isinstance(matched, Unresolved):
        return matched
    entry, path = matched
    return _open(ctx, path, "config", entry)


# --- accept, apply, undo -----------------------------------------------------------------------


def _configured_entry(ctx: TargetContext, path: str, target_class: str) -> Entry | None:
    found = [
        entry
        for entry in ctx.entries
        if entry.target_class == target_class and _entry_covers(entry, path)
    ]
    return found[0] if len(found) == 1 else None


def require_entry(ctx: TargetContext, path: str, target_class: str) -> None:
    """A ``config`` proposal needs exactly one entry of its class that still covers ``path``,
    else ``refused_target`` with rule ``target_unconfigured`` (as ``recheck`` does)."""
    if _configured_entry(ctx, path, target_class) is None:
        raise CliError("refused.refused_target", rule=UNCONFIGURED_RULE)


def _entry_covers(entry: Entry, path: str) -> bool:
    if path == entry.path:
        return True
    if entry.target_class != "skill" or not path.startswith(entry.path + "/"):
        return False
    parts = path[len(entry.path) + 1 :].split("/")
    return len(parts) == 2 and parts[1] == "SKILL.md" and bool(_SKILL_NAME.fullmatch(parts[0]))


def recheck(
    ctx: TargetContext,
    path: str,
    expected: targets.FileIdentity,
    *,
    source: str,
    target_class: str | None = None,
    require_entry: bool = True,
    structural: bool = False,
) -> Resolved:
    """Open a stored target again for accept, apply or undo.

    The tier is recomputed from the current config and the file (a stored tier is never trusted);
    a changed file is ``stale`` (``targets.reopen``). A proposal whose ``source`` is ``config``
    needs its ``target_class`` and, when ``require_entry`` (accept and apply: pass ``True``),
    exactly one entry of that class still covering ``path``, else ``refused_target`` with rule
    ``target_unconfigured``: removing a target from the config withdraws the proposals drafted
    through it. Undo and recovery pass ``require_entry=False``: they are structural only, so
    the tier is still recomputed and a changed file is still ``stale``, but no entry is needed
    (the result then has no ``entry_index``). ``structural`` (undo) also skips the content checks
    of the open (``targets.safe_open``). ``source`` ``flag`` needs no entry. A bad
    ``source`` or a missing class is a programming error (``ValueError``).
    """
    if source not in SOURCES:
        raise ValueError("unknown source")
    entry: Entry | None = None
    if source == "config":
        if target_class is None:
            raise ValueError("a config source needs its target class")
        entry = _configured_entry(ctx, path, target_class)
        if entry is None and require_entry:
            raise CliError("refused.refused_target", rule=UNCONFIGURED_RULE)
    plugin = targets.plugin_cache_refusal(path)
    if plugin is not None:
        raise plugin
    _refuse_if_refused(_decide(ctx, path, executable=False))
    opened = targets.reopen(
        path, expected, max_bytes=ctx.max_bytes, roots=ctx.roots, structural=structural
    )
    return _resolved(ctx, opened, source, entry)
