"""The state directory: create it, check it, and name the files and locks inside it.

``<home>/.local/state/self-improve/`` (home from the password database, see
``gateway.state_dir``) holds ``state.db``, the logs, the backups and the per-target lock files.
Every directory is mode 0700 and every file mode 0600, owned by the current user, and the
directory itself is never a symlink; anything else is exit 20 ``state_unsafe`` and nothing is
written. The check is made on the final path component with ``lstat``; ancestors such as
``~/.local/state`` may be symlinks (a dotfiles manager often does that), and only the owner of
the tree could swap them, which is outside this tool's threat model.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import gateway
from .errors import CliError

DIR_MODE = 0o700
FILE_MODE = 0o600
SUBDIRS = ("locks", "backups", "prompts", "inputs", "outcomes", "tmp")
"""Directories created next to ``state.db`` on first use (the layout in interface.md Files)."""
TARGET_LOCK_WAIT = 10.0
"""Seconds to wait for a per-target lock before ``already_running``."""


@dataclass(frozen=True)
class StateDir:
    """A checked state directory."""

    root: Path

    @property
    def db_path(self) -> Path:
        return self.root / "state.db"

    @property
    def locks(self) -> Path:
        return self.root / "locks"


def _unsafe(rule: str, path: Path) -> CliError:
    return CliError("refused.state_unsafe", f"The state directory is unsafe ({rule}): {path}")


def _unwritable(exc: OSError) -> CliError:
    return CliError(
        "failed.store_unwritable",
        f"The state directory cannot be created or read ({type(exc).__name__}: "
        f"{exc.strerror or 'OS error'}).",
    )


def check_dir(path: Path, *, create: bool) -> None:
    """Create ``path`` (mode 0700) when ``create`` and absent; refuse unless it is safe.

    Refuses a symlink (rule ``symlink``), a non-directory (``not_directory``), another owner
    (``owner``) and any mode but 0700 (``mode``). A directory this call did not create is never
    chmod-ed: a wrong mode is reported, not repaired.
    """
    try:
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                raise
            try:
                os.mkdir(path, DIR_MODE)
                path.chmod(DIR_MODE)  # a restrictive umask may have removed owner bits
            except FileExistsError:
                pass  # another process won the race; check what it made
            info = path.lstat()
    except OSError as exc:
        raise _unwritable(exc) from exc
    if stat.S_ISLNK(info.st_mode):
        raise _unsafe("symlink", path)
    if not stat.S_ISDIR(info.st_mode):
        raise _unsafe("not_directory", path)
    if info.st_uid != gateway.current_uid():
        raise _unsafe("owner", path)
    if stat.S_IMODE(info.st_mode) != DIR_MODE:
        raise _unsafe("mode", path)


def check_file(path: Path) -> None:
    """Refuse an existing state file that is a symlink, not regular, foreign, linked or not 0600."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise _unwritable(exc) from exc
    if stat.S_ISLNK(info.st_mode):
        raise _unsafe("symlink", path)
    if not stat.S_ISREG(info.st_mode):
        raise _unsafe("not_regular", path)
    if info.st_uid != gateway.current_uid():
        raise _unsafe("owner", path)
    if info.st_nlink != 1:
        raise _unsafe("hard_link", path)
    if stat.S_IMODE(info.st_mode) != FILE_MODE:
        raise _unsafe("mode", path)


def _state_root() -> Path:
    try:
        return gateway.state_dir()
    except gateway.GatewayError as exc:
        raise CliError(
            "failed.store_unwritable",
            "The home directory of the current user cannot be determined.",
            retryable=False,
        ) from exc


def existing_state_dir() -> StateDir | None:
    """Check the state directory without creating anything; ``None`` when it does not exist.

    Used by read-only openers (``validate``). Subdirectories that are absent are skipped; any
    that exist are checked like ``ensure_state_dir`` does.
    """
    root = _state_root()
    try:
        root.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _unwritable(exc) from exc
    check_dir(root, create=False)
    for name in SUBDIRS:
        try:
            (root / name).lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _unwritable(exc) from exc
        check_dir(root / name, create=False)
    return StateDir(root)


def ensure_state_dir(*, create: bool = True) -> StateDir:
    """Create (when ``create``) and check the state directory and its subdirectories.

    The parents up to the home are created with default modes when missing. Raises
    ``CliError`` ``refused.state_unsafe`` (exit 20) or ``failed.store_unwritable`` (exit 12).
    """
    root = _state_root()
    if create:
        try:
            root.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _unwritable(exc) from exc
    check_dir(root, create=create)
    for name in SUBDIRS:
        check_dir(root / name, create=create)
    return StateDir(root)


def target_lock_name(normalized_path: str) -> str:
    """``<sha256 hex of the normalized path>.lock``: no path text reaches a file name."""
    return hashlib.sha256(normalized_path.encode("utf-8", "surrogatepass")).hexdigest() + ".lock"


@contextmanager
def target_lock(
    state: StateDir, normalized_path: str, *, timeout: float = TARGET_LOCK_WAIT
) -> Iterator[None]:
    """Hold the per-target ``flock`` for the block; ``already_running`` after ``timeout`` seconds.

    The lock file lives in ``locks/``, is created 0600 and is never unlinked (unlinking would
    let two processes lock two different inodes under one name). It serializes two
    self-improve processes that edit the same file; it does not stop an editor. Hold it only
    for the write, never while waiting for a person.
    """
    path = state.locks / target_lock_name(normalized_path)
    stack = ExitStack()
    try:
        stack.enter_context(gateway.file_lock(path, timeout=timeout))
    except gateway.LockTimeout:
        raise CliError(
            "refused.already_running", "Another process holds the target's lock."
        ) from None
    except gateway.GatewayError as exc:
        raise _unsafe("lock_file", path) from exc
    except OSError as exc:
        raise _unwritable(exc) from exc
    # Only acquisition errors are translated; whatever the caller's block raises passes through.
    with stack:
        yield
