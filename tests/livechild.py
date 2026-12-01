"""Child process of the live kill test (never imported; run as ``python -I livechild.py``).

``argv``: the private home, a JSON file holding ``{"findings": [...], "candidates": [...]}``, then
the ``self-improve`` arguments. It forbids the real home, points the gateway at the private one,
substitutes the candidates of the real retro (read through the real ``session-audit``) and runs
the CLI in this process, so the parent can SIGKILL exactly this PID mid-draft. No other program is
started by this script itself.
"""

from __future__ import annotations

import dataclasses
import json
import sys

from self_improve import gateway, retro
from self_improve.cli import main

home, substitute, *args = sys.argv[1:]
gateway.forbid_home(gateway._password_home())
gateway.home_dir = lambda: home
with open(substitute, encoding="utf-8") as handle:
    swap = json.load(handle)
real_read = retro.read_retro


def read_retro(retro_id: str, **kwargs: bool) -> retro.Retro:
    found = real_read(retro_id, **kwargs)
    return dataclasses.replace(found, findings=swap["findings"], candidates=swap["candidates"])


retro.read_retro = read_retro
raise SystemExit(main(args))
