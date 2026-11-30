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

import re
import sqlite3
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import config, cronblock, draft, envfile, gateway, render, store
from .cronblock import BlockInfo, BlockUnreadable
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
_PRINTABLE = re.compile(r"[^\x20-\x7e]")
CONFIG_PATH_CHARS = 190
"""Characters of an unsafe path shown (each can escape to ten, so the message stays under
``MAX_MESSAGE``)."""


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
    """A ``CliError`` message is a fixed string or already safe printable text: it is kept as
    is (never escaped a second time), with anything outside printable ASCII shown as ``?``."""
    return _PRINTABLE.sub("?", text)[:MAX_MESSAGE] or "The check failed."


# --- context and registry ----------------------------------------------------------------------


class Context:
    """What the checks share: the config loaded once (``strict=False``) and the probe flag."""

    def __init__(self, *, config_path: str | None, probe: bool) -> None:
        self.config_path = config_path
        self.probe = probe
        self._config: config.Config | CliError | None = None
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
            except Exception:
                # Any other failure to load is still a config failure (exit 2), cached once.
                self._config = CliError(
                    "config_invalid", "The config could not be loaded.", field="config"
                )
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
        if name in PROBE_ONLY and not ctx.probe:
            continue
        fn = _CHECKS.get(name)
        code = "config_invalid" if name == "config" else "failed"
        try:
            if fn is None:
                # TODO(#41): registering the real launch_plan and retro_list checks replaces
                # this placeholder; a check with no function never passes silently.
                raise RuntimeError(name)
            result = fn(ctx) or passed(name)
        except CliError as exc:
            result = from_error(name, exc)
        except Exception:
            result = failed(name, "check_error", "The check failed internally.", code=code)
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


@check("config")
def _check_config(ctx: Context) -> Result:
    cfg = ctx.config()
    if draft.denied_draft_tools(cfg):
        raise CliError(
            "config_invalid",
            "draft.tools names a tool the permission profile denies.",
            field="draft.tools",
        )
    return passed("config")


def _unsafe_result(entries: tuple[config.Unsafe, ...]) -> Result:
    first = entries[0]
    reason = first.reason if _TOKEN.fullmatch(first.reason) else "unsafe"
    extra = f" ({len(entries) - 1} more)" if len(entries) > 1 else ""
    shown = render.escape_line_cut(first.path, CONFIG_PATH_CHARS)  # escaped here, once
    return failed("config_safety", reason, f"The config is unsafe ({reason}): {shown}{extra}")


@check("config_safety")
def _check_config_safety(ctx: Context) -> Result:
    cfg = ctx.config_or_none()
    if cfg is not None:
        return _unsafe_result(cfg.unsafe) if cfg.unsafe else passed("config_safety")
    # The load failed: only the ownership walk can still say whether the files are unsafe.
    try:
        entries = config.unsafe_entries(ctx.config_path)
    except Exception:
        return passed("config_safety")
    return _unsafe_result(entries) if entries else passed("config_safety")


@warning
def _sandbox_lowered(ctx: Context) -> Iterable[str]:
    cfg = ctx.config_or_none()
    if cfg is not None and cfg.get("draft.sandbox") != "required":
        yield "sandbox_lowered"


@warning
def _weaker_apply_guarantee(_ctx: Context) -> Iterable[str]:
    if not gateway.exchange_supported():
        yield "weaker_apply_guarantee"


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


def _installed_block(ctx: Context) -> BlockInfo | None:
    """The managed block of the crontab (``None`` when there is none), read once per run."""
    if not ctx.block_read:
        ctx.block_read = True
        try:
            split = cronblock.split_crontab(cronblock.read_crontab())
            ctx.block_info = None if split.block is None else cronblock.parse_block(split.block)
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
