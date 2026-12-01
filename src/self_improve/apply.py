"""The write sequence and its crash recovery: the only module that writes a user file.

Accept order step 13 on (docs/interface.md, Accept order and Apply recovery), for ``accept`` and
``undo`` alike (the undo command calls ``execute`` with its own plan):

1. renew the lease, run the ``pre-accept`` hook (``accepthooks.py``; a veto or a hold ends
   here with nothing written), renew again;
2. ``audit.prepare``, insert the ``applies`` intent row (``audit_offset`` = the audit size), then
   ``attempted()``; a failed first append deletes the row and nothing is written;
3. accept only: write the pre-image copy from the verified bytes, rename, re-read, hash;
4. the write sequence: pin the target's directory with a no-follow descriptor, verify the target
   (identity, one link, hash), create the temporary file in that directory through the descriptor,
   write, ``fchmod``, ``fsync``, re-verify, exchange the names (``renameat2``, or the documented
   weaker rename), check the swapped-out file is the verified original (exchange back and report
   ``stale`` when not), remove it, ``fsync`` the directory;
5. one hash decision, ``decide``, shared with recovery; the outcome record, the state change (a
   compare-and-set fenced on the lease) and the deletion of the intent row; then the
   ``post-accept`` hook (live ends only: ``recover`` never fires a hook).

Every syscall goes through ``gateway`` (a test injects a fault at any single step). Nothing here
runs ``git``, ``patch`` or a shell. Recovery is wired into ``accept``, ``undo``, ``prune``,
``propose``, ``edit`` and ``reject`` through ``recovery.recover_all`` (which adds the recovery
of drafting sessions) and ``scan`` (after its lease; ``resolve`` and ``edit`` have it too). A
``BaseException`` (a signal, a test's simulated
crash) is
never caught below ``execute``: the intent row stays and ``recover`` settles it at the next
command, from the files on disk and the audit records only.

Residual windows, stated honestly: between the last verification and the exchange another process
may replace the file by rename (caught by the swapped-out check, then exchanged back) or write it
in place (caught the same way, the in-place bytes come back); an editor holding an open
descriptor to the old file can still lose a save in the last microseconds; and on the weaker
fallback the replaced file is already gone when it is checked, so a concurrent in-place write is
only detected through the descriptor held on it, and the bytes it wrote are saved to
``.si-orphan-<attempt_id>`` rather than restored. Extended attributes and ACLs are not carried to
the new file (Residual risks).

The temporary file takes the target's group first (``fchown``; a group the user is not in is
silently kept as the user's own) and then its mode (``fchmod``, so the ownership change cannot
clear bits). A default ACL on the directory still applies to the new file. On the weaker fallback
a writer that renames its own file over the target between the re-verify and our rename is
silently replaced: no ``stale``, no orphan copy (the descriptor held on the old file only sees
in-place writes). Native Windows is unsupported. A directory that is writable but not readable is
refused (``write_failed``).
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from . import (
    accepthooks,
    audit,
    gateway,
    hooks,
    leases,
    log,
    proposals,
    retention,
    sessioncleanup,
    sigexit,
    statedir,
    store,
    targets,
)
from .errors import CliError

if TYPE_CHECKING:
    from .applyflow import ConfirmedPlan
    from .commands.base import Invocation

Decision = Literal["written", "unchanged", "changed"]
HASH_READ_CAP = 16 * 1024 * 1024
"""The most a recovery read of the target takes; a longer file is not one this tool wrote."""
TEMP_RE = re.compile(r"^\.si-[0-9]{1,10}-[0-9a-f]{16}(?![\s\S])")
ATTEMPT_RE = audit.ATTEMPT_ID_RE
STUCK_NOTE = (
    "warning: an interrupted apply is stuck: an applies row could not be settled and needs"
    " manual attention"
)
DRAFT_STUCK_NOTE = (
    "warning: a drafting session could not be recovered this time (it is tried again by the"
    " next command)"
)
LOG_FAILED_NOTE = "warning: the log record of a recovered apply could not be written"
ORPHAN_PREFIX = ".si-orphan-"
PRE_IMAGE = "pre"
TEMP_TRIES = 8
RECOVERY_LOCK_WAIT = statedir.TARGET_LOCK_WAIT

_AUDIT_RESULT: dict[str, dict[Decision, str]] = {
    "accept": {"written": "applied", "unchanged": "failed", "changed": "stale"},
    "undo": {"written": "undone", "unchanged": "failed", "changed": "stale"},
}


def decide(current: str | None, pre_sha256: str, post_sha256: str) -> Decision:
    """The one hash decision of the live path and of recovery (``None``: the target is missing or
    fails a check)."""
    if current is not None and current == post_sha256:
        return "written"
    if current is not None and current == pre_sha256:
        return "unchanged"
    return "changed"


class Stale(Exception):
    """The target is no longer the verified file; nothing of ours is in its place."""


class Failed(Exception):
    """The write could not be completed (an I/O error, a refused precondition)."""


class LeaseLost(Exception):
    """The proposal's lease was taken over: stop, write nothing more."""


@dataclass
class Intent:
    """One ``applies`` row."""

    attempt_id: str
    proposal_id: str
    action: str
    target_path: str
    parent: str
    pre_sha256: str
    post_sha256: str
    temp_name: str
    backup_path: str | None
    audit_offset: int
    created_at: str
    target_dev: int | None = None
    target_ino: int | None = None
    temp_ino: int | None = None
    post_size: int | None = None


_COLUMNS = (
    "attempt_id, proposal_id, action, target_path, parent, pre_sha256, post_sha256, temp_name,"
    " backup_path, audit_offset, created_at, target_dev, target_ino, temp_ino, post_size"
)


def new_temp_name() -> str:
    """``.si-<pid>-<random>``: a name only this tool makes, in the target's own directory."""
    return f".si-{gateway.getpid()}-{secrets.token_hex(8)}"


# --- the intent row ---------------------------------------------------------------------------


def _insert_intent(db: store.Store, row: Intent) -> None:
    with db.write() as tx:
        tx.execute(
            f"INSERT INTO applies ({_COLUMNS}) VALUES ({', '.join('?' for _ in range(15))})",
            (
                row.attempt_id,
                row.proposal_id,
                row.action,
                row.target_path,
                row.parent,
                row.pre_sha256,
                row.post_sha256,
                row.temp_name,
                row.backup_path,
                row.audit_offset,
                row.created_at,
                row.target_dev,
                row.target_ino,
                row.temp_ino,
                row.post_size,
            ),
        )


_UPDATABLE = ("temp_name", "target_dev", "target_ino", "temp_ino")


def _update_intent(db: store.Store, attempt_id: str, **columns: object) -> None:
    if not columns or not set(columns) <= set(_UPDATABLE):
        raise ValueError("column not updatable")
    sets = ", ".join(f"{name} = ?" for name in columns)
    with db.write() as tx:
        tx.execute(
            f"UPDATE applies SET {sets} WHERE attempt_id = ?", [*columns.values(), attempt_id]
        )


def _delete_intent(db: store.Store, attempt_id: str) -> None:
    with db.write() as tx:
        tx.execute("DELETE FROM applies WHERE attempt_id = ?", (attempt_id,))


def _load_intents(conn: sqlite3.Connection) -> tuple[list[Intent], int]:
    """The valid rows and the number of rows outside the shapes this module writes (a tampered
    or foreign row is never acted on: it stays and keeps blocking its proposal)."""
    found = conn.execute(f"SELECT {_COLUMNS} FROM applies ORDER BY created_at, attempt_id")
    valid: list[Intent] = []
    invalid = 0
    fetched = found.fetchall()
    audit_size = audit.size() if fetched else 0  # no row, no audit file access
    for raw in fetched:
        row = Intent(*raw)
        try:
            fine = _valid(row, audit_size)
        except (TypeError, AttributeError):  # a NULL where a text belongs
            fine = False
        if fine:
            valid.append(row)
        else:
            invalid += 1
    return valid, invalid


def _count(value: object) -> bool:
    """A non-negative integer (a ``bool`` or a text from a tampered row is not one)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _valid(row: Intent, audit_size: int) -> bool:
    if not _count(row.audit_offset) or row.audit_offset > audit_size:
        return False
    optional = (row.target_dev, row.target_ino, row.temp_ino, row.post_size)
    if not all(v is None or _count(v) for v in optional):
        return False
    return not (
        ATTEMPT_RE.match(row.attempt_id) is None
        or TEMP_RE.match(row.temp_name) is None
        or row.action not in audit.ACTIONS
        or targets.path_error(row.target_path) is not None
        or not row.target_path.startswith("/")
        or row.parent != row.target_path.rsplit("/", 1)[0]
        or not row.target_path.rsplit("/", 1)[1]
        or audit.SHA256_RE.match(row.pre_sha256 or "") is None
        or audit.SHA256_RE.match(row.post_sha256 or "") is None
        or audit.PROPOSAL_ID_RE.match(row.proposal_id) is None
    )


# --- directory descriptors --------------------------------------------------------------------


def _split(path: str) -> tuple[list[str], str]:
    names = path.split("/")[1:]
    return names[:-1], names[-1]


def _ancestor_ok(info: os.stat_result) -> bool:
    """The Safe open's rule: no world-writable directory without the sticky bit on the way."""
    return not (info.st_mode & stat.S_IWOTH and not info.st_mode & stat.S_ISVTX)


def _walk_parent(parent_names: list[str]) -> int:
    """A real (``fsync``-able) directory descriptor for the target's directory, every component
    opened ``O_NOFOLLOW`` relative to the previous one. Raises ``Stale`` for a link, a missing
    or non-directory component or an unsafe ancestor, ``OSError`` for anything else."""
    held: list[int] = []
    try:
        current = gateway.open_root_dir()
        held.append(current)
        if not parent_names:
            return gateway.open_sync_dir_at(current, ".")
        for name in parent_names[:-1]:
            try:
                nxt = gateway.open_dir_at(current, name)
            except OSError as exc:
                raise _walk_error(exc) from None
            held.append(nxt)
            if not _ancestor_ok(gateway.fstat_fd(nxt)):
                raise Stale("an ancestor became world-writable")
            current = nxt
        try:
            final = gateway.open_sync_dir_at(current, parent_names[-1])
        except OSError as exc:
            raise _walk_error(exc) from None
        try:
            if not _ancestor_ok(gateway.fstat_fd(final)):
                raise Stale("the directory became world-writable")
        except BaseException:
            gateway.close_fd(final)
            raise
        return final
    finally:
        for fd in held:
            gateway.close_fd(fd)


def _walk_error(exc: OSError) -> Exception:
    import errno

    if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
        return Stale("the directory is gone or is a link")
    return exc


def _read_leaf(parent_fd: int, leaf: str, cap: int) -> tuple[os.stat_result, bytes, int]:
    """Open ``leaf`` below ``parent_fd`` without following a link and read it (at most
    ``cap + 1`` bytes); returns the ``fstat`` of the descriptor, the bytes and the descriptor
    (the caller closes it). ``Stale`` for a missing, linked or non-regular file."""
    import errno

    try:
        before = gateway.lstat_at(parent_fd, leaf)
        if not stat.S_ISREG(before.st_mode):
            raise Stale("the target is not a regular file")
        fd = gateway.open_file_at(parent_fd, leaf)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise Stale("the target is gone") from None
        raise
    try:
        info = gateway.fstat_fd(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            raise Stale("the target changed while it was opened")
        return info, gateway.read_fd(fd, cap), fd
    except BaseException:
        gateway.close_fd(fd)
        raise


def current_hash(path: str) -> str | None:
    """SHA-256 of the target (see ``current_state``)."""
    found = current_state(path)
    return None if found is None else found[0]


def current_state(path: str) -> tuple[str, int] | None:
    """``(sha256, size)`` of the target as a recovery or the end of a live apply sees it;
    ``None`` when it is missing, linked, not a regular file or longer than ``HASH_READ_CAP``."""
    parent_names, leaf = _split(path)
    try:
        parent_fd = _walk_parent(parent_names)
    except (Stale, OSError):
        return None
    try:
        info, data, fd = _read_leaf(parent_fd, leaf, HASH_READ_CAP)
        gateway.close_fd(fd)
        del info
        if len(data) > HASH_READ_CAP:
            return None
        return hashlib.sha256(data).hexdigest(), len(data)
    except (Stale, OSError):
        return None
    finally:
        gateway.close_fd(parent_fd)


# --- the temporary file: one rule for the live path and for recovery --------------------------


def settle_temp(parent_fd: int, row: Intent) -> int:
    """Remove the temporary file or the swapped-out original when it is provably ours, else move
    it aside as ``.si-orphan-<attempt_id>`` (never delete what we cannot account for).

    Returns 1 when a file was unlinked, else 0. A name that is absent, not a regular file or not
    owned by the user is left alone. The unlink matches the file's device and inode and its hash
    against what the apply recorded:

    * ``(target_dev, temp_ino)`` and the post hash: the temporary file, not exchanged;
    * ``(target_dev, target_ino)`` and the pre hash: the swapped-out original after the exchange;
    * ``temp_ino`` null (the crash was before the temporary file was recorded) and size 0.
    """
    try:
        info = gateway.lstat_at(parent_fd, row.temp_name)
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(info.st_mode) or info.st_uid != gateway.current_uid():
        return 0
    digest: str | None = None
    if info.st_size <= HASH_READ_CAP:
        try:
            fd = gateway.open_file_at(parent_fd, row.temp_name)
        except OSError:
            fd = -1
        if fd >= 0:
            try:
                opened = gateway.fstat_fd(fd)
                if (opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino):
                    digest = hashlib.sha256(gateway.read_fd(fd, HASH_READ_CAP)).hexdigest()
            finally:
                gateway.close_fd(fd)
    ours = (
        digest is not None
        and (
            (
                row.temp_ino is not None
                and (info.st_dev, info.st_ino) == (row.target_dev, row.temp_ino)
                and digest == row.post_sha256
            )
            or (
                row.target_ino is not None
                and (info.st_dev, info.st_ino) == (row.target_dev, row.target_ino)
                and digest == row.pre_sha256
            )
        )
    ) or (row.temp_ino is None and info.st_size == 0)
    if ours:
        again = gateway.lstat_at(parent_fd, row.temp_name)
        if (again.st_dev, again.st_ino) == (info.st_dev, info.st_ino):
            gateway.unlink_at(parent_fd, row.temp_name)
            return 1
        return 0
    orphan = ORPHAN_PREFIX + row.attempt_id
    try:
        gateway.lstat_at(parent_fd, orphan)
    except FileNotFoundError:
        gateway.rename_at(parent_fd, row.temp_name, orphan)
    return 0


# --- the pre-image copy -----------------------------------------------------------------------


def store_pre_image(state: statedir.StateDir, proposal_id: str, data: bytes) -> None:
    """``backups/<id>/pre`` from the verified in-memory bytes: a temp name, ``fsync``, rename,
    ``fsync`` the directory, re-read and hash. Raises ``Failed`` on any failure (no target write
    follows)."""
    expected = hashlib.sha256(data).hexdigest()
    temp = f".tmp-{secrets.token_hex(8)}"
    root = -1
    backups = -1
    folder = -1
    made = False
    try:
        root = gateway.open_sync_dir_path(str(state.root))
        backups = gateway.open_sync_dir_at(root, "backups")
        try:
            folder = gateway.open_sync_dir_at(backups, proposal_id)
        except FileNotFoundError:
            gateway.mkdir_at(backups, proposal_id, statedir.DIR_MODE)
            folder = gateway.open_sync_dir_at(backups, proposal_id)
        fd = gateway.create_excl_at(folder, temp, statedir.FILE_MODE)
        made = True
        try:
            gateway.write_all(fd, data)
            gateway.fsync_fd(fd)
        finally:
            gateway.close_fd(fd)
        gateway.rename_at(folder, temp, PRE_IMAGE)
        made = False
        gateway.fsync_fd(folder)
        again = gateway.read_nofollow_below(
            str(state.root), ("backups", proposal_id, PRE_IMAGE), len(data)
        )
        if (
            not again.regular
            or again.truncated
            or hashlib.sha256(again.data).hexdigest() != expected
        ):
            raise Failed("the pre-image copy does not read back")
    except Failed:
        raise
    except OSError as exc:
        raise Failed("the pre-image copy could not be written") from exc
    finally:
        if made and folder >= 0:
            try:
                gateway.unlink_at(folder, temp)
            except OSError:
                pass
        for fd in (folder, backups, root):
            if fd >= 0:
                gateway.close_fd(fd)


def remove_pre_image(state: statedir.StateDir, proposal_id: str) -> bool:
    """Delete every entry of ``backups/<id>`` (``pre`` and a partial ``.tmp-*`` copy a kill left)
    and the directory (best effort; the copy is a retention matter, never a reason to fail).
    Returns True when the directory itself is gone afterwards by this call."""
    root = backups = folder = -1
    try:
        root = gateway.open_sync_dir_path(str(state.root))
        backups = gateway.open_sync_dir_at(root, "backups")
        folder = gateway.open_sync_dir_at(backups, proposal_id)
        for name in gateway.list_dir_fd(folder):  # ``pre`` and any partial ``.tmp-*`` copy
            try:
                gateway.unlink_at(folder, name)
            except OSError:
                continue
        gateway.close_fd(folder)
        folder = -1
        return gateway.rmdir_at(backups, proposal_id)
    except OSError:
        return False
    finally:
        for fd in (folder, backups, root):
            if fd >= 0:
                gateway.close_fd(fd)


# --- the write sequence -----------------------------------------------------------------------


@dataclass
class Sequence:
    """Steps 4 of the module doc for one attempt. ``run`` raises ``Stale``, ``Failed``,
    ``LeaseLost`` or an ``OSError``; ``weaker`` and ``notes`` say what happened on the way."""

    db: store.Store
    row: Intent
    identity: targets.FileIdentity
    post: bytes
    keep: Callable[[], None]
    weaker: bool = False
    notes: list[str] = field(default_factory=list)
    exchanged: bool = False
    """The names were swapped (and not swapped back): the temp name then holds the original."""
    verified: os.stat_result | None = None
    """The ``fstat`` of the target as verified: what the swapped-out file must still look like."""

    def run(self) -> None:
        parent_names, leaf = _split(self.row.target_path)
        parent_fd = _walk_parent(parent_names)
        old_fd = -1
        try:
            if not gateway.dir_writable(parent_fd):
                raise Failed("the directory is not writable")
            old_fd, first = self._verify(parent_fd, leaf)
            self.verified = first
            gateway.fsync_fd(parent_fd)  # fail before any write when the directory cannot sync
            self._create_temp_and_fill(parent_fd, first)
            self.keep()
            self._reverify(parent_fd, leaf, old_fd, first)
            self._swap(parent_fd, leaf, old_fd)
        finally:
            if old_fd >= 0:
                gateway.close_fd(old_fd)
            try:
                self._drop_unexchanged_temp(parent_fd)
                settle_temp(parent_fd, self.row)
            except OSError as exc:
                self.notes.append(f"the temporary file could not be settled ({exc.strerror})")
            gateway.close_fd(parent_fd)

    def _drop_unexchanged_temp(self, parent_fd: int) -> None:
        """This process created the temporary file (``O_EXCL``, inode recorded) and no exchange
        happened, so the file under that name and inode is ours whatever it holds (a write that
        failed half way): remove it. Recovery, which cannot know that, keeps such a file aside."""
        if self.exchanged or self.row.temp_ino is None:
            return
        try:
            info = gateway.lstat_at(parent_fd, self.row.temp_name)
        except FileNotFoundError:
            return
        if stat.S_ISREG(info.st_mode) and info.st_ino == self.row.temp_ino:
            gateway.unlink_at(parent_fd, self.row.temp_name)

    def _verify(self, parent_fd: int, leaf: str) -> tuple[int, os.stat_result]:
        """Open the target, check it is the confirmed file (identity, one link, owner, bits)."""
        want = self.identity
        info, data, fd = _read_leaf(parent_fd, leaf, want.size)
        try:
            found = targets.FileIdentity(
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_uid,
                len(data),
                hashlib.sha256(data).hexdigest(),
            )
            if found != want:
                raise Stale("the target is not the file that was confirmed")
            if info.st_nlink != 1:
                raise Stale("the target gained a hard link")
            if info.st_uid != gateway.current_uid():
                raise Stale("the target is not ours")
            if info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
                raise Stale("the target has special mode bits")
            _update_intent(
                self.db, self.row.attempt_id, target_dev=info.st_dev, target_ino=info.st_ino
            )
            self.row.target_dev, self.row.target_ino = info.st_dev, info.st_ino
        except BaseException:
            gateway.close_fd(fd)
            raise
        return fd, info

    def _create_temp_and_fill(self, parent_fd: int, first: os.stat_result) -> None:
        fd = -1
        for attempt in range(TEMP_TRIES):
            if attempt:
                self.row.temp_name = new_temp_name()
            _update_intent(self.db, self.row.attempt_id, temp_name=self.row.temp_name)
            try:
                fd = gateway.create_excl_at(parent_fd, self.row.temp_name, 0o600)
                break
            except FileExistsError:
                # A name that exists is not ours: the row names a fresh one before the next try
                # (``settle_temp`` never touches a file the row does not account for as empty).
                self.row.temp_ino = None
                continue
        if fd < 0:
            raise Failed("no free temporary file name")
        try:
            made = gateway.fstat_fd(fd)
            _update_intent(self.db, self.row.attempt_id, temp_ino=made.st_ino)
            self.row.temp_ino = made.st_ino
            gateway.write_all(fd, self.post)
            if first.st_gid != made.st_gid:  # the group first: a chown may clear mode bits
                try:
                    gateway.fchown_group_fd(fd, first.st_gid)
                except PermissionError:
                    pass  # "owner where possible": a group we are not in stays ours
            gateway.fchmod_fd(fd, stat.S_IMODE(first.st_mode))
            gateway.fsync_fd(fd)
        finally:
            gateway.close_fd(fd)

    def _reverify(self, parent_fd: int, leaf: str, old_fd: int, first: os.stat_result) -> None:
        """The path still names the verified inode, size and mtime are unchanged, same hash."""
        now = gateway.lstat_at(parent_fd, leaf)
        same = (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns, now.st_mode, now.st_uid) == (
            first.st_dev,
            first.st_ino,
            first.st_size,
            first.st_mtime_ns,
            first.st_mode,
            first.st_uid,
        ) and now.st_nlink == 1
        if not same:
            raise Stale("the target changed before the swap")
        data = gateway.read_fd_from_start(old_fd, self.identity.size)
        if (
            len(data) != self.identity.size
            or hashlib.sha256(data).hexdigest() != self.row.pre_sha256
        ):
            raise Stale("the target's bytes changed before the swap")

    def _swap(self, parent_fd: int, leaf: str, old_fd: int) -> None:
        temp = self.row.temp_name
        if gateway.exchange_supported():
            try:
                gateway.rename_exchange_at(parent_fd, temp, leaf)
            except OSError as exc:
                if exc.errno not in gateway.UNSUPPORTED_EXCHANGE_ERRNOS:
                    raise
                self.weaker = True
            else:
                self.exchanged = True
        else:
            self.weaker = True
        if self.weaker:
            self._replace(parent_fd, leaf, old_fd)
        else:
            self._check_swapped_out(parent_fd, leaf)
            self._remove_old(parent_fd)
        gateway.fsync_fd(parent_fd)

    def _swapped_out_is_original(self, parent_fd: int) -> bool:
        """The file now under the temp name is the verified one: same device and inode, one link,
        same mode and owner, same bytes. A read error counts as a mismatch."""
        try:
            info, data, fd = _read_leaf(parent_fd, self.row.temp_name, self.identity.size)
        except (Stale, OSError):
            return False
        gateway.close_fd(fd)
        first = self.verified
        return (
            (info.st_dev, info.st_ino) == (self.identity.dev, self.identity.ino)
            and info.st_nlink == 1
            and first is not None
            and (info.st_mode, info.st_uid) == (first.st_mode, first.st_uid)
            and hashlib.sha256(data).hexdigest() == self.row.pre_sha256
        )

    def _check_swapped_out(self, parent_fd: int, leaf: str) -> None:
        """After the exchange the temp name holds what was at the target: it must be the verified
        original; otherwise exchange back (their file returns) and report ``stale``."""
        if self._swapped_out_is_original(parent_fd):
            return
        temp = self.row.temp_name
        placed = gateway.lstat_at(parent_fd, leaf)
        if (placed.st_dev, placed.st_ino) != (self.row.target_dev, self.row.temp_ino):
            # Something else renamed over the target after our exchange: nothing safe to swap.
            raise Failed("the target was replaced again during the exchange")
        gateway.rename_exchange_at(parent_fd, temp, leaf)
        self.exchanged = False
        gateway.fsync_fd(parent_fd)
        raise Stale("the exchanged-out file is not the confirmed original")

    def _remove_old(self, parent_fd: int) -> None:
        """Unlink the swapped-out original (it is the verified inode; anything else stays)."""
        temp = self.row.temp_name
        info = gateway.lstat_at(parent_fd, temp)
        if (info.st_dev, info.st_ino) == (self.identity.dev, self.identity.ino):
            gateway.unlink_at(parent_fd, temp)

    def _replace(self, parent_fd: int, leaf: str, old_fd: int) -> None:
        """The weaker fallback: ``rename`` over the target, then check the replaced file through
        the descriptor held on it; bytes written meanwhile are kept aside, never discarded."""
        gateway.rename_at(parent_fd, self.row.temp_name, leaf)
        self.notes.append("weaker_apply_guarantee")
        data = gateway.read_fd_from_start(old_fd, self.identity.size + HASH_READ_CAP)
        if hashlib.sha256(data).hexdigest() == self.row.pre_sha256:
            return
        orphan = ORPHAN_PREFIX + self.row.attempt_id
        fd = gateway.create_excl_at(parent_fd, orphan, 0o600)
        try:
            gateway.write_all(fd, data)
            gateway.fsync_fd(fd)
        finally:
            gateway.close_fd(fd)
        self.notes.append(f"the replaced file changed during the swap; its bytes are in {orphan}")


# --- the lease --------------------------------------------------------------------------------


class _Keepalive:
    """Renews the proposal's lease at every phase boundary (no timer: the writes are short)."""

    def __init__(self, db: store.Store, lease: leases.Lease) -> None:
        self.db = db
        self.lease = lease

    def __call__(self) -> None:
        # A lapsed lease is never revived: lease-free writers may have changed the proposal.
        renewed = leases.renew(self.db, self.lease, allow_lapsed=False)
        if renewed is None:
            raise LeaseLost("the lease was taken over or had lapsed")
        self.lease = renewed


# --- hooks (``accepthooks.py``) ---------------------------------------------------------------


def pre_accept_hook(c: ConfirmedPlan, _inv: Invocation) -> tuple[str, ...]:
    """The ``pre-accept`` hook (Accept order step 13): exit 11 vetoes, 13 holds (both raise a
    ``CliError``); the intent row, the audit record and the write have not happened yet. Returns
    the hooks' ``decision_id`` values. Never called from recovery."""
    return accepthooks.run_pre_accept(c, _Keepalive(c.db, c.lease))


def post_accept_hook(
    c: ConfirmedPlan, _inv: Invocation, result: str, post_sha256: str | None
) -> None:
    """The ``post-accept`` hook: after the outcome record, the state change and the release of
    the lease and the target lock (``ConfirmedPlan.after_release``); best effort, at most once;
    nothing it does changes the stored result. Never called from recovery."""
    accepthooks.run_post_accept(c, result, post_sha256)


def _after_release(
    c: ConfirmedPlan,
    inv: Invocation,
    after: proposals.Proposal | None,
    result: str,
    post_sha256: str | None,
    entered: bool,
    signalled: bool,
) -> None:
    """Accept order step 15, after the lock and the lease are released: forget the draft session
    (``accept`` only), then ``post-accept``. The result is stored: nothing here changes it, so an
    error, or a signal while the session is forgotten or a hook runs, ends the phase and is
    dropped. ``signalled``: a signal is already propagating, so its exit code wins, the forget
    still runs and the post hook is skipped."""
    try:
        if c.derived.action == "accept" and after is not None and entered:
            sessioncleanup.forget_after_state_entry(c.db, after)  # prune retries a failure
    except sigexit.SignalExit:
        return  # the remaining steps are skipped; the stored result is reported as usual
    except Exception:  # noqa: BLE001  (best effort: nothing here changes the stored result)
        pass
    if signalled:
        return
    # Separate phases: an error in the post-accept payload or hook must not skip the attention
    # hook (``write_failed``); a signal ends both, and is never retried.
    try:
        post_accept_hook(c, inv, result, post_sha256)
    except sigexit.SignalExit:
        return
    except Exception:  # noqa: BLE001  (a payload that cannot be built changes nothing stored)
        pass
    try:
        if c.derived.action == "accept" and after is not None and entered:
            hooks.fire_post_attention(c.cfg, after, "draft_failed")  # only a ``failed`` row
    except sigexit.SignalExit:
        pass
    except Exception:  # noqa: BLE001
        pass


# --- the outcome ------------------------------------------------------------------------------


def _fields_for(
    action: str, decided: Decision, written: tuple[str, int] | None
) -> tuple[str | None, str | None, dict[str, Any]]:
    """The event, the reason and the payload columns of the state change (``None``: the state
    stays, as for a failed or stale ``undo``)."""
    fields: dict[str, Any] = {}
    if written is not None:
        fields = {"target_sha256": written[0], "target_size": written[1]}
    if action == "accept":
        if decided == "written":
            return "accept_applied", None, fields
        if decided == "unchanged":
            return "accept_failed", "write_failed", {}
        return "accept_stale", None, {}
    if decided == "written":
        return "undo_done", None, fields
    return None, None, {}


def _entered_a_state(action: str, decided: Decision) -> bool:
    """False for a failed or stale ``undo``: the proposal stays ``applied`` and has entered no
    state to log."""
    return _fields_for(action, decided, None)[0] is not None


def _commit_outcome(
    db: store.Store,
    lease: leases.Lease,
    row: Intent,
    decided: Decision,
    written: tuple[str, int] | None,
) -> proposals.Proposal | None:
    """The state change (compare-and-set, fenced on the lease) and the deletion of the intent
    row in one transaction. Returns the proposal as stored afterwards."""
    event, reason, fields = _fields_for(row.action, decided, written)
    with db.write() as tx:
        if event is not None:
            proposals.transition(
                tx, row.proposal_id, event, lease=lease, reason=reason, fields=fields
            )
        tx.execute("DELETE FROM applies WHERE attempt_id = ?", (row.attempt_id,))
        return proposals.get(tx, row.proposal_id)


def _drop_failed_pre_image(state: statedir.StateDir, row: Intent, decided: Decision) -> None:
    """Pre-image copy per the table: accept ``unchanged`` removes it (``stale`` keeps it: it may
    be the only copy of the original); undo ``written`` removes it (the proposal is ``undone``);
    an undo that did not write keeps it, the proposal stays ``applied`` and can be retried.
    Called after the state change is committed, so a crash in between leaves a copy that the next
    ``prune`` removes (an ``undone`` proposal keeps none)."""
    if (row.action, decided) in (("accept", "unchanged"), ("undo", "written")):
        remove_pre_image(state, row.proposal_id)


@dataclass(frozen=True)
class Outcome:
    decided: Decision
    audit_result: str
    weaker: bool
    notes: tuple[str, ...]
    proposal: proposals.Proposal | None


def _recheck_after_hook(c: ConfirmedPlan) -> None:
    """After a hook (which may take long) the proposal must still be the confirmed one: read its
    state and revision again under the lease, nothing is written otherwise."""
    p = c.derived.proposal
    with c.db.read() as conn:
        again = proposals.get(conn, p.id)
    wanted = "ready" if c.derived.action == "accept" else "applied"
    if again is None:
        raise CliError("not_found")
    if again.state != wanted or again.data["revision"] != p.data["revision"]:
        raise CliError("refused.not_ready", state=again.state, expected=[wanted])


def execute(c: ConfirmedPlan, inv: Invocation) -> int:
    """Accept order step 13 on, for an accept or an undo plan."""
    outcome = apply_confirmed(c, inv)
    if outcome.decided == "unchanged":
        raise CliError("failed.write_failed")
    if outcome.decided == "changed":
        raise CliError("refused.stale")
    return _report(c, inv, outcome)


def _report(c: ConfirmedPlan, inv: Invocation, outcome: Outcome) -> int:
    d = c.derived
    after = outcome.proposal
    if after is None:
        raise proposals.corrupt()
    warnings = [w for w in d.warnings]
    if outcome.weaker and "weaker_apply_guarantee" not in warnings:
        warnings.append("weaker_apply_guarantee")
    result = outcome.audit_result
    obj = proposals.to_object(after)
    obj["warnings"] = [w for w in warnings if w in _PROPOSAL_WARNINGS]
    obj["changed_lines"] = d.summary["added_lines"] + d.summary["removed_lines"]
    obj["changed_ratio"] = d.summary["changed_ratio"]
    document = {
        "action": d.action,
        "result": result,
        "proposal": obj,
        "plan_sha256": d.plan_sha256,
        "warnings": warnings,
    }
    if inv.json:
        inv.emit(document)
    else:
        inv.say(f"{result} {after.id}")
    return 0


_PROPOSAL_WARNINGS = frozenset(
    {
        "changed_share_above_half_cap",
        "trust_key_changed",
        "retro_redacted",
        "weaker_apply_guarantee",
        "last_revision_failed",
        "context_truncated",
        "context_skipped",
    }
)


def apply_confirmed(c: ConfirmedPlan, inv: Invocation) -> Outcome:
    """Run the sequence and record the outcome; returns it for any decision (the caller maps it
    to an exit). Raises ``CliError`` for an audit or store failure, with the intent row kept
    whenever the target may have changed."""
    d = c.derived
    p = d.proposal
    keep = _Keepalive(c.db, c.lease)
    if d.action == "undo" and hashlib.sha256(d.post).hexdigest() != p.data["pre_sha256"]:
        # The held bytes are the stored pre-image (step 12 re-ran step 6): nothing else is ever
        # written by an undo, and this is checked before any hook runs.
        raise CliError("refused.backup_corrupt")
    try:
        keep()
        found = pre_accept_hook(c, inv)  # step 13
        if not isinstance(found, tuple) or not all(
            isinstance(i, str) and audit.DECISION_ID_RE.fullmatch(i) for i in found
        ):
            raise CliError("internal")  # a malformed seam answer fails closed
        keep()  # a lapsed lease is not renewed: LeaseLost
        _recheck_after_hook(c)
    except LeaseLost:
        raise CliError("refused.already_running") from None
    # The command's own ids first, then the hooks' (no repeats, at most ``MAX_DECISION_IDS``).
    decision_ids = list(c.decision_ids)
    decision_ids.extend(i for i in found if i not in decision_ids)
    if len(decision_ids) > audit.MAX_DECISION_IDS:
        inv.note("warning: decision_ids_truncated")
    decision_ids = decision_ids[: audit.MAX_DECISION_IDS]
    obj = proposals.to_object(p)
    pending = audit.prepare(
        audit.AuditContext(
            actor=c.actor,
            actor_source=c.actor_source,
            stdin_tty=c.stdin_tty,
            action=d.action,
            target=d.plan.path,
            inputs=audit.AuditInputs(
                proposal_id=p.id,
                retro_id=obj["retro_id"],
                candidate_id=obj["candidate_id"],
                revision=obj["revision"],
                plan_sha256=d.plan_sha256,
                tier=d.tier,
                pre_sha256=d.identity.sha256,
                post_sha256=hashlib.sha256(d.post).hexdigest(),
            ),
            decision_ids=tuple(decision_ids),
        )
    )
    parent_names, leaf = _split(d.plan.path)
    row = Intent(
        attempt_id=pending.attempt_id,
        proposal_id=p.id,
        action=d.action,
        target_path=d.plan.path,
        parent="/" + "/".join(parent_names) if parent_names else "",
        pre_sha256=d.identity.sha256,
        post_sha256=hashlib.sha256(d.post).hexdigest(),
        temp_name=new_temp_name(),
        backup_path=f"backups/{p.id}/{PRE_IMAGE}" if d.action == "accept" else None,
        audit_offset=pending.offset,
        created_at=store.format_ts(gateway.now()),
        post_size=len(d.post),
    )
    del leaf
    _insert_intent(c.db, row)  # the intent row is written BEFORE the attempted record
    try:
        pending.attempted()
    except CliError:
        _delete_intent(c.db, row.attempt_id)  # nothing was appended; nothing is written
        raise
    sequence = Sequence(c.db, row, d.identity, d.post, keep)
    kind: Literal["written", "stale", "failed"] = "written"
    try:
        if d.action == "accept":
            store_pre_image(c.state, p.id, d.pre)
            keep()
        sequence.run()
    except Stale:
        kind = "stale"
    except LeaseLost:
        raise CliError("refused.already_running") from None
    except (OSError, Failed, ValueError, sqlite3.Error, CliError) as exc:
        kind = "failed"
        sequence.notes.append(f"the write failed ({type(exc).__name__})")
    seen = current_state(d.plan.path)
    decided = decide(None if seen is None else seen[0], row.pre_sha256, row.post_sha256)
    if kind == "written":
        decided = "written"
    elif kind == "stale" and decided == "unchanged":
        decided = "changed"  # the sequence saw a change the hash alone does not show
    result = _AUDIT_RESULT[d.action][decided]
    pending.finish(result)
    # A completed write records what it wrote, never a fresh read (an editor may have saved since,
    # or the target may be gone).
    written = (row.post_sha256, len(d.post)) if decided == "written" else seen
    after = _commit_outcome(c.db, c.lease, row, decided, written)
    _drop_failed_pre_image(c.state, row, decided)
    for note in sequence.notes:
        inv.note(f"warning: {note}")
    if (
        after is not None
        and _entered_a_state(d.action, decided)
        and not retention.log_entered(after, inv.actor, decision_ids)
    ):
        inv.note("warning: the log record could not be written")
    # Step 15 and the post hook run once the caller has released the lease and the target lock.
    c.after_release.append(
        lambda signalled: _after_release(
            c,
            inv,
            after,
            result,
            row.post_sha256 if decided == "written" else None,
            _entered_a_state(d.action, decided),
            signalled,
        )
    )
    return Outcome(decided, result, sequence.weaker, tuple(sequence.notes), after)


# --- recovery ---------------------------------------------------------------------------------


@dataclass
class Recovery:
    """What ``recover`` did: one entry per settled attempt."""

    recovered: list[dict[str, object]] = field(default_factory=list)
    busy: int = 0
    pending: int = 0
    """Rows whose proposal lease is live (an apply is running): left alone."""
    temp_files: int = 0
    stuck: int = 0
    """Rows that could not be settled (a changed proposal state): left for a person."""
    log_failures: int = 0
    """Settled rows whose ``recovered`` log record could not be written."""
    draft_stuck: int = 0
    """Drafting or edit-run rows (``recovery.py``) that could not be settled this time."""
    sessions: int = 0
    """Draft sessions the recovery of a drafting row forgot (``prune`` counts them)."""
    session_artifacts: int = 0
    """Frozen artifact copies those sessions held."""
    forget_notes: list[str] = field(default_factory=list)
    """Notes of those forgets (a session claude-session purges later)."""

    @property
    def warnings(self) -> list[str]:
        return ["recovery_busy"] if self.busy else []

    @property
    def notes(self) -> list[str]:
        """Text for standard error (the warning enum is closed, so this is a note)."""
        notes = [STUCK_NOTE] if self.stuck else []
        if self.draft_stuck:
            notes.append(DRAFT_STUCK_NOTE)
        if self.log_failures:
            notes.append(LOG_FAILED_NOTE)
        notes.extend(self.forget_notes)
        return notes


def recover(db: store.Store, state: statedir.StateDir) -> Recovery:
    """Settle every ``applies`` row whose proposal lease has expired (never under ``--dry-run``;
    the caller decides). Idempotent; fires no hooks; takes the lease and the per-target lock of
    each row (10 s, else the row is skipped and counted as ``busy``)."""
    report = Recovery()
    with db.read() as conn:
        rows, report.stuck = _load_intents(conn)
    for row in rows:
        try:
            try:
                lease = leases.acquire(db, row.proposal_id)
            except CliError as exc:
                if exc.details.get("reason") != "already_running":
                    raise
                report.pending += 1
                continue
            try:
                _recover_one(db, state, row, lease, report)
            finally:
                leases.release(db, lease)
        except (ValueError, OSError):  # a per-row failure: the row stays and is counted
            report.stuck += 1  # a CliError here is a store or state-dir error: it propagates
    return report


def _fresh_row(db: store.Store, attempt_id: str) -> Intent | None | Literal["invalid"]:
    """The row as it is now (``None``: settled meanwhile)."""
    with db.read() as conn:
        raw = conn.execute(
            f"SELECT {_COLUMNS} FROM applies WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        if raw is None:
            return None
        fresh = Intent(*raw)
        try:
            return fresh if _valid(fresh, audit.size()) else "invalid"
        except (TypeError, AttributeError):
            return "invalid"


def _recorded_decision(row: Intent) -> Decision | None:
    """The decision of the outcome record already written for this attempt, if any."""
    for record in audit.read(row.audit_offset):
        if record.get("attempt_id") == row.attempt_id and record.get("result") != "attempted":
            for decision, result in _AUDIT_RESULT[row.action].items():
                if result == record.get("result"):
                    return decision
    return None


def _recover_one(
    db: store.Store, state: statedir.StateDir, row: Intent, lease: leases.Lease, report: Recovery
) -> None:
    try:
        lock = statedir.target_lock(state, row.target_path, timeout=RECOVERY_LOCK_WAIT)
        lock.__enter__()
    except CliError as exc:
        if exc.details.get("reason") != "already_running":
            raise
        report.busy += 1
        return
    try:
        found = _fresh_row(db, row.attempt_id)  # settled or changed since the list was read
        if found is None:
            return
        if isinstance(found, str) or found.proposal_id != row.proposal_id:
            report.stuck += 1
            return
        row = found
        parent_names, _leaf = _split(row.target_path)
        try:
            parent_fd = _walk_parent(parent_names)
        except (Stale, OSError):
            parent_fd = -1
        if parent_fd >= 0:
            try:
                report.temp_files += settle_temp(parent_fd, row)
            finally:
                gateway.close_fd(parent_fd)
        seen = current_state(row.target_path)
        # An outcome record that is already written decides the state (never the disk again).
        recorded = _recorded_decision(row)
        decided = recorded or decide(
            None if seen is None else seen[0], row.pre_sha256, row.post_sha256
        )
        result = _AUDIT_RESULT[row.action][decided]
        audit.recover(row.attempt_id, row.audit_offset, result)
        matches = seen is not None and seen[0] == row.post_sha256
        written: tuple[str, int] | None = seen if matches else None
        if recorded == "written" and row.post_size is not None:
            # As the live path: what the write recorded, whatever the disk holds now.
            written = (row.post_sha256, row.post_size)
        try:
            after = _commit_outcome(db, lease, row, decided, written)
        except CliError:
            report.stuck += 1
            return
        _drop_failed_pre_image(state, row, decided)
        if after is not None and _entered_a_state(row.action, decided):
            retention.log_entered(after, None, [])
        report.recovered.append(  # settled: from here on the row is never counted stuck
            {
                "attempt_id": row.attempt_id,
                "proposal_id": row.proposal_id,
                "kind": "apply",
                "result": result,
            }
        )
        try:
            log.recovered(
                attempt_id=row.attempt_id,
                proposal_id=row.proposal_id,
                apply_action=row.action,
                result=result,
            )
        except Exception:  # the settled row stays settled; the log gap is noted
            report.log_failures += 1
    finally:
        lock.__exit__(None, None, None)
