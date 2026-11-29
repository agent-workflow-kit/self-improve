"""Test-side control of the fake ``crontab`` in ``tests/fakebin`` (see its docstring)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class FakeCrontab:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self._script: dict[str, Any] = {}

    @property
    def store(self) -> Path:
        return self.root / "crontab"

    def put(self, data: bytes | str) -> None:
        self.store.write_bytes(data.encode() if isinstance(data, str) else data)

    def get(self) -> bytes | None:
        return self.store.read_bytes() if self.store.exists() else None

    def script(self, step: str, *specs: dict[str, Any]) -> None:
        self._script[step] = specs[0] if len(specs) == 1 else list(specs)
        (self.root / "script.json").write_text(json.dumps(self._script))

    def calls(self) -> list[dict[str, Any]]:
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def writes(self) -> int:
        return sum(1 for c in self.calls() if c["argv"] == ["-"])
