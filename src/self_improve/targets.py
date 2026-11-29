"""Target paths: lexical normalization, the glob dialect, the tier decision and target names.

``docs/interface.md`` (Target resolution, Tiers) is normative. Everything here is a pure function
of its arguments: the caller passes the password-database home and the working directory, and no
function reads the environment, the clock or the file system. Nothing here resolves symlinks or
case-folds a stored path; the Safe open walk (issue #10) is what ties a string to a file.

Error text is fixed: a rejected path or pattern is never echoed.
"""

from __future__ import annotations

import posixpath
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MAX_PATH_BYTES = 4096
MAX_SEGMENT_BYTES = 255
MAX_PATTERN_CHARS = 1024

_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
"""Control, format (bidirectional controls and zero-width characters), surrogate, line and
paragraph separator. None of them belongs in a path a person must be able to read."""


class PathError(ValueError):
    """A path that cannot be normalized. The message is fixed text, never the value."""


def _bad_character(text: str) -> bool:
    return any(unicodedata.category(c) in _BAD_CATEGORIES for c in text)


# --- paths -------------------------------------------------------------------------------------


def path_error(path: str) -> str | None:
    """Why a configured path is not lexically normal (``/abs`` or ``~/rel``), or ``None``."""
    if path.startswith("~/"):
        rest = path[2:]
    elif path.startswith("/"):
        rest = path[1:]
    else:
        return "not absolute"
    if _bad_character(path):
        return "control, format or surrogate character"
    if any(segment in ("", ".", "..") for segment in rest.split("/")):
        return "empty, . or .. segment or trailing /"
    return _size_error(path)


def _size_error(path: str) -> str | None:
    encoded = path.encode("utf-8", "surrogatepass")
    if len(encoded) > MAX_PATH_BYTES:
        return "too long"
    if any(len(s.encode("utf-8", "surrogatepass")) > MAX_SEGMENT_BYTES for s in path.split("/")):
        return "segment too long"
    return None


def normalize_path(raw: str, *, home: str, cwd: str) -> str:
    """The absolute, lexically normal form of a ``--target`` style argument.

    A leading ``~`` or ``~/`` is the password-database ``home``; any other leading ``~`` is
    refused (``~user`` is never expanded). A relative path is joined to ``cwd``. The result must
    be absolute with no empty, ``.`` or ``..`` segment and no trailing ``/``: such a path is
    refused, never repaired, because resolving ``..`` lexically would name a different file than
    the kernel does behind a symlink. ``$VAR`` is not expanded and glob characters are literal.
    No Unicode normalization or case folding is applied. Raises ``PathError``.
    """
    if not raw or _bad_character(raw):
        raise PathError("The path is empty or holds an unsupported character.")
    if raw == "~" or raw.startswith("~/"):
        base = _normal_base(home)
        joined = raw[1:] or "/" if base == "/" else base + raw[1:]
    elif raw.startswith("~"):
        raise PathError("Only a leading ~ or ~/ is supported.")
    elif raw.startswith("/"):
        joined = raw
    else:
        base = _normal_base(cwd)
        joined = "/" + raw if base == "/" else base + "/" + raw
    problem = path_error(joined)
    if problem is not None:
        raise PathError("The path is not absolute and lexically normal.")
    return joined


def _normal_base(base: str) -> str:
    if base == "/":
        return base  # the root is a valid base: ``~/x`` then means ``/x``
    if not base.startswith("/") or path_error(base) is not None:
        raise PathError("The home or working directory is not absolute and normal.")
    return base


# --- glob dialect ------------------------------------------------------------------------------


def glob_pattern_error(pattern: str) -> str | None:
    """Why ``pattern`` is not in the glob dialect (a fixed phrase), or ``None`` when it is.

    The dialect: ``*`` and ``?`` inside one segment, ``**`` as a whole segment, a leading ``~``
    (the user's home, never ``~name``). A pattern is rooted at ``/`` or ``~``, starts with
    ``**/``, or is a bare name matched against the base name. No empty, ``.`` or ``..`` segment,
    no trailing ``/``, no blank pattern, no control, format, surrogate or separator character,
    and none of ``[ ] { } \\`` (no classes, alternatives or escapes exist, so they must not
    silently mean something else).
    """
    if not pattern.strip() or len(pattern) > MAX_PATTERN_CHARS:
        return "empty, blank or too long"
    if _bad_character(pattern) or any(0x80 <= ord(c) <= 0x9F for c in pattern):
        return "control, format or surrogate character"
    if any(c in pattern for c in "[]{}\\"):
        return "unsupported character"
    if pattern == "~":
        return None
    if pattern.startswith("~") and not pattern.startswith("~/"):
        return "only a leading ~ or ~/ is supported"
    if pattern.startswith("/"):
        segments = pattern[1:].split("/")
    elif pattern.startswith("~/"):
        segments = pattern[2:].split("/")
    else:
        segments = pattern.split("/")
        if len(segments) > 1 and segments[0] != "**":
            return "a pattern with a slash must start with /, ~/ or **/"
    for segment in segments:
        if segment in ("", ".", ".."):
            return "empty, . or .. segment"
        if "**" in segment and segment != "**":
            return "** must be a whole segment"
    return None


_FOLD = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


def _fold(text: str) -> str:
    """ASCII-only lower-casing: no Unicode folding, so no lookalike ever matches."""
    return text.translate(_FOLD)


@dataclass(frozen=True)
class _Segment:
    text: str
    literal: bool = False  # home directory parts are never globs
    anystar: bool = False  # the whole-segment ``**``


def _segment_matches(pattern: str, name: str) -> bool:
    """``*`` (any run, possibly empty) and ``?`` (one character); greedy two-pointer, no regex.

    Worst case O(len(pattern) * len(name)); bounded by the pattern and segment caps.
    """
    p = n = 0
    star = -1
    mark = 0
    while n < len(name):
        if p < len(pattern) and pattern[p] == "*":
            star, mark = p, n
            p += 1
        elif p < len(pattern) and (pattern[p] == "?" or pattern[p] == name[n]):
            p += 1
            n += 1
        elif star >= 0:
            mark += 1
            n = mark
            p = star + 1
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


@dataclass(frozen=True)
class Glob:
    """A compiled pattern: whole-segment matching with a set-based walk (no backtracking)."""

    source: str
    segments: tuple[_Segment, ...]

    def matches(self, path: str, *, ascii_fold: bool = False) -> bool:
        """Whether the normalized absolute ``path`` matches. Fold is ASCII-only, both sides."""
        parts = (_fold(path) if ascii_fold else path).split("/")[1:]
        total = len(parts)
        reach = [False] * (total + 1)
        reach[0] = True
        for seg in self.segments:
            nxt = [False] * (total + 1)
            if seg.anystar:
                seen = False
                for i in range(total + 1):
                    seen = seen or reach[i]
                    nxt[i] = seen
            else:
                text = _fold(seg.text) if ascii_fold else seg.text
                for i in range(total):
                    if reach[i] and (
                        parts[i] == text if seg.literal else _segment_matches(text, parts[i])
                    ):
                        nxt[i + 1] = True
            reach = nxt
        return reach[total]


def compile_glob(pattern: str, *, home: str) -> Glob:
    """Compile a validated pattern; ``~`` becomes the literal segments of ``home``."""
    if glob_pattern_error(pattern) is not None:
        raise ValueError("not in the glob dialect")
    segments: list[_Segment] = []
    if pattern == "~" or pattern.startswith("~/"):
        base = _normal_base(home)
        if base != "/":
            segments.extend(_Segment(s, literal=True) for s in base.split("/")[1:])
        rest = [] if pattern == "~" else pattern[2:].split("/")
    elif pattern.startswith("/"):
        rest = pattern[1:].split("/")
    else:
        rest = pattern.split("/")
        if len(rest) == 1 and rest[0] != "**":
            rest = ["**", rest[0]]  # a bare name is the base name at any depth
    for text in rest:
        segments.append(_Segment(text, anystar=text == "**"))
    return Glob(pattern, tuple(segments))


# --- tiers -------------------------------------------------------------------------------------

REFUSED_DEFAULTS = (
    "~/.config/self-improve/**",
    "~/.local/state/self-improve/**",
    "~/.local/state/**",
    "~/.local/share/**",
    "~/.ssh/**",
    "~/.gnupg/**",
    "~/.aws/**",
    "~/.kube/**",
    "~/.docker/**",
    "~/.config/gh/**",
    "~/.config/glab-cli/**",
    "~/.netrc",
    "~/.git-credentials",
    "~/.npmrc",
    "~/.pypirc",
    "~/.cargo/credentials",
    "~/.cargo/credentials.toml",
    "~/.gem/credentials",
    "~/.gradle/gradle.properties",
    "~/.m2/settings.xml",
    "~/.m2/settings-security.xml",
    "~/.claude.json",
    "~/.claude/.credentials.json",
    "~/.claude/projects/**",
    "~/.claude/history.jsonl",
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_*",
    "*credentials*",
    "*secret*",
)
SENSITIVE_DEFAULTS = (
    "**/.claude/settings.json",
    "**/.claude/settings.local.json",
    "**/.mcp.json",
    "**/.claude/hooks/**",
    "~/.config/**",
)
ORDINARY_DEFAULTS = (
    "**/SKILL.md",
    "**/skills/**/*.md",
    "**/CLAUDE.md",
    "**/CLAUDE.local.md",
    "**/AGENTS.md",
    "**/.claude/commands/**/*.md",
    "**/.claude/agents/**/*.md",
    "**/.claude/rules/**/*.md",
)


@dataclass(frozen=True)
class TierDecision:
    tier: str  # ``refused``, ``sensitive`` or ``ordinary``
    rule: str  # the pattern or root that decided, ``execute_bit`` or ``default``


def _under(root: str, path: str) -> bool:
    root, path = _fold(root), _fold(path)
    return path == root or path.startswith(root + "/")


def _check_roots(runtime_refused: Iterable[str]) -> list[str]:
    roots = list(runtime_refused)
    for root in roots:
        if root.startswith("~") or path_error(root) is not None:
            raise ValueError("a runtime refused root is not an absolute normal path")
    return roots


def tier_of(
    path: str,
    *,
    home: str,
    executable: bool,
    runtime_refused: Iterable[str],
    xdg_state_home: str | None,
    refuse: Iterable[str] = (),
    sensitive: Iterable[str] = (),
    ordinary: Iterable[str] = (),
) -> TierDecision:
    """The tier of a normalized absolute ``path``: refused, sensitive, ordinary, else sensitive.

    Built-in and configured patterns share each tier, and the order (refused, sensitive with the
    execute bit, ordinary) means config can only add refusals and sensitivity, never move a
    built-in refused or sensitive path down. Refused and sensitive matching is ASCII
    case-insensitive (only ``A-Z`` is folded; a Unicode case-fold equivalent on a case-insensitive
    filesystem lands in the sensitive default); ordinary is case-exact. ``executable``,
    ``runtime_refused`` and ``xdg_state_home`` are required so that no caller can forget them and
    fail open. ``runtime_refused`` are literal absolute normal paths (the package directory,
    plugin directories, the permission profile) that cover themselves and everything below;
    ``xdg_state_home``, when absolute, is normalized lexically and adds ``<it>/claude-session``;
    a ``None`` or relative value adds nothing.

    Raises ``ValueError`` (``PathError`` is one) for a ``path`` that is not absolute and lexically
    normal, for ``home`` that is not an absolute normal directory, for an invalid configured
    pattern and for a ``runtime_refused`` root that is not absolute and normal, starts with ``~``
    or is ``/``; the text is fixed and never echoes the value. A caller must treat it as a usage
    error or a refusal, never as an allowed path.
    """
    # todo(#10): map ValueError from tier_of to exit 2 or a refusal, and pass a normalized path.
    if path_error(path) is not None or path.startswith("~"):
        raise ValueError("not an absolute normal path")
    for root in _check_roots(runtime_refused):
        if _under(root, path):
            return TierDecision("refused", root)
    if xdg_state_home is not None and xdg_state_home.startswith("/"):
        xdg_root = posixpath.normpath(xdg_state_home).rstrip("/") + "/claude-session"
        if _under(xdg_root, path):
            return TierDecision("refused", "$XDG_STATE_HOME/claude-session")
    for pattern in (*REFUSED_DEFAULTS, *refuse):
        if compile_glob(pattern, home=home).matches(path, ascii_fold=True):
            return TierDecision("refused", pattern)
    for pattern in (*SENSITIVE_DEFAULTS, *sensitive):
        if compile_glob(pattern, home=home).matches(path, ascii_fold=True):
            return TierDecision("sensitive", pattern)
    if executable:
        return TierDecision("sensitive", "execute_bit")
    for pattern in (*ORDINARY_DEFAULTS, *ordinary):
        if compile_glob(pattern, home=home).matches(path):
            return TierDecision("ordinary", pattern)
    return TierDecision("sensitive", "default")


# --- target names ------------------------------------------------------------------------------


def fold_name(text: str) -> str:
    """The comparison form of a target name or hint: NFKC, case-folded, trimmed."""
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold()).strip()


def name_error(text: str) -> str | None:
    """Why a target name or alias is refused (a fixed phrase), or ``None``."""
    if _bad_character(text):
        return "control, format or surrogate character"
    return None


def name_collision(entries: Sequence[Mapping[str, Any]]) -> tuple[str, str] | None:
    """The first ambiguous name in a ``targets`` list as ``(field, fixed message)``, or ``None``.

    Names and aliases share one namespace (compared by ``fold_name``) across entries; an entry
    repeating its own name as an alias is not ambiguous. The field names the later occurrence.
    """
    owner: dict[str, int] = {}
    for index, entry in enumerate(entries):
        keys: list[tuple[str, str]] = []
        if "name" in entry:
            keys.append((f"targets[{index}].name", entry["name"]))
        keys.extend(
            (f"targets[{index}].aliases[{j}]", alias)
            for j, alias in enumerate(entry.get("aliases", []))
        )
        for field, text in keys:
            key = fold_name(text)
            if owner.get(key, index) != index:
                return field, "The name or alias is used by another target."
        for _, text in keys:
            owner.setdefault(fold_name(text), index)
    return None
