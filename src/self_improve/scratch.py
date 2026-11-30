"""A private temporary state directory for the plan check that must write nothing of ours.

``propose --dry-run`` and ``validate --probe`` run ``claude-session start --dry-run`` with
placeholder files. Those live in a directory of their own (0700, with a ``tmp`` directory inside
it, as the state directory has), never in self-improve's state directory, and are removed again.
This is the one place that makes such a directory.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

from .statedir import StateDir


@contextlib.contextmanager
def private_state(prefix: str = "self-improve-") -> Iterator[StateDir]:
    """A ``StateDir`` on a new private directory (named ``prefix`` plus random), removed when the
    block ends.

    Any failure while the directory is made (the ``tmp`` ``mkdir`` included) removes the root
    again, so nothing is left behind; a failure while removing it is ignored (the directory is
    private and empty or holds only what the plan check could not remove).
    """
    root = tempfile.mkdtemp(prefix=prefix)  # 0700
    scratch_dir = os.path.join(root, "tmp")
    try:
        os.mkdir(scratch_dir, 0o700)
    except BaseException:
        with contextlib.suppress(OSError):
            os.rmdir(root)
        raise
    try:
        yield StateDir(Path(root))
    finally:
        for path in (scratch_dir, root):
            with contextlib.suppress(OSError):
                os.rmdir(path)
