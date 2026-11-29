"""Golden-file helper: compare text against ``tests/golden/<name>``.

Run ``pytest --update-golden`` to (re)write the files; review the diff before committing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"


@dataclass(frozen=True)
class Golden:
    root: Path = GOLDEN_DIR
    update: bool = False

    def check(self, name: str, text: str) -> None:
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"golden name must be relative and stay inside the root: {name!r}")
        path = self.root / name
        if self.update:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return
        assert path.is_file(), f"missing golden file {path}; run pytest --update-golden"
        expected = path.read_text(encoding="utf-8")
        assert text == expected, f"output differs from golden file {path}"

    def check_json(self, name: str, document: Any) -> None:
        """Compare a JSON document in the tool's output form (ASCII, sorted keys, newline)."""
        self.check(name, json.dumps(document, ensure_ascii=True, indent=2, sort_keys=True) + "\n")
