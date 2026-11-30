"""Target paths: lexical normalization, the glob dialect, the tier decision and target names.

``docs/interface.md`` (Target resolution, Tiers, Safe open) is normative. Up to the target names,
everything is a pure function of its arguments: the caller passes the password-database home and
the working directory, and no function reads the environment, the clock or the file system.
Nothing resolves symlinks or case-folds a stored path; the Safe open walk (``safe_open``, at the
end) is what ties a string to a file, and it reaches the file system only through the gateway.

Error text is fixed: a rejected path or pattern is never echoed.
"""

from __future__ import annotations

import errno
import hashlib
import os
import posixpath
import re
import stat
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from self_improve import edit, errors, gateway
from self_improve.errors import CliError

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

REFUSED_RULES = (
    ("~/.config/self-improve/**", "config_dir"),
    ("~/.local/state/self-improve/**", "state_dir"),
    ("~/.local/state/**", "local_state"),
    ("~/.local/share/**", "local_share"),
    ("~/.ssh/**", "ssh_dir"),
    ("~/.gnupg/**", "gnupg_dir"),
    ("~/.aws/**", "aws_dir"),
    ("~/.kube/**", "kube_dir"),
    ("~/.docker/**", "docker_dir"),
    ("~/.config/gh/**", "gh_config"),
    ("~/.config/glab-cli/**", "glab_config"),
    ("~/.netrc", "netrc"),
    ("~/.git-credentials", "git_credentials"),
    ("~/.npmrc", "npmrc"),
    ("~/.pypirc", "pypirc"),
    ("~/.cargo/credentials", "cargo_credentials"),
    ("~/.cargo/credentials.toml", "cargo_credentials"),
    ("~/.gem/credentials", "gem_credentials"),
    ("~/.gradle/gradle.properties", "gradle_properties"),
    ("~/.m2/settings.xml", "m2_settings"),
    ("~/.m2/settings-security.xml", "m2_settings"),
    ("~/.claude.json", "claude_json"),
    ("~/.claude/.credentials.json", "claude_credentials"),
    ("~/.claude/projects/**", "claude_projects"),
    ("~/.claude/history.jsonl", "claude_history"),
    (".env", "env_file"),
    (".env.*", "env_file"),
    ("*.pem", "pem_file"),
    ("*.key", "key_file"),
    ("id_*", "id_file"),
    ("*credentials*", "credentials_name"),
    ("*secret*", "secret_name"),
)
SENSITIVE_RULES = (
    ("**/.claude/settings.json", "claude_settings"),
    ("**/.claude/settings.local.json", "claude_settings"),
    ("**/.mcp.json", "mcp_json"),
    ("**/.claude/hooks/**", "claude_hooks"),
    ("~/.config/**", "config_home"),
)
ORDINARY_RULES = (
    ("**/SKILL.md", "ordinary_default"),
    ("**/skills/**/*.md", "ordinary_default"),
    ("**/CLAUDE.md", "ordinary_default"),
    ("**/CLAUDE.local.md", "ordinary_default"),
    ("**/AGENTS.md", "ordinary_default"),
    ("**/.claude/commands/**/*.md", "ordinary_default"),
    ("**/.claude/agents/**/*.md", "ordinary_default"),
    ("**/.claude/rules/**/*.md", "ordinary_default"),
)
"""Each built-in rule has a stable snake_case id: ``details.rule`` of the error schema only takes
``^[a-z][a-z0-9_]{0,63}$``, so a refusal names the id, never the pattern or the path. A pattern
added in config reports ``config_refused``, ``config_sensitive`` or ``config_ordinary``."""

REFUSED_DEFAULTS = tuple(pattern for pattern, _ in REFUSED_RULES)
SENSITIVE_DEFAULTS = tuple(pattern for pattern, _ in SENSITIVE_RULES)
ORDINARY_DEFAULTS = tuple(pattern for pattern, _ in ORDINARY_RULES)

RUNTIME_ROOT_RULE = "runtime_root"
XDG_ROOT_RULE = "xdg_claude_session"
EXECUTE_BIT_RULE = "execute_bit"
DEFAULT_RULE = "default"


@dataclass(frozen=True)
class TierDecision:
    tier: str  # ``refused``, ``sensitive`` or ``ordinary``
    rule: str  # a stable snake_case id (see ``REFUSED_RULES``), never a pattern or a path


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
    if path_error(path) is not None or path.startswith("~"):
        raise ValueError("not an absolute normal path")
    for root in _check_roots(runtime_refused):
        if _under(root, path):
            return TierDecision("refused", RUNTIME_ROOT_RULE)
    if xdg_state_home is not None and xdg_state_home.startswith("/"):
        xdg_root = posixpath.normpath(xdg_state_home).rstrip("/") + "/claude-session"
        if _under(xdg_root, path):
            return TierDecision("refused", XDG_ROOT_RULE)
    for pattern, rule in (*REFUSED_RULES, *((p, "config_refused") for p in refuse)):
        if compile_glob(pattern, home=home).matches(path, ascii_fold=True):
            return TierDecision("refused", rule)
    for pattern, rule in (*SENSITIVE_RULES, *((p, "config_sensitive") for p in sensitive)):
        if compile_glob(pattern, home=home).matches(path, ascii_fold=True):
            return TierDecision("sensitive", rule)
    if executable:
        return TierDecision("sensitive", EXECUTE_BIT_RULE)
    for pattern, rule in (*ORDINARY_RULES, *((p, "config_ordinary") for p in ordinary)):
        if compile_glob(pattern, home=home).matches(path):
            return TierDecision("ordinary", rule)
    return TierDecision("sensitive", DEFAULT_RULE)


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


# --- tier decision with errors mapped ----------------------------------------------------------


def normalize_target(raw: str, *, home: str, cwd: str, field: str = "--target") -> str:
    """``normalize_path`` with a ``PathError`` mapped to the usage error (exit 2) for ``field``."""
    try:
        return normalize_path(raw, home=home, cwd=cwd)
    except PathError:
        raise errors.usage(field, f"{field} is not an absolute, lexically normal path.") from None


def decide_tier(path: str, **kwargs: Any) -> TierDecision:
    """``tier_of`` that fails closed: a ``ValueError`` is the refusal ``tier_input_invalid``.

    ``path`` comes from ``normalize_target`` and the patterns from the validated config, so a
    ``ValueError`` here means an unusable runtime root or home; the target is never allowed.
    """
    try:
        return tier_of(path, **kwargs)
    except ValueError:
        raise CliError("refused.refused_target", rule="tier_input_invalid") from None


_TIER_RANK = {"refused": 0, "sensitive": 1, "ordinary": 2}


def escalate(decision: TierDecision, identity: TierDecision | None) -> TierDecision:
    """The stricter of the string-based tier and the tier the identity compare found."""
    if identity is not None and _TIER_RANK[identity.tier] < _TIER_RANK[decision.tier]:
        return identity
    return decision


# --- identity roots ----------------------------------------------------------------------------


@dataclass(frozen=True)
class IdentityRoot:
    """A directory or file that stands in a tier whatever name reaches it."""

    dev: int
    ino: int
    tier: str
    rule: str


def _literal_root(pattern: str, home: str) -> str | None:
    """The directory (``<dir>/**``) or file a ``~/`` or ``/`` pattern names literally, else None."""
    if pattern.startswith("~/"):
        base = _normal_base(home)
        segments = pattern[2:].split("/")
        prefix = [] if base == "/" else base.split("/")[1:]
    elif pattern.startswith("/"):
        segments = pattern[1:].split("/")
        prefix = []
    else:
        return None  # a bare name or a ``**/`` pattern names no single place
    if segments[-1] == "**":
        segments = segments[:-1]
    if not segments or any("*" in s or "?" in s for s in segments):
        return None
    return "/" + "/".join([*prefix, *segments])


def identity_roots(
    *,
    home: str,
    runtime_refused: Iterable[str],
    xdg_state_home: str | None,
    refuse: Iterable[str] = (),
    sensitive: Iterable[str] = (),
) -> tuple[IdentityRoot, ...]:
    """Stat every root once and return those that exist, refused first.

    The roots are the runtime roots, ``$XDG_STATE_HOME/claude-session``, and the literal
    directory or file of every built-in and configured refused or sensitive ``~/`` or ``/``
    pattern (``<dir>/**`` is the directory, a pattern without a glob character is the file). A
    root that does not exist (ENOENT, ENOTDIR) is left out; any other stat failure raises
    refused_target with rule ``tier_input_invalid``. Raises ``ValueError`` like
    ``tier_of`` for a bad root or home.
    """
    wanted: list[tuple[str, str, str]] = []  # (path, tier, rule)
    for root in _check_roots(runtime_refused):
        wanted.append((root, "refused", RUNTIME_ROOT_RULE))
    if xdg_state_home is not None and xdg_state_home.startswith("/"):
        xdg = posixpath.normpath(xdg_state_home).rstrip("/") + "/claude-session"
        wanted.append((xdg, "refused", XDG_ROOT_RULE))
    for tier, listed in (
        ("refused", (*REFUSED_RULES, *((p, "config_refused") for p in refuse))),
        ("sensitive", (*SENSITIVE_RULES, *((p, "config_sensitive") for p in sensitive))),
    ):
        for pattern, rule in listed:
            root = _literal_root(pattern, home)
            if root is not None:
                wanted.append((root, tier, rule))
    found: list[IdentityRoot] = []
    for path, tier, rule in wanted:
        try:
            info = gateway.stat_follow(path)
        except OSError:
            raise CliError("refused.refused_target", rule="tier_input_invalid") from None
        if info is not None:
            found.append(IdentityRoot(info.st_dev, info.st_ino, tier, rule))
    return tuple(sorted(found, key=lambda r: _TIER_RANK[r.tier]))  # stable: refused first


def _identity_hit(
    index: dict[tuple[int, int], TierDecision], info: os.stat_result
) -> TierDecision | None:
    return index.get((info.st_dev, info.st_ino))


def _index(roots: Iterable[IdentityRoot]) -> dict[tuple[int, int], TierDecision]:
    index: dict[tuple[int, int], TierDecision] = {}
    for root in roots:  # ``identity_roots`` puts refused first; the first entry wins
        index.setdefault((root.dev, root.ino), TierDecision(root.tier, root.rule))
    return index


# --- plugin cache ------------------------------------------------------------------------------

_PLUGIN_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")
MARKETPLACES = "~/.claude/plugins/marketplaces"


def _safe_component(text: str) -> str | None:
    """A path component fit for ``details``: a plain name, else ``None`` (never echoed)."""
    return text if _PLUGIN_COMPONENT.fullmatch(text) else None


def plugin_cache_refusal(path: str) -> CliError | None:
    """The ``plugin_cache`` refusal for a normalized ``path`` inside a plugin cache, else None.

    A path with the components ``.claude/plugins/cache/<marketplace>/<plugin>/<version>/`` names
    the plugin and version, and a path under ``.claude/plugins/marketplaces/<marketplace>/`` has a
    null plugin and version; ``source`` is always the marketplace directory the edit belongs in.
    A component that is not a plain name is left out of ``details`` (plugin, version) or replaced
    by the marketplaces directory (source), so no path text is echoed. Components are compared
    with ASCII case folding.
    """
    parts = path.split("/")[1:]
    folded = [_fold(p) for p in parts]
    for i in range(len(parts) - 2):
        if folded[i : i + 2] != [".claude", "plugins"]:
            continue
        kind = folded[i + 2]
        rest = parts[i + 3 :]
        if kind == "cache":
            market = _safe_component(rest[0]) if len(rest) >= 2 else None
            plugin = _safe_component(rest[1]) if len(rest) >= 3 else None
            version = _safe_component(rest[2]) if len(rest) >= 4 else None
        elif kind == "marketplaces":
            market = _safe_component(rest[0]) if len(rest) >= 2 else None
            plugin = version = None
        else:
            continue
        source = f"{MARKETPLACES}/{market}" if market else MARKETPLACES
        return CliError("refused.plugin_cache", plugin=plugin, version=version, source=source)
    return None


# --- the safe open -----------------------------------------------------------------------------


@dataclass(frozen=True)
class FileIdentity:
    """What a later open must still show for the file to count as the same one."""

    dev: int
    ino: int
    mode: int
    uid: int
    size: int
    sha256: str


@dataclass(frozen=True)
class OpenedTarget:
    """A target read once through the safe open; ``data`` is the only read of its bytes."""

    path: str
    identity: FileIdentity
    data: bytes
    target: edit.Target | None
    """The decoded text; ``None`` for a ``structural`` open (the content was not checked)."""
    identity_tier: TierDecision | None
    """The ``sensitive`` tier an identity root put the target in (a refused root raises)."""

    @property
    def executable(self) -> bool:
        return bool(self.identity.mode & 0o111)


def _refused(rule: str) -> CliError:
    return CliError("refused.refused_target", rule=rule)


def _walk_failure(dir_fd: int, name: str, exc: OSError, *, leaf: bool) -> CliError:
    if exc.errno == errno.ENOENT:
        return _refused("missing")
    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
        try:
            if stat.S_ISLNK(gateway.lstat_at(dir_fd, name).st_mode):
                return _refused("symlink")
        except OSError:
            pass
        return _refused("not_regular" if leaf else "not_directory")
    return _refused("unreadable")


def _check_ancestor(info: os.stat_result) -> None:
    if info.st_mode & stat.S_IWOTH and not info.st_mode & stat.S_ISVTX:
        raise _refused("unsafe_ancestor")


def safe_open(
    path: str, *, max_bytes: int, roots: Iterable[IdentityRoot], structural: bool = False
) -> OpenedTarget:
    """Open the normalized absolute ``path`` without following any link and read it once.

    The walk starts at ``/`` and opens every component with ``O_NOFOLLOW`` relative to its
    parent's descriptor, so a path that is swapped for a link during the walk is refused and
    nothing resolves a name twice. The checks, in order, each a ``refused_target`` whose
    ``details.rule`` is the id: the plugin-cache refusal (``plugin_cache``); ``missing``,
    ``symlink``, ``not_directory`` and ``unreadable`` from the walk (``changed_during_open`` when
    the leaf is not the file the walk saw); ``unsafe_ancestor`` for a
    world-writable directory without the sticky bit on the way; ``not_regular`` (a FIFO, device,
    socket or directory leaf is never opened, and the descriptor must agree); the identity
    compare against ``roots`` (a refused root is refused with that root's rule); then
    ``multiple_links``, ``not_owner``, ``target_readonly``, ``special_bits`` (setuid, setgid or
    sticky), ``target_world_writable``, ``target_too_large`` (by ``fstat`` before any read, and
    by the bounded read), ``not_utf8``, ``nul_byte``, ``bare_cr``, ``mixed_line_endings`` and
    ``parent_not_writable``. Mount points are crossed (an ordinary mounted home must work); a
    bind mount or alias of a root is caught by the identity compare. Raises ``PathError`` for a
    path that is not normalized (the caller normalizes first) and ``CliError`` for a refusal.
    ``roots`` has no default: a caller that forgets the identity roots would fail open. An
    ``OSError`` after the leaf is open (``fstat``, the read, the writable check) is ``unreadable``.

    ``structural`` (``undo``) skips the content checks: the size cap, ``not_utf8``, ``nul_byte``,
    ``bare_cr`` and ``mixed_line_endings``. The read stays bounded (``max_bytes`` plus one byte),
    nothing is decoded (``OpenedTarget.target`` is ``None``) and the caller compares the hash.
    """
    if path_error(path) is not None or path.startswith("~"):
        raise PathError("The path is not absolute and lexically normal.")
    plugin = plugin_cache_refusal(path)
    if plugin is not None:
        raise plugin
    index = _index(roots)
    names = path.split("/")[1:]
    held: list[int] = []

    def keep(fd: int) -> int:
        held.append(fd)
        return fd

    try:
        parent = keep(gateway.open_root_dir())
        best: TierDecision | None = None
        for name in names[:-1]:
            try:
                child = keep(gateway.open_dir_at(parent, name))
            except OSError as exc:
                raise _walk_failure(parent, name, exc, leaf=False) from None
            gateway.close_fd(held.pop(held.index(parent)))
            parent = child
            info = gateway.fstat_fd(parent)
            _check_ancestor(info)
            best = _stricter(best, _identity_hit(index, info))
        leaf = names[-1]
        try:
            before = gateway.lstat_at(parent, leaf)
        except OSError as exc:
            raise _walk_failure(parent, leaf, exc, leaf=True) from None
        if stat.S_ISLNK(before.st_mode):
            raise _refused("symlink")
        if not stat.S_ISREG(before.st_mode):
            raise _refused("not_regular")  # never opened: a FIFO or device has side effects
        try:
            fd = keep(gateway.open_file_at(parent, leaf))
        except OSError as exc:
            raise _walk_failure(parent, leaf, exc, leaf=True) from None
        info = gateway.fstat_fd(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            raise _refused("changed_during_open")
        best = _stricter(best, _identity_hit(index, info))
        if best is not None and best.tier == "refused":
            raise _refused(best.rule)
        _check_leaf(info, max_bytes, check_size=not structural)
        data = gateway.read_fd(fd, max_bytes)
        target: edit.Target | None = None
        if not structural:
            try:
                target = edit.decode_target(data, max_bytes=max_bytes)
            except edit.TargetRefused as exc:
                raise _refused(exc.rule) from None
        if not gateway.dir_writable(parent):
            raise _refused("parent_not_writable")
        identity = FileIdentity(
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_uid,
            len(data),
            hashlib.sha256(data).hexdigest(),
        )
        return OpenedTarget(path, identity, data, target, best)
    except OSError:
        raise _refused("unreadable") from None
    finally:
        for fd in held:
            gateway.close_fd(fd)


def _stricter(a: TierDecision | None, b: TierDecision | None) -> TierDecision | None:
    if a is None or (b is not None and _TIER_RANK[b.tier] < _TIER_RANK[a.tier]):
        return b if b is not None else a
    return a


def _check_leaf(info: os.stat_result, max_bytes: int, *, check_size: bool = True) -> None:
    if info.st_nlink != 1:
        raise _refused("multiple_links")
    if info.st_uid != gateway.current_uid():
        raise _refused("not_owner")
    if not info.st_mode & stat.S_IWUSR:
        raise _refused("target_readonly")
    if info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
        raise _refused("special_bits")
    if info.st_mode & stat.S_IWOTH:
        raise _refused("target_world_writable")
    if check_size and info.st_size > max_bytes:
        raise _refused("target_too_large")


def reopen(
    path: str,
    expected: FileIdentity,
    *,
    max_bytes: int,
    roots: Iterable[IdentityRoot],
    structural: bool = False,
) -> OpenedTarget:
    """Open ``path`` again and require the same file and bytes as ``expected`` (else ``stale``).

    For accept, apply and undo: any difference in device, inode, mode, owner, size or content
    hash is the ``stale`` refusal. A file that is gone (``missing``) or no longer a regular file
    (``not_regular``) is ``stale`` too (Accept order, step 4); every other refusal of the open
    (a link, a refused root, a failed check) is raised as ``safe_open`` does. ``mtime`` is not
    part of the identity: the apply's write sequence compares it itself. ``structural`` is as for
    ``safe_open``.
    """
    try:
        opened = safe_open(path, max_bytes=max_bytes, roots=roots, structural=structural)
    except CliError as exc:
        if exc.details.get("rule") in ("missing", "not_regular"):
            raise CliError("refused.stale") from None
        raise
    if opened.identity != expected:
        raise CliError("refused.stale")
    return opened
