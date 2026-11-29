"""Actor derivation (design guide section 6). The actor is a claim recorded in the log, never a
security boundary.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import gateway

UNKNOWN = "auto:unknown"
MAX_USER_LENGTH = 64
_BAD_CHARS = re.compile(r"[^A-Za-z0-9._@-]")


@dataclass(frozen=True)
class Actor:
    value: str
    source: str
    """``flag``, ``tty`` or ``default``."""


def sanitize_user(name: str) -> str:
    """Replace every character outside ``[A-Za-z0-9._@-]`` with ``_``, truncate to 64."""
    return _BAD_CHARS.sub("_", name)[:MAX_USER_LENGTH]


def derive(flag: str | None) -> Actor:
    """``--actor`` when given, else ``human:<user>`` from a terminal, else ``auto:unknown``."""
    if flag is not None:
        return Actor(flag, "flag")
    if not gateway.stdin_is_tty():
        return Actor(UNKNOWN, "default")
    try:
        user = sanitize_user(gateway.user_name())
    except gateway.GatewayError:
        return Actor(UNKNOWN, "default")
    if not user:
        return Actor(UNKNOWN, "default")
    return Actor(f"human:{user}", "tty")
