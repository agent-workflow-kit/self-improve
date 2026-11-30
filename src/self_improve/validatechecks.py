"""The offline checks of ``validate``, and the small registry that lets other issues add one.

Every check is a function ``check(ctx) -> Result | None`` registered under one of the closed
check names with ``@check("name")``; ``run`` calls the registered ones in the documented order,
each on its own: a failure or an unexpected exception in one check never hides another (an
unexpected exception becomes the failed result ``check_error``). A warning rule is a function
``rule(ctx) -> Iterable[str]`` registered with ``@warning``; a check may also hand warnings back in
its result. Later issues add one entry each (``weaker_apply_guarantee``, the ``--probe`` checks
``launch_plan`` and ``retro_list``, more scan warnings).

``validate`` is read-only and offline: it opens the store read-only, runs no model, and calls the
siblings only for ``--version`` (the dry-run plan check is ``--probe``). Output holds fixed
messages and escaped text only.
"""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import config, cronblock, draft, envfile, gateway, render, store
from .errors import CliError

CHECK_ORDER = (
    "config",
    "config_safety",
    "state_dir",
    "claude_session",
    "session_audit",
    "plugin",
    "profile",
    "skill_preflight",
    "crontab",
    "env_file",
    "launch_plan",
    "retro_list",
)
PROBE_ONLY = frozenset({"launch_plan", "retro_list"})
WARNING_ORDER = (
    "sandbox_lowered",
    "scan_line_without_enable",
    "env_file_unsafe",
    "recovery_pending",
    "weaker_apply_guarantee",
)
MAX_MESSAGE = 2048
_TOKEN = re.compile(r"[a-z][a-z0-9_]{0,63}")
_BARE_TOOL = re.compile(r"[A-Za-z][A-Za-z0-9_]*")

ALWAYS_DENIED_TOOLS = frozenset({"Agent", "Task", "WebFetch", "NotebookEdit", "MultiEdit"})
"""Tool names claude-session never offers a session (denied whatever the profile says)."""
TOOL_ALIASES = (frozenset({"Agent", "Task"}),)
"""Names claude-session treats as one tool: denying one denies the others."""


# --- results ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Result:
    name: str
    ok: bool
    reason: str | None = None
    code: str = "failed"
    """``config_invalid`` or ``failed``: the ``error.code`` when this is the first failure."""
    message: str | None = None
    warnings: tuple[str, ...] = ()


def passed(name: str, reason: str | None = None, warnings: Iterable[str] = ()) -> Result:
    return Result(name, True, reason, warnings=tuple(warnings))


def failed(name: str, reason: str, message: str, *, code: str = "failed") -> Result:
    return Result(name, False, reason, code, message)


def from_error(name: str, exc: CliError, reason: str | None = None) -> Result:
    """A ``CliError`` as a failed result: its fixed message (escaped) and its reason token."""
    found = reason if reason is not None else exc.details.get("reason")
    token = found if isinstance(found, str) and _TOKEN.fullmatch(found) else "failed"
    code = "config_invalid" if exc.condition.code == "config_invalid" else "failed"
    return failed(name, token, _clip(exc.message), code=code)


def _clip(text: str) -> str:
    return render.escape_line(text)[:MAX_MESSAGE] or "The check failed."


# --- context and registry ----------------------------------------------------------------------


class Context:
    """What the checks share: the config loaded once (``strict=False``) and the probe flag."""

    def __init__(self, *, config_path: str | None, probe: bool) -> None:
        self.config_path = config_path
        self.probe = probe
        self._config: config.Config | CliError | None = None
        self._denied: frozenset[str] | None = None
        self.state_warnings: tuple[str, ...] = ()
        self.block_read = False
        self.block_info: BlockInfo | None = None
        self.block_error: CliError | BlockUnreadable | None = None

    def load(self) -> config.Config | CliError:
        if self._config is None:
            try:
                self._config = config.load(strict=False, config_path=self.config_path)
            except CliError as exc:
                self._config = exc
        return self._config

    def config(self) -> config.Config:
        """The config; re-raises the load failure (so a dependent check fails by itself)."""
        loaded = self.load()
        if isinstance(loaded, CliError):
            raise loaded
        return loaded

    def config_or_none(self) -> config.Config | None:
        loaded = self.load()
        return None if isinstance(loaded, CliError) else loaded

    def profile_denied(self) -> frozenset[str]:
        """Bare tool names the permission profile denies (empty when it cannot be read; the
        ``profile`` check reports that)."""
        if self._denied is None:
            self._denied = frozenset(_profile_denied(self.config()))
        return self._denied


Check = Callable[[Context], Result | None]
_CHECKS: dict[str, Check] = {}
_WARNINGS: list[Callable[[Context], Iterable[str]]] = []


def check(name: str) -> Callable[[Check], Check]:
    """Register the check ``name`` (one of ``CHECK_ORDER``, once)."""

    def register(fn: Check) -> Check:
        if name not in CHECK_ORDER or name in _CHECKS:
            raise ValueError(f"cannot register check {name!r}")
        _CHECKS[name] = fn
        return fn

    return register


def warning(fn: Callable[[Context], Iterable[str]]) -> Callable[[Context], Iterable[str]]:
    _WARNINGS.append(fn)
    return fn


@dataclass
class Report:
    results: list[Result] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def first_failure(self) -> Result | None:
        return next((r for r in self.results if not r.ok), None)

    @property
    def exit_code(self) -> int:
        first = self.first_failure
        if first is None:
            return 0
        return 2 if any(r.name == "config" and not r.ok for r in self.results) else 12


def run(ctx: Context) -> Report:
    report = Report()
    found: set[str] = set()
    for name in CHECK_ORDER:
        fn = _CHECKS.get(name)
        if fn is None or (name in PROBE_ONLY and not ctx.probe):
            continue
        try:
            result = fn(ctx) or passed(name)
        except CliError as exc:
            result = from_error(name, exc)
        except Exception:
            result = failed(name, "check_error", "The check failed internally.")
        report.results.append(result)
        found.update(result.warnings)
    found.update(ctx.state_warnings)
    for rule in _WARNINGS:
        try:
            found.update(rule(ctx))
        except Exception:
            continue  # a warning is advisory: a broken rule never fails the command
    report.warnings = [w for w in WARNING_ORDER if w in found]
    return report


# --- config, config_safety ---------------------------------------------------------------------


def _profile_denied(cfg: config.Config) -> set[str]:
    try:
        bundled = draft.bundled_plugin_dir()
        path = draft.profile_path(cfg, draft.Preflight(cfg.get("draft.skill"), (), bundled))
        profile = draft.read_profile(path, bundled=bundled)
        data = gateway.read_nofollow(profile.path, draft.PROFILE_MAX_BYTES).data
        document = json.loads(draft.canonical_profile_bytes(path, data))
        entries = document["permissions"]["deny"]
    except (CliError, OSError, KeyError, TypeError, ValueError):
        return set()
    names = {e for e in entries if isinstance(e, str) and _BARE_TOOL.fullmatch(e)}
    return names


def denied_tools(tools: Iterable[str], denied: Iterable[str]) -> list[str]:
    """The configured tool names a launch can never have: the plan's tools list is post-denial,
    so such a name makes the tools clause mismatch on every launch."""
    gone = set(ALWAYS_DENIED_TOOLS) | set(denied)
    for group in TOOL_ALIASES:
        if gone & group:
            gone |= group
    return [t for t in tools if t in gone]


@check("config")
def _check_config(ctx: Context) -> Result:
    cfg = ctx.config()
    bad = denied_tools(cfg.get("draft.tools"), ctx.profile_denied())
    if bad:
        raise CliError(
            "config_invalid",
            "draft.tools names a tool the permission profile denies.",
            field="draft.tools",
        )
    return passed("config")


@check("config_safety")
def _check_config_safety(ctx: Context) -> Result:
    cfg = ctx.config_or_none()
    if cfg is None:
        # The load failed: only the ownership walk can still say whether the files are unsafe
        # (a strict load refuses on it before any file is parsed).
        try:
            config.load(strict=True, config_path=ctx.config_path)
        except CliError as exc:
            if exc.details.get("reason") == "config_unsafe":
                return failed("config_safety", "unsafe", _clip(exc.message))
        return passed("config_safety")
    if cfg.unsafe:
        first = cfg.unsafe[0]
        reason = first.reason if _TOKEN.fullmatch(first.reason) else "unsafe"
        extra = f" ({len(cfg.unsafe) - 1} more)" if len(cfg.unsafe) > 1 else ""
        return failed(
            "config_safety",
            reason,
            _clip(f"The config is unsafe ({reason}): {render.escape_line(first.path)}{extra}"),
        )
    return passed("config_safety")


@warning
def _sandbox_lowered(ctx: Context) -> Iterable[str]:
    cfg = ctx.config_or_none()
    if cfg is not None and cfg.get("draft.sandbox") != "required":
        yield "sandbox_lowered"


# --- state_dir -----------------------------------------------------------------------------------


def _recovery_pending(opened: store.Store) -> bool:
    """An ``applies`` intent row is the only source of apply recovery."""
    try:
        with opened.read() as conn:
            row = conn.execute("SELECT EXISTS (SELECT 1 FROM applies)").fetchone()
    except (sqlite3.Error, CliError):
        return False
    return bool(row and row[0])


@check("state_dir")
def _check_state_dir(ctx: Context) -> Result:
    opened = store.open_store(read_only=True, tolerate_newer=True)
    if opened is None:
        return passed("state_dir")  # absent state is empty, and nothing is created
    try:
        if opened.newer:
            return failed(
                "state_dir", "store_newer", "The state database was written by a newer version."
            )
        if _recovery_pending(opened):
            ctx.state_warnings = ("recovery_pending",)
    finally:
        opened.close()
    return passed("state_dir")


# --- the siblings ---------------------------------------------------------------------------


def _dotted(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


PINNED_CLAUDE_SESSION = _dotted(draft.MIN_VERSION)


@check("claude_session")
def _check_claude_session(_ctx: Context) -> Result:
    draft.check_version()
    return passed("claude_session")


# --- plugin, profile, skill_preflight ------------------------------------------------------------


@check("plugin")
def _check_plugin(ctx: Context) -> Result:
    cfg = ctx.config()
    bundled = Path(draft.bundled_plugin_dir())
    profile = bundled / draft.BUNDLED_PROFILE
    skill = bundled / "skills" / "improve" / "SKILL.md"
    for needed in (profile, skill):
        try:
            if not stat.S_ISREG(needed.lstat().st_mode):
                raise OSError
        except OSError:
            return failed("plugin", "bundled_plugin_missing", "The bundled plugin is incomplete.")
    for directory in dict.fromkeys(cfg.get("draft.plugin_dirs")):
        draft.check_plugin_dir(directory)
    return passed("plugin")


@check("profile")
def _check_profile(ctx: Context) -> Result:
    cfg = ctx.config()
    bundled = draft.bundled_plugin_dir()
    path = draft.profile_path(cfg, draft.Preflight(cfg.get("draft.skill"), (), bundled))
    try:
        draft.read_profile(path, bundled=bundled)
    except CliError as exc:
        return from_error("profile", exc, reason="profile_unsafe")
    return passed("profile")


@check("skill_preflight")
def _check_skill_preflight(ctx: Context) -> Result:
    cfg = ctx.config()
    draft.skill_preflight(cfg, draft.check_skill_flag(None, cfg))
    return passed("skill_preflight")


# --- crontab, env_file ----------------------------------------------------------------------


@dataclass(frozen=True)
class BlockInfo:
    """What the installed block says: whether it has a scan line and the env file it sources."""

    has_scan: bool
    env_file: str | None


class BlockUnreadable(Exception):
    """The block is not in the tool's own format (edited by hand)."""


def _script_of(command: str) -> str:
    words = shlex.split(command.replace("\\%", "%"))
    if len(words) != 3 or words[0] != "/bin/sh" or words[1] != "-c":
        raise BlockUnreadable
    return words[2]


def _script_words(script: str) -> list[str]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";")
    lexer.whitespace_split = True
    return list(lexer)


def parse_block(block: bytes) -> BlockInfo:
    """Read the scan line and the env file path from a block written by ``cron install``."""
    has_scan = False
    env_file: str | None = None
    for raw in block.decode("utf-8", "replace").split("\n"):
        line = raw.rstrip("\r")
        if not line or line.startswith("#"):
            continue
        fields = line.split(None, 5)
        if len(fields) != 6:
            raise BlockUnreadable
        try:
            words = _script_words(_script_of(fields[5]))
        except ValueError:
            raise BlockUnreadable from None
        if any(a == "self-improve" and b == "scan" for a, b in zip(words, words[1:], strict=False)):
            has_scan = True
        for i, word in enumerate(words[:-2]):
            if word == "." and words[i + 2] == ";":
                env_file = words[i + 1]
    return BlockInfo(has_scan, env_file)


def _installed_block(ctx: Context) -> BlockInfo | None:
    """The managed block of the crontab (``None`` when there is none), read once per run."""
    if not ctx.block_read:
        ctx.block_read = True
        try:
            split = cronblock.split_crontab(cronblock.read_crontab())
            ctx.block_info = None if split.block is None else parse_block(split.block)
        except (CliError, BlockUnreadable) as exc:
            ctx.block_error = exc
    if ctx.block_error is not None:
        raise ctx.block_error
    return ctx.block_info


@check("crontab")
def _check_crontab(ctx: Context) -> Result:
    try:
        _installed_block(ctx)
    except BlockUnreadable:
        return failed(
            "crontab", "block_unreadable", "The installed block is not in the tool's format."
        )
    return passed("crontab")


@check("env_file")
def _check_env_file(ctx: Context) -> Result:
    try:
        info = _installed_block(ctx)
    except BlockUnreadable:
        return failed(
            "env_file", "block_unreadable", "The installed block is not in the tool's format."
        )
    if info is None or info.env_file is None:
        return passed("env_file")
    problem = envfile.problem(info.env_file)
    if problem is None:
        return passed("env_file")
    return passed("env_file", problem, warnings=("env_file_unsafe",))


@warning
def _scan_line_without_enable(ctx: Context) -> Iterable[str]:
    cfg = ctx.config_or_none()
    if cfg is None or cfg.get("scan.enabled"):
        return
    try:
        info = _installed_block(ctx)
    except (CliError, BlockUnreadable):
        return
    if info is not None and info.has_scan:
        yield "scan_line_without_enable"
