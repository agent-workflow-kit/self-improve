"""The drafting launch checks (docs/interface.md, Draft launch items 1 to 3).

This module grows with the drafting stage; each later issue adds its own section below the
marked extension point (staging #25, start and adopt #26, the artifact validator #27, outcome
mapping, recovery and cleanup #28; the validation of a recovered edit run is in recovery.py)
and does not touch the sections above it. The sections here:

1. ``check_version``: claude-session is installed and at least ``MIN_VERSION``.
2. Skill preflight (``skill_preflight``): ``--skill`` is ``plugin:skill`` and names the bundled
   plugin or the configured ``draft.skill``; every plugin directory passes the path and tree
   rules; ``skills/<name>/SKILL.md`` exists in exactly one plugin.
3. The permission profile (``read_profile``): read once through a no-follow descriptor.
4. The launch flags (``launch_flags``): one builder for the dry run, the real ``start`` and the
   ``resume`` of an ``edit``, so the plan check and the launch pass the same safety settings.
5. The plan check (``check_plan``, ``LaunchGate``): ``claude-session start|resume --dry-run
   --json`` compared with what this tool intends, failing closed, once per call.

Everything claude-session prints is untrusted: failures report fixed messages and closed
details (``end_reason`` is a token matched against ``[a-z][a-z0-9_]{0,63}``), never its output.
The prompt, the staged files and every other untrusted text travel in files, never in argv or
env; every flag value here comes from the validated config or is built by this module.

All subprocess work goes through ``gateway.run``, called as an attribute so tests can patch it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from . import config, gateway, parse
from .errors import CliError
from .statedir import StateDir

PROGRAM = "claude-session"
MIN_VERSION: tuple[int, int, int] = (0, 45, 2)
"""The documented minimum (docs/interface.md, Overview); the fake prints this version."""
KIND = "improve"
BUNDLED_PLUGIN = "self-improve"
BUNDLED_PROFILE = "profiles/improve-draft.yaml"
PLAN_TIMEOUT = 120.0
VERSION_TIMEOUT = 10.0
VERSION_MAX_BYTES = 4096
PLAN_MAX_BYTES = 4 * 1024 * 1024
PROFILE_MAX_BYTES = 1024 * 1024
"""claude-session refuses a larger profile file (``MAX_FILE_BYTES`` in its permission_profiles)."""
MANIFEST_MAX_BYTES = 64 * 1024
MAX_PLUGIN_ENTRIES = 5000
MAX_PLUGIN_DEPTH = 16
PLACEHOLDER_PROPOSAL = "sp-aaaaaaaa"
"""The proposal label of a plan check (no row, and so no id, exists yet)."""

OPEN_ORIGIN_KEYS = ("model", "timeout", "interactive_timeout", "max_turns")
"""The only settings a claude-session config may change; every other origin must be fixed."""
RESUME_CARRIED_KEYS = ("cwd", "repo")
"""The carry-over table's always-carried settings (claude-session interface, Flags at resume)."""
ORIGINS_OK = frozenset({"builtin", "flag", "flag-implied"})
CREDENTIAL_PATHS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".config",
    ".claude",
    ".netrc",
    ".git-credentials",
    ".local/state",
    ".local/share/keyrings",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".gem/credentials",
    ".gradle/gradle.properties",
    ".m2/settings.xml",
    ".m2/settings-security.xml",
)
"""claude-session's credential paths for plugin directories (its ``pathrules.CREDENTIAL_PATHS``,
tag v0.45.2). Its XDG variants are not mirrored: this tool never reads ``XDG_*``."""

_VERSION_RE = re.compile(r"claude-session (\d+)\.(\d+)\.(\d+)\Z", re.ASCII)
"""Release versions only: a pre-release, dev or local build (``0.45.2rc1``, ``.dev1``, ``+x``) is
not the release the minimum names, so it is unparsable here (retro's own gate is untouched)."""
_SKILL_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]{0,63}):([a-z0-9][a-z0-9-]{0,63})", re.ASCII)
_LABEL_RE = re.compile(r"file:[0-9a-f]{12,64}", re.ASCII)
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_SESSION_ID_RE = re.compile(r"cs-[a-z2-7]{8}", re.ASCII)
_REFUSALS = frozenset({"live", "tainted", "already_adopted", "expired"})


# --- failures ---------------------------------------------------------------------------------


def _failed(reason: str, message: str | None = None, **details: Any) -> CliError:
    return CliError(f"failed.{reason}", message, **details)


def _shown(path: str) -> str:
    """A path for a message: quoted, escaped and cut (it is the user's own config, never model
    text, but a message stays one short line)."""
    text = ascii(path)
    return text if len(text) <= 200 else text[:197] + "..."


def _unsafe_dir(directory: str, rule: str) -> CliError:
    return _failed(
        "unsafe_plugin_dir", f"A plugin directory is unsafe ({rule}): {_shown(directory)}"
    )


def _start_failure(result: gateway.CallResult) -> CliError:
    missing = result.error is not None and result.error.startswith(
        ("FileNotFoundError", "NotADirectoryError")
    )
    return _failed("claude_session_missing" if missing else "claude_session_error")


# --- 1. the version ---------------------------------------------------------------------------


def _version_of(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.fullmatch(text.strip())
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def check_version() -> tuple[int, int, int]:
    """Step 3: claude-session is installed and at least ``MIN_VERSION``; return its version.

    Missing is ``claude_session_missing``, older is ``claude_session_too_old``, and a program
    that fails, times out or prints something else for ``--version`` is ``claude_session_error``.
    """
    result = gateway.run(
        [PROGRAM, "--version"], timeout=VERSION_TIMEOUT, max_output=VERSION_MAX_BYTES
    )
    if result.returncode is None:
        raise _start_failure(result)
    if not result.ok:
        raise _failed("claude_session_error")
    version = _version_of(result.stdout)
    if version is None:
        raise _failed("claude_session_error")
    if version < MIN_VERSION:
        raise _failed("claude_session_too_old")
    return version


# --- 2. the skill preflight -------------------------------------------------------------------


def bundled_plugin_dir() -> str:
    """The bundled plugin: ``self_improve/plugin`` in the wheel, else ``plugin/`` of the source
    tree. The path is resolved once (the package is the tool's own and exempt from the rules)."""
    packaged = resources.files("self_improve") / "plugin"
    try:
        if packaged.is_dir():
            return os.path.realpath(str(packaged))
    except (OSError, NotImplementedError):
        pass
    return os.path.realpath(str(Path(__file__).resolve().parents[2] / "plugin"))


def check_skill_flag(skill: str | None, cfg: config.Config) -> str:
    """The skill of a call: ``--skill`` is only the bundled or the configured ``draft.skill``.

    ``None`` means the configured one. A bare name or any other value is exit 2 with
    ``field: --skill`` (no setting sources are loaded, so only ``plugin:skill`` can resolve).
    """
    configured = cfg.get("draft.skill")
    if skill is None:
        return configured
    if _SKILL_RE.fullmatch(skill) is None or skill not in (config.DEFAULT_SKILL, configured):
        raise CliError("usage", "Invalid value for --skill.", field="--skill")
    return skill


def _key(path: str) -> str:
    """A path as compared for the protected places: NFD-normalized and case-folded, always, so a
    case-insensitive or normalizing file system cannot reach ``~/.SSH`` past the rule (stricter
    than needed on a case-sensitive one, which fails closed)."""
    return unicodedata.normalize("NFD", path).casefold()


def _home_problem(path: str, home: str) -> str | None:
    """Why ``path`` may not be a plugin directory with respect to ``home`` (lexical), or ``None``.

    Not ``$HOME`` or an ancestor of it, and neither containing nor inside a credential path.
    Compared as ``_key`` values.
    """
    path, home = _key(path), _key(home)
    if path == "/" or home == path or home.startswith(path.rstrip("/") + "/"):
        return "home"
    for name in CREDENTIAL_PATHS:
        credential = os.path.join(home, _key(name))
        if path == credential or path.startswith(credential + "/"):
            return "credential_path"
        if credential.startswith(path.rstrip("/") + "/"):
            return "credential_path"
    return None


def _path_problem(directory: str) -> str | None:
    """The rule a configured plugin directory breaks by its place, or ``None``.

    Checked on the path as written and on its realpath, against the home as the password
    database gives it and as resolved, so a symlink cannot move the directory into a protected
    place (the walk below refuses a symlinked directory anyway; this runs first).
    """
    home = gateway.home_dir()
    real_home = os.path.realpath(home)
    real = os.path.realpath(directory)
    for path in dict.fromkeys((directory, real)):
        for base in dict.fromkeys((home, real_home)):
            problem = _home_problem(path, base)
            if problem is not None:
                return problem
    return None


def _entries(root: str) -> Iterator[tuple[str, os.stat_result]]:
    """``root`` and everything below it, each with its ``lstat`` (symlinks are not followed).

    Raises ``OSError`` for an unreadable entry and ``_TooBig`` past the entry or depth bounds.
    """
    stack = [(root, 0)]
    count = 1  # the root; every entry is counted as it is listed, so the bound bounds memory
    while stack:
        path, depth = stack.pop()
        info = os.lstat(path)
        if depth > MAX_PLUGIN_DEPTH:
            raise _TooBig
        yield path, info
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as listing:
                for entry in listing:
                    count += 1
                    if count > MAX_PLUGIN_ENTRIES:
                        raise _TooBig
                    stack.append((entry.path, depth + 1))


class _TooBig(Exception):
    pass


def _tree_problem(directory: str) -> str | None:
    """The first rule broken by ``directory`` or anything in it, or ``None``.

    Everything must be owned by the user, not group- or other-writable, and a regular file or a
    directory (a symlink, a FIFO or a device is refused), within fixed size bounds.
    """
    uid = gateway.current_uid()
    try:
        for _, info in _entries(directory):
            if stat.S_ISLNK(info.st_mode):
                return "symlink"
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                return "not_regular"
            if info.st_uid != uid:
                return "owner"
            if info.st_mode & 0o022:
                return "writable"
    except _TooBig:
        return "too_large"
    except OSError:
        return "unreadable"
    return None


def check_plugin_dir(directory: str) -> None:
    """The path rule and the tree rule for one configured plugin directory (exit 12
    ``unsafe_plugin_dir``). The bundled plugin is never passed here."""
    problem = _path_problem(directory) or _tree_problem(directory)
    if problem is not None:
        raise _unsafe_dir(directory, problem)
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            raise _unsafe_dir(directory, "not_directory")
    except OSError:
        raise _unsafe_dir(directory, "unreadable") from None


def _plugin_name(directory: str) -> str:
    """The plugin's name: ``name`` of ``.claude-plugin/plugin.json``, else the directory name.

    A manifest that exists but cannot be read as an object with a valid string name is refused
    (a plugin whose name cannot be told apart cannot be told from the bundled one).
    """
    manifest = os.path.join(directory, ".claude-plugin", "plugin.json")
    try:
        read = gateway.read_nofollow(manifest, MANIFEST_MAX_BYTES)
    except FileNotFoundError:
        return os.path.basename(directory)
    except OSError:
        raise _unsafe_dir(directory, "manifest") from None
    if not read.regular or read.truncated:
        raise _unsafe_dir(directory, "manifest")
    try:
        document = parse.parse_text("json", read.data.decode("utf-8"), max_bytes=MANIFEST_MAX_BYTES)
    except (parse.ParseError, UnicodeDecodeError):
        raise _unsafe_dir(directory, "manifest") from None
    name = document.get("name") if isinstance(document, dict) else None
    if not isinstance(name, str) or _SKILL_RE.fullmatch(f"{name}:x") is None:
        raise _unsafe_dir(directory, "manifest")
    return name


@dataclass(frozen=True)
class Preflight:
    """What the skill preflight settled: the skill, the ``--plugin-dir`` values (the bundled
    plugin first, then ``draft.plugin_dirs`` in order) and the bundled plugin directory."""

    skill: str
    plugin_dirs: tuple[str, ...]
    bundled: str


def skill_preflight(cfg: config.Config, skill: str) -> Preflight:
    """Draft launch item 1. ``skill`` is the already-checked ``--skill`` (``check_skill_flag``).

    Every configured directory passes ``check_plugin_dir`` (``unsafe_plugin_dir``); the plugin
    names of all passed directories must differ (a configured plugin may not shadow another one,
    the bundled plugin included: ``unsafe_plugin_dir``); and ``skills/<name>/SKILL.md`` of the
    plugin that the skill names must be a regular file (``skill_not_found``).
    """
    matched = _SKILL_RE.fullmatch(skill)
    if matched is None:
        raise CliError("usage", "Invalid value for --skill.", field="--skill")
    plugin, name = matched.groups()
    bundled = bundled_plugin_dir()
    directories = [bundled]
    # The same directory listed twice is allowed (interface.md): kept once, first position, so
    # the flags carry it once. Different directories with one plugin name are refused below.
    for configured in dict.fromkeys(cfg.get("draft.plugin_dirs")):
        check_plugin_dir(configured)
        directories.append(configured)
    names: dict[str, str] = {}
    for directory in directories:
        plugin_name = _plugin_name(directory)
        if plugin_name in names:
            raise _unsafe_dir(directory, "duplicate_plugin_name")
        names[plugin_name] = directory
    if plugin not in names:
        raise _failed("skill_not_found")
    skill_file = os.path.join(names[plugin], "skills", name, "SKILL.md")
    try:
        found = stat.S_ISREG(os.lstat(skill_file).st_mode)
    except OSError:
        found = False
    if not found:
        raise _failed("skill_not_found")
    return Preflight(skill, tuple(directories), bundled)


# --- 3. the permission profile ----------------------------------------------------------------


@dataclass(frozen=True)
class Profile:
    """The profile file as read once: its path and the hash claude-session will label it with."""

    path: str
    sha256: str


def _bad_profile(message: str = "The permission profile cannot be read safely.") -> CliError:
    return _failed("launch_settings_mismatch", message)


def _no_symlink_components(path: str) -> None:
    """``_bad_profile`` unless no component of ``path`` (the final one included) is a symlink."""
    if not os.path.isabs(path) or "\x00" in path:
        raise _bad_profile()
    current = "/"
    for part in path.split("/")[1:]:
        current = os.path.join(current, part)
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                raise _bad_profile("The permission profile path holds a symlink.")
        except OSError:
            raise _bad_profile() from None


# claude-session's YAML loader for a profile file (its ``config.parse_yaml``, tag v0.45.2),
# re-implemented here so the tree, and so the hash, is the same one: no base-60 numbers
# (``1:30`` is the string), duplicate keys, merge keys and non-JSON types (timestamps, binary,
# sets) are refused, and the node, depth and finite-number limits hold.
_INT, _FLOAT = "tag:yaml.org,2002:int", "tag:yaml.org,2002:float"
_MERGE = "tag:yaml.org,2002:merge"
_UNSUPPORTED = ("timestamp", "binary", "set", "omap", "pairs")
_YAML_MAX_NODES = 100_000
_YAML_MAX_DEPTH = 64


class _Unsupported:
    """A value of a YAML type with no JSON counterpart (nothing is built from it)."""


class _Refused(yaml.YAMLError):
    """A refusal with no text from the file."""


class _ProfileLoader(yaml.CSafeLoader if yaml.__with_libyaml__ else yaml.SafeLoader):  # pyright: ignore[reportGeneralTypeIssues]
    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        try:
            return super().construct_object(node, deep=deep)
        except yaml.YAMLError:
            raise
        except Exception:  # e.g. a bad !!bool, an empty !!int, a 5000-digit integer
            pass
        raise _Refused("invalid value")

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        for key_node, _ in node.value:
            if key_node.tag == _MERGE:
                raise _Refused("merge keys are not supported")
        super().flatten_mapping(node)

    def construct_mapping(self, node: yaml.Node, deep: bool = False) -> dict[Any, Any]:
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)
            seen: set[tuple[type, Any]] = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                try:
                    marker = (type(key), key)  # True and 1 are different keys
                    duplicate = marker in seen
                except TypeError:  # unhashable: the base constructor reports it
                    continue
                if duplicate:
                    raise _Refused("duplicate key")
                seen.add(marker)
        return super().construct_mapping(node, deep=deep)

    def construct_number(self, node: yaml.Node) -> Any:
        if ":" in self.construct_scalar(node):  # type: ignore[arg-type]
            raise _Refused("base-60 numbers are not supported")
        if node.tag == _INT:
            return self.construct_yaml_int(node)
        return self.construct_yaml_float(node)


_ProfileLoader.add_constructor(_INT, _ProfileLoader.construct_number)
_ProfileLoader.add_constructor(_FLOAT, _ProfileLoader.construct_number)
for _kind in _UNSUPPORTED:
    _ProfileLoader.add_constructor(
        f"tag:yaml.org,2002:{_kind}", lambda _loader, _node: _Unsupported()
    )
_ProfileLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag not in (_INT, _FLOAT)]
    for first, resolvers in _ProfileLoader.yaml_implicit_resolvers.items()
}
# PyYAML's int and float resolvers without their base-60 alternatives.
_ProfileLoader.add_implicit_resolver(
    _FLOAT,
    re.compile(
        r"""^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?
        |\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?
        |[-+]?\.(?:inf|Inf|INF)
        |\.(?:nan|NaN|NAN))$""",
        re.X,
    ),
    list("-+0123456789."),
)
_ProfileLoader.add_implicit_resolver(
    _INT,
    re.compile(
        r"""^(?:[-+]?0b[0-1_]+
        |[-+]?0[0-7_]+
        |[-+]?(?:0|[1-9][0-9_]*)
        |[-+]?0x[0-9a-fA-F_]+)$""",
        re.X,
    ),
    list("-+0123456789"),
)


def _yaml_nesting(text: str) -> None:
    """Refuse nesting past the limit from the event stream, before composing (the composer
    recurses once per level)."""
    depth = 0
    loader = _ProfileLoader(text)
    try:
        while loader.check_event():
            event = loader.get_event()
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                if depth > _YAML_MAX_DEPTH + 1:
                    raise _Refused("nested too deep")
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
    finally:
        loader.dispose()


def _yaml_check_tree(data: dict[str, Any]) -> None:
    """Node, depth, string-key, finite-number and JSON-type rules (shared nodes walked once)."""
    seen: dict[int, tuple[int, int]] = {}

    def walk(node: Any, depth: int) -> tuple[int, int]:
        if depth > _YAML_MAX_DEPTH:
            raise _Refused("nested too deep")
        if not isinstance(node, (dict, list)):
            if isinstance(node, float) and not math.isfinite(node):
                raise _Refused("not a finite number")
            if node is None or isinstance(node, (str, int, float)):
                return 1, 0
            raise _Refused("unsupported value type")
        if id(node) in seen:
            nodes, height = seen[id(node)]
            if depth + height > _YAML_MAX_DEPTH:
                raise _Refused("nested too deep")
            return nodes, height
        if isinstance(node, dict):
            if not all(isinstance(key, str) for key in node):
                raise _Refused("mapping keys must be strings")
            children = list(node.values())
        else:
            children = node
        nodes, height = 1, 0
        for child in children:
            child_nodes, child_height = walk(child, depth + 1)
            nodes += child_nodes
            height = max(height, child_height + 1)
            if nodes > _YAML_MAX_NODES:
                raise _Refused("too many nodes")
        seen[id(node)] = (nodes, height)
        return nodes, height

    walk(data, 0)


def load_profile_yaml(text: str) -> dict[str, Any]:
    """The mapping claude-session's loader builds from a YAML profile; ``yaml.YAMLError`` or
    ``ValueError`` when it refuses the file (an empty document, or any other top level, included).
    """
    _yaml_nesting(text)
    loader = _ProfileLoader(text)  # a subclass of the safe loader
    try:
        data = loader.get_single_data()
    finally:
        loader.dispose()
    if not isinstance(data, dict):
        raise ValueError("not a mapping")
    _yaml_check_tree(data)
    return data


def canonical_profile_bytes(path: str, data: bytes) -> bytes:
    """The bytes claude-session hashes: the canonical JSON of the parsed profile.

    claude-session snapshots a profile FILE as ``json.dumps(parsed, sort_keys=True,
    separators=(",", ":"), ensure_ascii=False, allow_nan=False)`` and labels it
    ``file:<first 16 hex of the SHA-256 of that text>`` (its ``permission_profiles.py``, tag
    v0.45.2: ``Profile.snapshot`` and ``_canonical``). It is NOT the hash of the file's bytes.
    A ``.json`` file is read as JSON (this tool's bounded parser), anything else as YAML through
    ``load_profile_yaml``, which builds the tree claude-session's own loader builds.
    A document that is not a mapping, or that cannot be canonicalized, is refused.
    """
    try:
        text = data.decode("utf-8")
        if path.endswith(".json"):
            document = parse.parse_text("json", text, max_bytes=PROFILE_MAX_BYTES)
        else:
            document = load_profile_yaml(text)
        if not isinstance(document, dict):
            raise ValueError("not a mapping")
        text = json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        return text.encode("utf-8")
    except (parse.ParseError, UnicodeError, ValueError, TypeError, RecursionError, yaml.YAMLError):
        raise _bad_profile("The permission profile does not parse.") from None


def profile_path(cfg: config.Config, pre: Preflight) -> str:
    """The profile file: ``draft.permission_profile`` (``~/`` expanded from the password-database
    home) or the bundled ``profiles/improve-draft.yaml``."""
    configured = cfg.get("draft.permission_profile")
    if configured is None:
        return os.path.join(pre.bundled, BUNDLED_PROFILE)
    if configured.startswith("~/"):
        return os.path.join(gateway.home_dir(), configured[2:])
    return configured


def read_profile(path: str, *, bundled: str | None = None) -> Profile:
    """Read the profile once through a no-follow descriptor and hash what claude-session hashes.

    A symlink in any component is refused, except that the home itself may be a symlink (only
    the components below its resolved path are checked) and, for the bundled profile (``bundled``
    names the bundled plugin directory, already resolved), the package's own location is
    trusted. Any other profile must be a regular file owned by this user and not group- or
    other-writable (the bundled one is exempt: it is the package's own). The same ``path`` must
    then be passed to ``--permission-profile``; a file swapped after this read gives another label
    in the dry run and fails the plan check.
    """
    is_bundled = bundled is not None and path.startswith(bundled + "/")
    home = gateway.home_dir()
    if is_bundled:
        assert bundled is not None
        for part_end in _below(bundled, path):
            _no_symlink_components(part_end)
    elif path.startswith(home.rstrip("/") + "/"):
        real_home = os.path.realpath(home)
        for part_end in _below(real_home, real_home + path[len(home.rstrip("/")) :]):
            _no_symlink_components(part_end)
    else:
        _no_symlink_components(path)
    try:
        read = gateway.read_nofollow(path, PROFILE_MAX_BYTES)
    except OSError:
        raise _bad_profile() from None
    if not read.regular or read.truncated:
        raise _bad_profile()
    if not is_bundled and (read.uid != gateway.current_uid() or read.mode & 0o022):
        raise _bad_profile(
            "The permission profile must be owned by you and not writable by others."
        )
    digest = hashlib.sha256(canonical_profile_bytes(path, read.data)).hexdigest()
    return Profile(path, digest)


# A deny of one name also covers its aliases (claude-session's ``settings_builder._DENY_ALIASES``,
# read by path, not imported): Claude Code applies the rules of ``Edit`` to every file-edit tool
# and treats ``Task`` and ``Agent`` as one tool.
DENY_ALIASES: dict[str, tuple[str, ...]] = {
    "Edit": ("Edit", "MultiEdit", "Write", "NotebookEdit"),
    "Task": ("Task", "Agent"),
    "Agent": ("Agent", "Task"),
}


def profile_deny_entries(cfg: config.Config) -> list[str]:
    """The ``permissions.deny`` strings of the configured permission profile (the bundled one
    when none is configured). Empty when the profile cannot be read or has no list there: the
    ``profile`` check reports an unreadable one, and a deny that is not a list names nothing."""
    try:
        bundled = bundled_plugin_dir()
        path = profile_path(cfg, Preflight(cfg.get("draft.skill"), (), bundled))
        profile = read_profile(path, bundled=bundled)
        data = gateway.read_nofollow(profile.path, PROFILE_MAX_BYTES).data
        document = json.loads(canonical_profile_bytes(path, data))
        entries = document["permissions"]["deny"]
    except (CliError, OSError, KeyError, TypeError, ValueError):
        return []
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, str)]


def denied_tools(tools: Iterable[str], deny: Iterable[str]) -> list[str]:
    """The names in ``tools`` that claude-session drops under the profile's ``deny`` entries:
    the entries without a parenthesis are fnmatch patterns on the tool name (``Web*``,
    ``mcp__*``), widened by ``DENY_ALIASES``. The plan's tools list is post-denial, so such a
    name in ``draft.tools`` makes the tools clause mismatch on every launch.

    ``propose`` (``check_draft_tools``), ``scan`` and ``validate`` call this and exit 2 with field
    ``draft.tools``."""
    patterns = [d for d in deny if "(" not in d]
    patterns += [name for p in patterns for name in DENY_ALIASES.get(p, ())]
    return [t for t in tools if any(fnmatch.fnmatchcase(t, p) for p in patterns)]


def denied_draft_tools(cfg: config.Config) -> list[str]:
    """The ``draft.tools`` names the permission profile denies (see ``denied_tools``)."""
    return denied_tools(cfg.get("draft.tools"), profile_deny_entries(cfg))


def _below(root: str, path: str) -> list[str]:
    """The prefixes of ``path`` strictly below ``root`` (``root`` itself excluded)."""
    parts = path[len(root) :].strip("/").split("/")
    return [root + "/" + "/".join(parts[: i + 1]) for i in range(len(parts))]


# --- 4. the launch flags ----------------------------------------------------------------------


@dataclass(frozen=True)
class Launch:
    """Everything the safety settings of a launch are made of (no untrusted text)."""

    skill: str
    plugin_dirs: tuple[str, ...]
    profile: Profile
    sandbox: str
    tools: tuple[str, ...]
    env_allowlist: tuple[str, ...]
    timeout: float
    max_turns: int
    model: str | None


def launch_of(
    cfg: config.Config,
    pre: Preflight,
    profile: Profile,
    *,
    model: str | None = None,
    timeout: float | None = None,
) -> Launch:
    """The launch of this config. ``model`` (``--model``) replaces ``draft.model``; ``timeout``
    (seconds) replaces ``draft.timeout`` (a scan run's shorter bound)."""
    return Launch(
        skill=pre.skill,
        plugin_dirs=pre.plugin_dirs,
        profile=profile,
        sandbox=cfg.get("draft.sandbox"),
        tools=tuple(cfg.get("draft.tools")),
        env_allowlist=tuple(cfg.get("draft.env_allowlist")),
        timeout=float(timeout if timeout is not None else cfg.get("draft.timeout")),
        max_turns=int(cfg.get("draft.max_turns")),
        model=model if model is not None else cfg.get("draft.model"),
    )


def _duration(seconds: float) -> str:
    """claude-session's duration text: whole seconds as ``<n>s``, else milliseconds."""
    millis = round(seconds * 1000)
    return f"{millis // 1000}s" if millis % 1000 == 0 else f"{millis}ms"


def launch_flags(
    launch: Launch,
    *,
    prompt_file: str,
    input_files: Sequence[str],
    proposal_id: str,
    labels: Sequence[str] = (),
    resume: bool = False,
) -> list[str]:
    """The per-call flags of ``start`` (item 3) or, with ``resume``, of ``resume <id>`` (item 7:
    the same set without ``--cwd`` and ``--label``). The caller adds ``--json`` (and ``--dry-run``).

    Every safety setting is passed on every call: ``--setting-sources ""`` and an explicit
    allowlist, tools and sandbox, so nothing depends on a carried value. ``--tools`` is repeated
    once per name (the flag accepts several names and may repeat) and an empty allowlist is
    ``--env-allowlist-only ''``. ``labels`` are the caller's ``K=V`` labels (validated by the
    CLI); they follow ``owner=self-improve`` and ``proposal=<id>``.
    """
    flags = ["--kind", KIND, "--mode", "headless", "--reads-third-party", "--no-implicit-done"]
    flags += ["--skill", launch.skill]
    for directory in launch.plugin_dirs:
        flags += ["--plugin-dir", directory]
    flags += ["--prompt-file", prompt_file]
    for path in input_files:
        flags += ["--input-file", path]
    if not resume:
        flags += ["--cwd", "session-dir"]
    flags += ["--permission-profile", launch.profile.path]
    flags += ["--sandbox", launch.sandbox, "--setting-sources", ""]
    for name in launch.env_allowlist or ("",):
        flags += ["--env-allowlist-only", name]
    for tool in launch.tools:
        flags += ["--tools", tool]
    flags += ["--timeout", _duration(launch.timeout), "--max-turns", str(launch.max_turns)]
    if launch.model is not None:
        flags += ["--model", launch.model]
    elif resume:
        # a stale model of the previous run must not be carried (claude-session's --reset)
        flags += ["--reset", "model"]
    if resume and not launch.tools:
        flags += ["--reset", "tools"]  # likewise: no tools configured, none carried
    if not resume:
        flags += ["--label", "owner=self-improve", "--label", f"proposal={proposal_id}"]
        for label in labels:
            flags += ["--label", label]
    return flags


# --- 5. the plan check ------------------------------------------------------------------------


class _Mismatch(Exception):
    """The plan document is not what the pinned schema says (carries no text from it)."""


def _need(condition: bool) -> None:
    if not condition:
        raise _Mismatch


def _get(obj: object, key: str) -> Any:
    _need(isinstance(obj, dict) and key in obj)
    assert isinstance(obj, dict)
    return obj[key]


def _bool(value: object) -> bool:
    _need(isinstance(value, bool))
    assert isinstance(value, bool)
    return value


def _str(value: object, *, null: bool = False) -> str | None:
    if value is None and null:
        return None
    _need(isinstance(value, str))
    assert isinstance(value, str)
    return value


def _strs(value: object) -> list[str]:
    _need(isinstance(value, list) and all(isinstance(item, str) for item in value))
    assert isinstance(value, list)
    return list(value)


@dataclass(frozen=True)
class Plan:
    """The fields of a dry-run plan that the check reads (the closed list of docs/interface.md,
    claude-session fields read); nothing else of the document is looked at."""

    tools: list[str] | None
    implicit_done: bool
    mode: str
    skill: str | None
    permission_profile: str | None
    repo: str | None
    cwd: str
    run: int
    sandbox_mode: str
    sandbox_lowered: bool
    origins: dict[str, str]
    would_refuse: str | None
    would_fail: str | None
    reads_third_party: bool
    setting_sources: list[str]
    mcp: str
    env_inherit: bool
    env_allow: list[str]
    env_set_names: list[str]
    env_path_prepend: list[str]
    write_dirs: list[str]
    notes_context: bool
    claude_args: list[str]


def parse_plan(document: object) -> Plan:
    """The plan of a parsed ``--dry-run --json`` document; ``_Mismatch`` when a field the check
    reads is missing or has the wrong type, or the document is not a dry-run plan."""
    _need(_get(document, "dry_run") is True)
    profile = _get(document, "profile")
    env = _get(profile, "env")
    tools = _get(document, "tools")
    origins = _get(document, "origins")
    _need(isinstance(origins, dict) and all(isinstance(v, str) for v in origins.values()))
    refuse = _str(_get(document, "would_refuse"), null=True)
    _need(refuse is None or refuse in _REFUSALS)
    fail = _str(_get(document, "would_fail"), null=True)
    _need(fail is None or _TOKEN_RE.fullmatch(fail) is not None)
    cwd = _str(_get(document, "cwd"))
    assert cwd is not None
    run = _get(document, "run")
    _need(isinstance(run, int) and not isinstance(run, bool) and run >= 1)
    mode = _str(_get(document, "mode"))
    sandbox_mode = _str(_get(_get(document, "sandbox"), "mode"))
    mcp = _str(_get(profile, "mcp"))
    assert mode is not None and sandbox_mode is not None and mcp is not None
    return Plan(
        tools=None if tools is None else _strs(tools),
        implicit_done=_bool(_get(document, "implicit_done")),
        mode=mode,
        skill=_str(_get(document, "skill"), null=True),
        permission_profile=_str(_get(document, "permission_profile"), null=True),
        repo=_str(_get(document, "repo"), null=True),
        cwd=cwd,
        run=run,
        sandbox_mode=sandbox_mode,
        sandbox_lowered=_bool(_get(document, "sandbox_lowered")),
        origins=dict(origins),
        would_refuse=refuse,
        would_fail=fail,
        reads_third_party=_bool(_get(profile, "reads_third_party")),
        setting_sources=_strs(_get(profile, "setting_sources")),
        mcp=mcp,
        env_inherit=_bool(_get(env, "inherit")),
        env_allow=_strs(_get(env, "allow")),
        env_set_names=_strs(_get(env, "set_names")),
        env_path_prepend=_strs(_get(env, "path_prepend")),
        write_dirs=_strs(_get(profile, "write_dirs")),
        notes_context=_bool(_get(profile, "notes_context")),
        claude_args=_strs(_get(profile, "claude_args")),
    )


def permission_label_ok(label: str | None, sha256_hex: str) -> bool:
    """``label`` is ``file:<hex>`` (12 to 64 hex characters) and the hex part is a prefix of
    ``sha256_hex``. A profile name (no ``file:``) never passes."""
    return (
        label is not None
        and _LABEL_RE.fullmatch(label) is not None
        and sha256_hex.startswith(label[5:])
    )


def _origins_ok(origins: dict[str, str], resume: bool) -> bool:
    return all(
        value in ORIGINS_OK or (resume and key in RESUME_CARRIED_KEYS and value == "previous_run")
        for key, value in origins.items()
        if key not in OPEN_ORIGIN_KEYS
    )


def settings_ok(
    plan: Plan,
    launch: Launch,
    *,
    resume: bool,
    csession_dir: str | None = None,
    run: int | None = None,
) -> bool:
    """The ``ok`` expression of docs/interface.md (Draft launch item 2), clause by clause.

    A resume check also needs ``run``: the run number this tool recorded (``runs + 1``); a plan
    for another run number fails closed.
    """
    if resume and (csession_dir is None or run is None):
        raise ValueError("a resume check needs csession_dir and run")
    return (
        # plan.tools is post-denial: claude-session drops denied names, so a draft.tools name the
        # profile denies never matches here (propose and validate refuse such a name up front,
        # see denied_draft_tools).
        sorted(plan.tools or []) == sorted(launch.tools)
        and plan.implicit_done is False
        and plan.mode == "headless"
        and plan.skill == launch.skill
        and permission_label_ok(plan.permission_profile, launch.profile.sha256)
        and plan.reads_third_party is True
        and plan.setting_sources == []
        and plan.mcp == "none"
        and plan.env_inherit is False
        and sorted(plan.env_allow) == sorted(launch.env_allowlist)
        and plan.env_set_names == []
        and plan.env_path_prepend == []
        and plan.write_dirs == []
        and plan.notes_context is False
        and plan.claude_args == []
        and plan.sandbox_mode == launch.sandbox
        and plan.sandbox_lowered == (launch.sandbox != "required")
        and plan.repo is None
        and (
            not resume
            or (
                csession_dir is not None
                and plan.run == run
                and os.path.realpath(plan.cwd)
                == os.path.realpath(os.path.join(csession_dir, "work"))
            )
        )
        and _origins_ok(plan.origins, resume)
    )


@dataclass(frozen=True)
class LaunchPlan:
    """What a passed check hands on: the session directory the plan names (``cwd``)."""

    cwd: str


def check_plan(
    returncode: int | None,
    stdout: str,
    launch: Launch,
    *,
    resume: bool,
    csession_dir: str | None = None,
    run: int | None = None,
) -> LaunchPlan:
    """The decision table of item 2 on one finished dry run (exit code and printed document)."""
    if returncode not in (0, 12, 20):
        raise _failed("claude_session_error")
    try:
        document = parse.parse_text("json", stdout, max_bytes=PLAN_MAX_BYTES)
        plan = parse_plan(document)
    except (parse.ParseError, _Mismatch):
        raise _failed("claude_session_error") from None
    # The exit code and the document must agree (the pinned schema's rule): 20 is a refusal,
    # 12 a failed validation, 0 neither. A call that contradicts itself cannot be trusted.
    consistent = (
        (returncode == 20 and plan.would_refuse is not None)
        or (returncode == 12 and plan.would_fail is not None and plan.would_refuse is None)
        or (returncode == 0 and plan.would_fail is None and plan.would_refuse is None)
    )
    if not consistent:
        raise _failed("claude_session_error")
    if plan.would_refuse == "live" and resume:
        raise CliError("refused.already_running")
    if plan.would_refuse is not None:
        raise _failed("claude_session_error")
    if plan.would_fail is not None:
        raise _failed("launch_settings_mismatch", end_reason=plan.would_fail)
    if not settings_ok(plan, launch, resume=resume, csession_dir=csession_dir, run=run):
        raise _failed("launch_settings_mismatch")
    return LaunchPlan(plan.cwd)


class _Placeholders:
    """``<state>/tmp/<random>/`` (0700) with empty 0600 files, removed again in ``close``.

    Only the files and the directory this object made are removed, each by its exact path.
    """

    def __init__(self, state: StateDir, names: Sequence[str]) -> None:
        self.directory = str(state.root / "tmp" / ("plan-" + os.urandom(8).hex()))
        self.files: list[str] = []
        os.mkdir(self.directory, 0o700)
        try:
            os.chmod(self.directory, 0o700)  # a restrictive umask may have removed owner bits
            for name in names:
                path = os.path.join(self.directory, name)
                if not gateway.create_private_file(Path(path)):
                    raise FileExistsError(path)
                self.files.append(path)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        for path in self.files:
            try:
                os.unlink(path)
            except OSError:
                pass
        self.files.clear()
        try:
            os.rmdir(self.directory)
        except OSError:
            pass


def _store_failure(exc: OSError) -> CliError:
    return _failed(
        "store_unwritable",
        f"The state directory cannot be written ({type(exc).__name__}).",
    )


DEFAULT_INPUTS = ("request.json", "target.md")
"""The placeholder input names of a plan check. The plan is reused for every candidate, so
neither the target's extension nor the context count is known; neither is a safety setting."""


class LaunchGate:
    """The launch plan check of one call: it runs ``start --dry-run`` once and every later
    ``start_plan()`` returns that result (or raises that failure again), whatever the number of
    candidates. A resume check (``resume_plan``) is per proposal and not cached."""

    def __init__(self, launch: Launch, state: StateDir) -> None:
        self.launch = launch
        self.state = state
        self._start: LaunchPlan | CliError | None = None

    def start_plan(self, tick: Callable[[], None] | None = None) -> LaunchPlan:
        """The start check, once per gate (a failure is cached). ``tick`` is called every ~30 s
        while the check runs (``scan`` renews its lease there; it may raise to stop the call, and
        nothing is cached then)."""
        if self._start is None:
            try:
                self._start = self._run(None, None, None, tick)
            except CliError as exc:
                self._start = exc
        if isinstance(self._start, CliError):
            raise self._start
        return self._start

    def resume_plan(
        self,
        csession_id: str,
        csession_dir: str,
        run: int,
        tick: Callable[[], None] | None = None,
    ) -> LaunchPlan:
        """The resume check of an ``edit`` (``claude-session resume <id> --dry-run --json`` with
        the full flag set; exit 10 is ``session_gone``). ``run`` is the run number this tool will
        record (``runs + 1``): a plan for another number is ``launch_settings_mismatch``."""
        if _SESSION_ID_RE.fullmatch(csession_id) is None:
            raise ValueError("csession_id must be a claude-session id")
        return self._run(csession_id, csession_dir, run, tick)

    def _run(
        self,
        csession_id: str | None,
        csession_dir: str | None,
        run: int | None = None,
        tick: Callable[[], None] | None = None,
    ) -> LaunchPlan:
        resume = csession_id is not None
        try:
            placeholders = _Placeholders(self.state, ("prompt.md", *DEFAULT_INPUTS))
        except OSError as exc:
            raise _store_failure(exc) from exc
        try:
            prompt, *inputs = placeholders.files
            flags = launch_flags(
                self.launch,
                prompt_file=prompt,
                input_files=inputs,
                proposal_id=PLACEHOLDER_PROPOSAL,
                resume=resume,
            )
            command = ["resume", csession_id] if csession_id is not None else ["start"]
            result = gateway.run(
                [PROGRAM, *command, *flags, "--dry-run", "--json"],
                timeout=PLAN_TIMEOUT,
                max_output=PLAN_MAX_BYTES,
                tick=tick,
            )
        finally:
            placeholders.close()
        if result.returncode is None:
            raise _start_failure(result)
        if result.timed_out or result.truncated:
            raise _failed("claude_session_error")
        if resume and result.returncode == 10:
            raise CliError("refused.session_gone")
        return check_plan(
            result.returncode,
            result.stdout,
            self.launch,
            resume=resume,
            csession_dir=csession_dir,
            run=run,
        )


# --- extension point --------------------------------------------------------------------------
# Staging of request.json, the target, the context files and the prompt file: ``staging.py`` and
# ``prompt.py`` (issue #25); they build their flags through ``launch_flags`` above.
# Start, adopt and collect (issue #26): ``session.py`` (reuses launch_flags and the gate).
