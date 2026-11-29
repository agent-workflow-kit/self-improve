"""Secret screening: the one function that decides whether text may reach a model (issue #11).

``screen`` is used for the target, every context file and the text of a proposed edit. It reports
a ``Hit`` when the text holds

* a secret shape: session-audit's redaction rule 1, carried as this tool's own data in
  ``secret_shapes.toml`` (well-known token shapes, private-key blocks, URL userinfo, headers,
  command-line secrets, JSON/YAML/XML secret keys, assignments to secret-named variables);
* a masked value: the value, at least 8 characters, of an environment variable whose name
  contains ``TOKEN``, ``SECRET``, ``PASSWORD``, ``PASSWD``, ``PASSPHRASE`` or ``CREDENTIAL``, or
  has ``KEY``, ``KEYS``, ``AUTH`` or ``AUTHORIZATION`` as a whole ``_``-separated word, or that is
  named in ``redaction.mask_env``; a value that is wholly an absolute path is exempt;
* a reference to a path under ``~/.ssh`` (also ``$HOME``, ``~user`` and the literal home).

To screen a path, pass the path string as the text.

Nothing here reads the environment or the home directory: the caller passes both (the home from
``gateway.home_dir``). No matched text is ever stored, logged, put in an error or shown by a
repr; a ``Hit`` carries only the fixed name of the rule that matched.

Work is bounded: the text is at most ``MAX_TEXT_CHARS`` (longer text is an error, never a pass),
every pattern is bounded (a test checks the compiled patterns) and masks use ``str.find``.
"""

from __future__ import annotations

import json
import re
import tomllib
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from importlib import resources

__all__ = [
    "MAX_TEXT_CHARS",
    "MIN_MASK_LENGTH",
    "RULE",
    "Hit",
    "is_masked_name",
    "screen",
    "target_refusal",
]

RULE = "contains_secret"
MIN_MASK_LENGTH = 8
MAX_TEXT_CHARS = 1_048_576
_MAX_LINES_PER_VALUE = 256

_ANYWHERE = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "PASSPHRASE", "CREDENTIAL")
_WHOLE_WORDS = frozenset({"KEY", "KEYS", "AUTH", "AUTHORIZATION"})
_ABSOLUTE_PATH = re.compile(r"(?:/[A-Za-z0-9._-]+)+/?")
_PK_HEADER = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PK_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_SSH_SUFFIX = r"/+(?:\./+)*\.ssh(?![A-Za-z0-9_-])"
_SSH_FIXED = re.compile(
    rf"(?:~[A-Za-z0-9_-]{{0,64}}|\$HOME|\$\{{HOME\}}){_SSH_SUFFIX}", re.IGNORECASE
)
_DROPPED = frozenset({"Cf", "Mn", "Me"})


@dataclass(frozen=True)
class Hit:
    """A screening hit. ``kind`` is a fixed rule name, never text from the screened input."""

    kind: str
    rule: str = RULE


def target_refusal(hit: Hit) -> dict[str, object]:
    """The error object for a target or explicit context file that holds a secret.

    The same for every kind of hit: the refusal says that a secret was found, not which one.
    """
    del hit
    return {
        "code": "refused",
        "message": "The file holds a secret and cannot be staged for a model.",
        "details": {"reason": "refused_target", "rule": RULE},
    }


def is_masked_name(name: str) -> bool:
    """Whether an environment variable of this name has its value masked."""
    upper = name.upper()
    if any(word in upper for word in _ANYWHERE):
        return True
    return any(part in _WHOLE_WORDS for part in upper.split("_"))


@cache
def _shapes() -> tuple[tuple[str, re.Pattern[str]], ...]:
    data = resources.files("self_improve").joinpath("secret_shapes.toml").read_bytes()
    out: list[tuple[str, re.Pattern[str]]] = []
    for entry in tomllib.loads(data.decode("utf-8"))["pattern"]:
        out.append((entry["name"], re.compile(entry["regex"])))
    return tuple(out)


def shape_names_and_regexes() -> list[tuple[str, str]]:
    """The shipped patterns (for the tests)."""
    return [(name, rx.pattern) for name, rx in _shapes()]


def shape_hits(text: str) -> list[str]:
    """Names of every shape that matches ``text`` as given (for the tests)."""
    hits = [name for name, rx in _shapes() if rx.search(text)]
    if _PK_HEADER.search(text) or _PK_END.search(text):
        hits.append("private_key")
    return hits


@cache
def _ssh_literal(home: str) -> re.Pattern[str] | None:
    base = home.rstrip("/")
    if not base:
        return re.compile(r"(?<![A-Za-z0-9_.~-])/\.ssh(?![A-Za-z0-9_-])", re.IGNORECASE)
    return re.compile(re.escape(base) + _SSH_SUFFIX, re.IGNORECASE)


def _squash(text: str) -> str:
    """Drop format characters and combining marks (they hide a secret from a literal match)."""
    return "".join(c for c in text if unicodedata.category(c) not in _DROPPED)


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _json_forms(value: str) -> Iterable[str]:
    for ascii_only in (True, False):
        form = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
        if form != value:
            yield form


def _check_env(env: Mapping[str, str], mask_env: Sequence[str]) -> None:
    for name in mask_env:
        if not isinstance(name, str):
            raise ValueError("mask_env entries must be strings")
    for name, value in env.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError("environment names and values must be strings")


def _masked_values(env: Mapping[str, str], mask_env: Sequence[str]) -> list[str]:
    names = {n for n in env if is_masked_name(n)}
    names.update(n for n in mask_env if n in env)
    out: list[str] = []
    for name in sorted(names):
        value = env[name]
        if len(value) < MIN_MASK_LENGTH or _ABSOLUTE_PATH.fullmatch(value):
            continue
        out.append(value)
    return out


def _candidates(values: Iterable[str]) -> set[str]:
    """Literal strings to look for: the NFC value, its stripped form, each line, JSON forms."""
    found: set[str] = set()
    for raw in values:
        value = _nfc(raw)
        stripped = value.strip()
        if len(stripped) < MIN_MASK_LENGTH:
            continue
        forms = {value, stripped}
        lines = [ln.strip() for ln in value.splitlines()[:_MAX_LINES_PER_VALUE]]
        forms.update(ln for ln in lines if len(ln) >= MIN_MASK_LENGTH)
        for form in list(forms):
            forms.update(_json_forms(form))
        found.update(f for f in forms if len(f) >= MIN_MASK_LENGTH)
    return found


def _contains_any(text: str, needles: Iterable[str]) -> bool:
    return any(n in text for n in needles)


def screen(
    text: str,
    *,
    env: Mapping[str, str],
    mask_env: Sequence[str] = (),
    home: str,
) -> Hit | None:
    """Return the first ``Hit`` in ``text``, or None when it is clean.

    ``env`` is the environment whose masked values count (the caller's own; ``accept`` passes its
    own process environment), ``mask_env`` the configured extra names and ``home`` the user's
    home directory. Raises ``ValueError`` for text over ``MAX_TEXT_CHARS`` or a malformed
    environment, ``TypeError`` for non-string text; the messages never hold any of the input.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError("text is too long to screen")
    _check_env(env, mask_env)

    plain = _nfc(text)
    squashed = _squash(plain)
    flat = "".join(squashed.split())
    variants = [plain] if squashed == plain else [plain, squashed]
    ssh_literal = _ssh_literal(home)

    for variant in variants:
        if _SSH_FIXED.search(variant) or (ssh_literal and ssh_literal.search(variant)):
            return Hit("ssh_path")
    for variant in variants:
        if _PK_HEADER.search(variant) or _PK_END.search(variant):
            return Hit("private_key")
        for name, rx in _shapes():
            if rx.search(variant):
                return Hit(name)

    needles = _candidates(_masked_values(env, mask_env))
    if needles:
        squashed_needles = {s for s in map(_squash, needles) if len(s) >= MIN_MASK_LENGTH}
        flat_needles = {
            s for s in ("".join(n.split()) for n in squashed_needles) if len(s) >= MIN_MASK_LENGTH
        }
        if (
            _contains_any(plain, needles)
            or _contains_any(squashed, squashed_needles)
            or _contains_any(flat, flat_needles)
        ):
            return Hit("masked_value")
    return None
