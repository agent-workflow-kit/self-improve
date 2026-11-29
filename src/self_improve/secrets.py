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
_PK_BODY = r"\s{1,16}(?:[A-Z0-9]{1,40}\s{1,16}){0,5}PRIVATE\s{1,16}KEY(?:\s{1,16}BLOCK)?-----"
_PK_HEADER = re.compile("-----BEGIN" + _PK_BODY, re.IGNORECASE)
_PK_END = re.compile("-----END" + _PK_BODY, re.IGNORECASE)
_SSH_SUFFIX = r"[\"']?/+(?:\./+)*\.ssh(?![A-Za-z0-9_-])"
# ``~user``: any user characters except ``/``, whitespace and ``~`` (a run of ``~`` stays linear).
_SSH_FIXED = re.compile(rf"(?:~[^/\s~]{{0,256}}|\$HOME|\$\{{HOME\}}){_SSH_SUFFIX}", re.IGNORECASE)
_DROPPED = frozenset({"Cf", "Mn", "Me"})
_NON_ASCII = re.compile(r"[^\x00-\x7f]+")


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
    if text.isascii():
        return text
    return "".join(c for c in text if unicodedata.category(c) not in _DROPPED)


def _squash_junctions(text: str) -> tuple[str, list[int]]:
    """``_squash`` plus where characters were dropped.

    Returns the squashed text and the sorted indexes in ``text`` of each dropped character.
    """
    kept: list[str] = []
    dropped: list[int] = []
    pos = 0
    for run in _NON_ASCII.finditer(text):
        ascii_part = text[pos : run.start()]
        kept.append(ascii_part)
        for offset, c in enumerate(run.group(), run.start()):
            if unicodedata.category(c) in _DROPPED:
                dropped.append(offset)
            else:
                kept.append(c)
        pos = run.end()
    kept.append(text[pos:])
    return "".join(kept), dropped


def _windows(junctions: list[int], radius: int, size: int) -> list[tuple[int, int]]:
    """Merged ``(start, end)`` spans of ``radius`` characters on both sides of each junction."""
    spans: list[tuple[int, int]] = []
    for j in junctions:
        lo, hi = max(0, j - radius), min(size, j + radius)
        if spans and lo <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(hi, spans[-1][1]))
        else:
            spans.append((lo, hi))
    return spans


_BOUND = re.compile(r"(\)?)\{(?:\d*,)?(\d+)\}")


@cache
def _shape_widths() -> tuple[int, ...]:
    """An upper bound on the longest match of each shape, from its source text (public API only).

    Every repetition in a shape is bounded and sits on a single character, a class or (counted
    double: the widest body is two characters) a group. So the sum of the repetition bounds plus
    one position per source character (covering every other atom, look-arounds and alternation)
    never undercounts; ``+ 4`` is slack. A test checks it against the regex parser's own width.
    """
    widths = []
    for _, rx in _shapes():
        reps = sum(int(n) * (2 if group else 1) for group, n in _BOUND.findall(rx.pattern))
        widths.append(reps + len(rx.pattern) + 4)
    return tuple(widths)


def _shape_hit_around(text: str, junctions: list[int]) -> str | None:
    """A shape that matches ``text`` across one of the ``junctions`` (indexes into ``text``).

    ``screen`` scans one variant of the text in full and this variant only around the places
    where the two differ: a match elsewhere is identical in both, so it is found by the full scan.
    """
    size = len(text)
    for (name, rx), width in zip(_shapes(), _shape_widths(), strict=True):
        for lo, hi in _windows(junctions, width, size):
            for m in rx.finditer(text, lo, hi):
                # A match touching the window end may be cut short; confirm it on the whole text.
                if m.end() < hi or hi == size or rx.match(text, m.start()):
                    return name
    return None


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _json_forms(value: str) -> Iterable[str]:
    for ascii_only in (True, False):
        form = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
        if form != value:
            yield form


def _check_args(env: Mapping[str, str], mask_env: Sequence[str], home: str) -> None:
    if not isinstance(env, Mapping):
        raise TypeError("env must be a mapping")
    if isinstance(mask_env, str | bytes):
        raise ValueError("mask_env must be a sequence of names, not a single string")
    if not isinstance(home, str):
        raise TypeError("home must be a string")
    if not home.startswith("/"):
        raise ValueError("home must be an absolute path")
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
    """Literal strings to look for: the NFKC value, its stripped form, each line, JSON forms."""
    found: set[str] = set()
    for raw in values:
        value = _fold(raw)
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
    home directory (an absolute path string). Raises ``ValueError`` for text over
    ``MAX_TEXT_CHARS`` (also when its NFKC form is over ``2 * MAX_TEXT_CHARS``), a malformed
    environment, a ``mask_env`` that is a bare string or a relative ``home``, and ``TypeError``
    for non-string text or ``home`` or an ``env`` that is not a mapping; the messages never hold
    any of the input.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError("text is too long to screen")
    _check_args(env, mask_env, home)

    plain = _fold(text)
    if len(plain) > 2 * MAX_TEXT_CHARS:
        raise ValueError("text is too long to screen")
    if plain.isascii():
        squashed, dropped = plain, []
    else:
        squashed, dropped = _squash_junctions(plain)
    flat = "".join(squashed.split())
    variants = [plain] if not dropped else [plain, squashed]
    ssh_literal = _ssh_literal(home)

    for variant in variants:
        if _SSH_FIXED.search(variant) or (ssh_literal and ssh_literal.search(variant)):
            return Hit("ssh_path")
    for variant in variants:
        if _PK_HEADER.search(variant) or _PK_END.search(variant):
            return Hit("private_key")
    for name, rx in _shapes():
        if rx.search(squashed):
            return Hit(name)
    if dropped:
        name = _shape_hit_around(plain, dropped)
        if name:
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
