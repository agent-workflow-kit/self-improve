"""Child process of the live kill test (never imported by the live module; run as
``python -I livechild.py``).

``argv``: the private home, a JSON file holding ``{"findings": [...], "candidates": [...],
"programs": {"claude-session": PATH, "session-audit": PATH}}``, then the ``self-improve``
arguments. It forbids the real home, points the gateway at the private one, installs the same
rails as the parent (the two-binary ``gateway.run`` allowlist, no real crontab), substitutes the
candidate of the real retro (read through the real ``session-audit``) and runs the CLI in this
process, so the parent can SIGKILL exactly this PID mid-draft. No other program is started by
this script itself.
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # -I drops the script directory

from self_improve import gateway, retro  # noqa: E402
from self_improve.cli import main  # noqa: E402
from tests import livedraft  # noqa: E402


def install(home: str, swap: dict[str, Any], gw: Any = gateway, retro_module: Any = retro) -> None:
    """Apply every rail and the candidate swap to this process."""
    gw.forbid_home(gw._password_home())
    gw.home_dir = lambda: home
    _, patches = livedraft.rails_patches(gw.run, swap["programs"])
    for name, value in patches.items():
        setattr(gw, name, value)
    retro_module.read_retro = livedraft.swap_read_retro(
        retro_module.read_retro,
        dataclasses.replace,
        swap["findings"][0],
        swap["candidates"][0],
    )


if __name__ == "__main__":
    home_arg, substitute, *args = sys.argv[1:]
    with open(substitute, encoding="utf-8") as handle:
        install(home_arg, json.load(handle))
    raise SystemExit(main(args))
