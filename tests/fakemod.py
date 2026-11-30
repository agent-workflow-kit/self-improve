"""The fake ``claude-session`` loaded as a module, for its document builders (not its CLI)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

PATH = Path(__file__).resolve().parent / "fakebin" / "claude-session"


def _load() -> ModuleType:
    sys.path.insert(0, str(PATH.parent))
    try:
        loader = importlib.machinery.SourceFileLoader("fake_claude_session_docs", str(PATH))
        spec = importlib.util.spec_from_loader("fake_claude_session_docs", loader)
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
    finally:
        sys.path.remove(str(PATH.parent))
    return module


fake = _load()
