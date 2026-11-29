"""Test-side control of the fake ``claude-session`` and ``session-audit`` in ``tests/fakebin``.

A script maps ``"<tool>:<step>"`` to a spec, or to a list of specs consumed one per call (the
last repeats). A spec is ``{"exit": int, "stderr": str, "doc": {...}, "raw": str, "delay": s}``:
``doc`` is deep-merged over the fake's valid default document, ``raw`` replaces stdout verbatim.
A failing spec (nonzero ``exit`` without ``raw``) prints on stdout what the real tool prints with
``--json`` for that step and exit code: the error envelope, or the outcome object for exec and
resume exits 11 to 18, or the start launch_failed envelope; ``doc`` is merged over it.
``{"outcome": "<token>"}`` on exec or resume answers with that outcome (exit code and document
kept consistent; a contradicting ``exit`` is refused with exit 99). Every call, rejected ones
included (step ``rejected``), is logged. Steps:
claude-session ``version start start_dry_run exec exec_dry_run status resume
resume_dry_run stop forget``; session-audit ``version retro_list retro_show``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CONFIG_ENV = "SELF_IMPROVE_FAKE_CONFIG"


class FakeScript:
    def __init__(self, path: Path, log: Path) -> None:
        self.path = path
        self.log = log
        self._steps: dict[str, Any] = {}
        self._retros: list[str] | None = None
        self._write()

    def _write(self) -> None:
        config: dict[str, Any] = {"log": str(self.log), "steps": self._steps}
        if self._retros is not None:
            config["retros"] = self._retros
        self.path.write_text(json.dumps(config))

    def retros(self, *ids: str) -> None:
        """The retro ids session-audit knows (listed by ``retro list``, shown by ``retro show``)."""
        self._retros = list(ids)
        self._write()

    def outcome(self, step: str, token: str, **doc: Any) -> None:
        """Script exec or resume to end with outcome ``token`` (its exit code follows)."""
        self.script("claude-session", step, {"outcome": token, "doc": doc})

    def script(self, tool: str, step: str, *specs: dict[str, Any]) -> None:
        self._steps[f"{tool}:{step}"] = specs[0] if len(specs) == 1 else list(specs)
        self._write()

    def fail(
        self, tool: str, step: str, *, code: int = 1, stderr: str = "scripted failure"
    ) -> None:
        self.script(tool, step, {"exit": code, "stderr": stderr})

    def calls(self, tool: str | None = None) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text().splitlines() if line]
        return [r for r in rows if tool is None or r["tool"] == tool]
