"""Load and validate the config: ownership walk, drop-ins, safe YAML, schema and safety keys.

``docs/interface.md`` (Config, Environment variables) is normative. The config is read only from
the password-database home (``gateway.home_dir()``), never from ``$HOME`` or ``XDG_*``:

- ``~/.config/self-improve/config.yaml`` plus ``config.d/*.yaml`` (lexical order of the file
  names; a name starting with ``.`` is ignored; at most ``MAX_DROPINS``), each at most 1 MiB;
- the config file, ``config.d``, every drop-in and every directory from ``~/.config/self-improve``
  up to the home directory must not be a symlink, must be owned by the user and must not be
  group- or other-writable. A state-changing command calls ``load(strict=True)`` and gets exit 20
  ``config_unsafe``; a read command calls ``load(strict=False)``, which never reads an unsafe
  file (the defaults stand in for it) and reports it in ``Config.unsafe`` and ``Config.warnings``;
- YAML goes through ``parse.parse_text`` (safe loader, size, depth and node bounds, no merge
  keys), so this module never touches the ``yaml`` package;
- drop-ins merge in order: mappings merge, ``hooks.<name>`` lists append, every other value
  (every other list included) is replaced by the last file that sets it;
- the merged document is validated against ``schemas/config.json`` (a small interpreter for the
  keywords that schema uses, so the schema stays the single source) and then against the rules the
  schema cannot state: duration ranges, a custom ``draft.skill`` needing ``draft.skill_marker``,
  the glob dialect of the path lists and lexically normal paths;
- only the four ``ENV_OVERRIDES`` exist. Every other key, the safety keys included, has no
  environment layer (the variables are simply never read), and the validation is the same for a
  value from the environment, so an override can never go below a floor.

Errors are ``CliError`` rows: ``refused.config_unsafe`` (exit 20) and ``config_invalid`` (exit 2)
with ``details.field`` naming the key (never the value; a key the schema does not know is shown
as ``?``). ``config_invalid`` messages are fixed strings; the ``config_unsafe`` message names the
offending path and rule (paths are the user's own).
"""

from __future__ import annotations

import errno
import functools
import json
import math
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from . import gateway, parse
from .errors import CliError

MAX_FILE_BYTES = 1024 * 1024
"""Cap per config file (``config.yaml`` and each drop-in)."""
MAX_DROPINS = 64
"""More drop-ins than this is ``config_invalid`` (a directory of junk must not stall every call)."""
DEFAULT_SKILL = "self-improve:improve"
CONFIG_SUBDIR = (".config", "self-improve")
HOOK_DEFAULT_TIMEOUT = 30.0
HOOK_MAX_TIMEOUT = 600.0
DRAFT_TIMEOUT_RANGE = (1.0, 7200.0)
"""``draft.timeout`` in seconds: 1 s to 120 m."""
MAX_RETENTION_DAYS = 36500
"""Cap per ``retention.*`` key (100 years): more overflows ``timedelta`` downstream."""
MAX_FIELD = 200

ENV_OVERRIDES: dict[str, tuple[tuple[str, str], str]] = {
    "SELF_IMPROVE_DRAFT_TIMEOUT": (("draft", "timeout"), "string"),
    "SELF_IMPROVE_DRAFT_MODEL": (("draft", "model"), "string"),
    "SELF_IMPROVE_LIMITS_DRAFTS_PER_DAY": (("limits", "drafts_per_day"), "int"),
    "SELF_IMPROVE_RETENTION_PROPOSALS": (("retention", "proposals"), "string"),
}
"""The only environment overrides: variable -> (key path, how the text becomes a value)."""

SAFETY_KEYS = (
    "draft.permission_profile",
    "draft.sandbox",
    "draft.env_allowlist",
    "draft.tools",
    "draft.plugin_dirs",
    "targets",
    "refuse_paths",
    "sensitive_paths",
    "ordinary_paths",
    "redaction.mask_env",
    "retention.backups",
)
"""Keys that come from the config files only. None of them is in ``ENV_OVERRIDES``."""

PATH_LIST_KEYS = ("refuse_paths", "sensitive_paths", "ordinary_paths")


# --- results ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Unsafe:
    """One entry that failed the ownership walk. ``reason`` is a closed word."""

    path: str
    reason: str
    """``symlink``, ``foreign_owner``, ``group_writable``, ``other_writable``, ``not_regular``,
    ``not_directory`` or ``unreadable`` (a stat failure other than absent or not a directory)."""


@dataclass(frozen=True)
class Config:
    """The merged, validated, defaulted config. ``data`` is read-only by convention.

    Durations are normalized to seconds: ``draft.timeout`` (int or float), ``retention.*`` (int)
    and every hook's ``timeout`` (float, default 30). Each hook is ``{cmd, timeout, async}``.
    ``me.name`` is the OS user name when unset. ``draft.model``, ``draft.skill_marker`` and
    ``draft.permission_profile`` are ``None`` when unset (the bundled profile applies).
    """

    data: dict[str, Any]
    unsafe: tuple[Unsafe, ...] = ()
    sources: tuple[str, ...] = ()
    """The files that were read, in merge order."""

    @property
    def warnings(self) -> tuple[str, ...]:
        """Command warnings (the closed ``command_warning`` words) this load produced."""
        return ("config_unsafe",) if self.unsafe else ()

    def get(self, dotted: str) -> Any:
        """``cfg.get("limits.max_pairs")``; a missing key is a programmer error (``KeyError``)."""
        node: Any = self.data
        for part in dotted.split("."):
            node = node[part]
        return node


class _Problem(Exception):
    """A config problem: the key path (or file label) and a fixed message."""

    def __init__(self, path: str, message: str) -> None:
        super().__init__(message)
        self.path = path
        self.message = message


def _invalid(path: str, message: str, origin: Mapping[str, str] | None = None) -> CliError:
    path = (origin or {}).get(path, path)
    return CliError("config_invalid", message, field=_clean_field(path))


def _clean_field(path: str) -> str:
    """A key path made of safe characters only: a key is the user's text, so it is scrubbed."""
    cleaned = re.sub(r"[^A-Za-z0-9_.\-\[\]/]", "?", path)
    return cleaned[:MAX_FIELD] or "config"


# --- schema ------------------------------------------------------------------------------------


@functools.cache
def _schema() -> dict[str, Any]:
    """``schemas/config.json``: from the wheel, else from the source tree."""
    name = "config.json"
    try:
        text = (resources.files("self_improve") / "schemas" / name).read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        root = Path(__file__).resolve().parents[2]
        text = (root / "schemas" / name).read_text(encoding="utf-8")
    loaded = json.loads(text)
    assert isinstance(loaded, dict)
    return loaded


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _is_type(value: object, kind: str) -> bool:
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            return math.isfinite(float(value))
        except OverflowError:  # an int too large for a float is not a usable number
            return False
    raise ValueError(f"unsupported schema type {kind}")


def _canonical(value: object) -> str:
    """A comparison key for ``uniqueItems``; it never raises (mixed-type mapping keys, depth)."""
    try:
        return json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError, RecursionError):
        return repr(value)


def _resolve(ref: str) -> dict[str, Any]:
    node: Any = _schema()
    for part in ref.removeprefix("#/").split("/"):
        node = node[part]
    return node  # type: ignore[no-any-return]


def _check(value: Any, schema: Mapping[str, Any], path: str) -> None:
    """Raise ``_Problem`` at the first violation of the (subset of) JSON Schema in ``schema``."""
    if "$ref" in schema:
        _check(value, _resolve(schema["$ref"]), path)
        return
    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            try:
                _check(value, branch, path)
                return
            except _Problem:
                continue
        raise _Problem(path or "config", "The value has the wrong form.")
    kind = schema.get("type")
    if kind is not None and not _is_type(value, kind):
        raise _Problem(path or "config", "The value has the wrong type.")
    if "enum" in schema and not any(
        value == option and type(value) is type(option) for option in schema["enum"]
    ):
        if isinstance(value, bool) and "off" in schema["enum"]:
            raise _Problem(path, 'The value is a YAML boolean; quote the word ("off").')
        raise _Problem(path, "The value is not one of the allowed words.")
    if isinstance(value, str):
        _check_string(value, schema, path)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        _check_number(value, schema, path)
    elif isinstance(value, list):
        _check_array(value, schema, path)
    elif isinstance(value, dict):
        _check_object(value, schema, path)


def _check_string(value: str, schema: Mapping[str, Any], path: str) -> None:
    if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 1 << 30):
        raise _Problem(path, "The text has the wrong length.")
    pattern = schema.get("pattern")
    if pattern is not None and re.search(pattern, value) is None:
        raise _Problem(path, "The text does not match the allowed form.")


def _check_number(value: float, schema: Mapping[str, Any], path: str) -> None:
    low, high = schema.get("minimum"), schema.get("maximum")
    if (low is not None and value < low) or (high is not None and value > high):
        raise _Problem(path, "The number is out of range.")
    if "exclusiveMinimum" in schema and not value > schema["exclusiveMinimum"]:
        raise _Problem(path, "The number is out of range.")


def _check_array(value: list[Any], schema: Mapping[str, Any], path: str) -> None:
    if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 1 << 30):
        raise _Problem(path, "The list has the wrong length.")
    items = schema.get("items")
    if items is not None:  # item types first, so uniqueness only compares well-formed items
        for index, item in enumerate(value):
            _check(item, items, f"{path}[{index}]")
    if schema.get("uniqueItems") and len({_canonical(v) for v in value}) != len(value):
        raise _Problem(path, "The list has a repeated entry.")


def _check_object(value: dict[Any, Any], schema: Mapping[str, Any], path: str) -> None:
    properties: Mapping[str, Any] = schema.get("properties", {})
    for key in sorted(value, key=str):
        if key not in properties and schema.get("additionalProperties") is False:
            if key == "async" and re.fullmatch(r"hooks\.pre-[a-z]+\[[0-9]+\]", path):
                raise _Problem(_join(path, "async"), "A pre-* hook cannot take async.")
            # the key is the user's text (a mis-indented secret can become one): never echo it
            raise _Problem(_join(path, "?"), "This key is not known.")
    for key in schema.get("required", []):
        if key not in value:
            raise _Problem(_join(path, key), "A required key is missing.")
    for key, sub in properties.items():
        if key in value:
            _check(value[key], sub, _join(path, key))


def validate_schema(document: Any) -> str | None:
    """The key path of the first schema violation in ``document``, or ``None`` when it conforms.

    Only the schema file is applied (no tool-made rules); used by the tests to keep this
    interpreter in step with a real JSON Schema validator.
    """
    try:
        _check(document, _schema(), "")
    except _Problem as problem:
        return problem.path
    return None


# --- rules the schema cannot state -------------------------------------------------------------

_DURATION = re.compile(r"([0-9]{1,9}(?:\.[0-9]+)?)(ms|s|m|h|d)?(?![\s\S])")
_UNIT_SECONDS = {None: 1.0, "ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _seconds(value: Any, path: str) -> float:
    """A number of seconds, or a duration string, as seconds (the schema checked the form)."""
    if isinstance(value, str):
        match = _DURATION.fullmatch(value)
        if match is None:  # the schema already refused it; never trust that silently
            raise _Problem(path, "The duration is malformed.")
        return float(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    try:
        return float(value)
    except OverflowError:
        raise _Problem(path, "The value has the wrong type.") from None


def _tidy(seconds: float) -> int | float:
    return int(seconds) if seconds == int(seconds) else seconds


def glob_pattern_error(pattern: str) -> str | None:
    """Why ``pattern`` is not in the glob dialect (a fixed phrase), or ``None`` when it is.

    The dialect: ``*`` and ``?`` inside one segment, ``**`` as a whole segment, a leading ``~``
    (the user's home, never ``~name``). A pattern is rooted at ``/`` or ``~``, starts with
    ``**/``, or is a bare name matched against the base name. No empty, ``.`` or ``..`` segment,
    no trailing ``/``, no blank pattern, no control character (C0, DEL, C1) or bidirectional
    control, and none of ``[ ] { } \\`` (no classes or
    alternatives exist, so they must not silently mean something else).
    """
    if not pattern.strip() or len(pattern) > 1024:
        return "empty, blank or too long"
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in pattern):
        return "control character"
    if any(0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069 for c in pattern):
        return "bidirectional control character"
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


def path_error(path: str) -> str | None:
    """Why a configured path is not lexically normal (``/abs`` or ``~/rel``), or ``None``."""
    if path.startswith("~/"):
        rest = path[2:]
    elif path.startswith("/"):
        rest = path[1:]
    else:
        return "not absolute"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        return "control character"
    if any(segment in ("", ".", "..") for segment in rest.split("/")):
        return "empty, . or .. segment or trailing /"
    return None


def _check_no_nul(node: Any, path: str) -> None:
    """A NUL in any string (or key) is refused: YAML escapes can build one past the text check."""
    stack: list[tuple[Any, str]] = [(node, path)]
    while stack:
        item, where = stack.pop()
        if isinstance(item, str):
            if "\x00" in item:
                raise _Problem(where, "The text holds a NUL character.")
        elif isinstance(item, dict):
            for key, value in item.items():
                if isinstance(key, str) and "\x00" in key:
                    raise _Problem(where, "A key holds a NUL character.")
                stack.append((value, _join(where, str(key))))
        elif isinstance(item, list):
            stack.extend((value, f"{where}[{i}]") for i, value in enumerate(item))


def _check_rules(merged: dict[str, Any]) -> None:
    """The tool-made rules, on the merged (not yet defaulted) document."""
    draft = merged.get("draft", {})
    skill = draft.get("skill", DEFAULT_SKILL)
    if skill != DEFAULT_SKILL and "skill_marker" not in draft:
        raise _Problem("draft.skill_marker", "A custom draft.skill needs a draft.skill_marker.")
    if skill == DEFAULT_SKILL and "skill_marker" in draft:
        raise _Problem(
            "draft.skill_marker", "The bundled skill's marker is fixed; remove draft.skill_marker."
        )
    if "timeout" in draft:
        low, high = DRAFT_TIMEOUT_RANGE
        if not low <= _seconds(draft["timeout"], "draft.timeout") <= high:
            raise _Problem("draft.timeout", "The timeout must be 1 second to 120 minutes.")
    for key, text in merged.get("retention", {}).items():
        if _seconds(text, f"retention.{key}") > MAX_RETENTION_DAYS * 86400:
            raise _Problem(f"retention.{key}", "The retention is over 36500 days.")
    for key in PATH_LIST_KEYS:
        for index, pattern in enumerate(merged.get(key, [])):
            if glob_pattern_error(pattern) is not None:
                raise _Problem(f"{key}[{index}]", "The pattern is not in the glob dialect.")
    for index, directory in enumerate(draft.get("plugin_dirs", [])):
        if path_error(directory) is not None or directory.startswith("~"):
            raise _Problem(f"draft.plugin_dirs[{index}]", "The path is not absolute and normal.")
    profile = draft.get("permission_profile")
    if profile is not None and path_error(profile) is not None:
        raise _Problem("draft.permission_profile", "The path is not absolute and normal.")
    # todo(#9): reject duplicate targets[].name and name/alias collisions (ambiguous resolution)
    for index, entry in enumerate(merged.get("targets", [])):
        if path_error(entry["path"]) is not None:
            raise _Problem(f"targets[{index}].path", "The path is not absolute and normal.")
    for name, hooks in merged.get("hooks", {}).items():
        for index, hook in enumerate(hooks):
            if "timeout" in hook:
                seconds = _seconds(hook["timeout"], f"hooks.{name}[{index}].timeout")
                if not 0 < seconds <= HOOK_MAX_TIMEOUT:
                    raise _Problem(
                        f"hooks.{name}[{index}].timeout", "A hook timeout is above 0 to 600 s."
                    )


# --- defaults and normalization ----------------------------------------------------------------


def _defaults(schema: Mapping[str, Any]) -> Any:
    """The defaults the schema declares, recursing through objects that list properties."""
    properties = schema.get("properties")
    if schema.get("type") == "object" and properties is not None:
        built = {}
        for key, sub in properties.items():
            sub_value = _defaults(sub)
            if sub_value is not _NO_DEFAULT:
                built[key] = sub_value
        return built
    if "default" in schema:
        return json.loads(json.dumps(schema["default"]))
    return _NO_DEFAULT


_NO_DEFAULT = object()


def _overlay(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _overlay(out[key], value)
        else:
            out[key] = value
    return out


def _finish(merged: dict[str, Any]) -> dict[str, Any]:
    """Apply defaults and normalize durations and hooks."""
    base = _defaults(_schema())
    assert isinstance(base, dict)
    data = _overlay(base, merged)
    data["draft"].setdefault("model", None)
    data["draft"].setdefault("skill_marker", None)
    data["draft"].setdefault("permission_profile", None)
    me = data["me"]
    if "name" not in me:
        me["name"] = gateway.user_name()
    data["draft"]["timeout"] = _tidy(_seconds(data["draft"]["timeout"], "draft.timeout"))
    for key in ("proposals", "backups", "open"):
        data["retention"][key] = int(_seconds(data["retention"][key], f"retention.{key}"))
    for name, hooks in data["hooks"].items():
        data["hooks"][name] = [
            {
                "cmd": hook["cmd"],
                "timeout": (
                    _seconds(hook["timeout"], f"hooks.{name}")
                    if "timeout" in hook
                    else HOOK_DEFAULT_TIMEOUT
                ),
                "async": bool(hook.get("async", False)),
            }
            for hook in hooks
        ]
    return data


# --- merge -------------------------------------------------------------------------------------


def _merge(base: Mapping[str, Any], over: Mapping[str, Any], at: tuple[str, ...]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        current = out.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            out[key] = _merge(current, value, (*at, str(key)))
        elif at == ("hooks",) and isinstance(current, list) and isinstance(value, list):
            out[key] = [*current, *value]
        else:
            out[key] = value
    return out


# --- environment -------------------------------------------------------------------------------


def _apply_env(merged: dict[str, Any], environ: Mapping[str, str]) -> dict[str, str]:
    """Put the four overrides into ``merged``; return key path -> variable name."""
    origin: dict[str, str] = {}
    for variable, ((section, key), how) in ENV_OVERRIDES.items():
        text = environ.get(variable)
        if not text:  # unset or empty: no override
            continue
        value: Any = text
        if how == "int":
            if re.fullmatch(r"[0-9]{1,9}", text) is None:
                raise _Problem(variable, "The variable is not a whole number of 1 to 9 digits.")
            value = int(text)
        merged.setdefault(section, {})
        if not isinstance(merged[section], dict):  # present in the file, so the file is invalid
            raise _Problem(section, "The value has the wrong type.")
        merged[section][key] = value
        origin[f"{section}.{key}"] = variable
    return origin


# --- files -------------------------------------------------------------------------------------


def _mode_problem(mode: int, owner: int) -> str | None:
    if owner != gateway.uid():
        return "foreign_owner"
    if mode & stat.S_IWGRP:
        return "group_writable"
    if mode & stat.S_IWOTH:
        return "other_writable"
    return None


def _check_dir(path: Path, *, follow: bool = False) -> tuple[bool, Unsafe | None]:
    """``(exists, problem)`` for one directory of the chain. ``follow`` is for the home itself."""
    try:
        info = path.stat() if follow else path.lstat()
    except FileNotFoundError:
        return False, None
    except NotADirectoryError:
        return True, Unsafe(str(path), "not_directory")
    except OSError:
        return True, Unsafe(str(path), "unreadable")
    if stat.S_ISLNK(info.st_mode):
        return True, Unsafe(str(path), "symlink")
    if not stat.S_ISDIR(info.st_mode):
        return True, Unsafe(str(path), "not_directory")
    reason = _mode_problem(info.st_mode, info.st_uid)
    return True, (Unsafe(str(path), reason) if reason else None)


@dataclass
class _Candidate:
    path: Path
    label: str
    required: bool = False


def _dropins(directory: Path) -> list[Path]:
    try:
        names = [p for p in directory.iterdir() if p.name.endswith(".yaml") and p.name[0] != "."]
    except OSError:
        raise _Problem("config.d", "The drop-in directory cannot be read.") from None
    if len(names) > MAX_DROPINS:
        raise _Problem("config.d", "There are too many drop-in files.")
    return sorted(names, key=lambda p: p.name)


def _read(candidate: _Candidate) -> tuple[str | None, Unsafe | None]:
    """The file's text, or the reason it was not trusted. ``(None, None)`` means absent."""
    path = candidate.path
    if path.is_symlink():
        return None, Unsafe(str(path), "symlink")
    try:
        got = gateway.read_nofollow(str(path), MAX_FILE_BYTES)
    except FileNotFoundError:
        if candidate.required:
            raise _Problem(candidate.label, "The config file does not exist.") from None
        return None, None
    except OSError as exc:
        if exc.errno == errno.ELOOP:  # ELOOP: swapped for a symlink since the check
            return None, Unsafe(str(path), "symlink")
        raise _Problem(candidate.label, "The config file cannot be read.") from None
    if not got.regular:
        return None, Unsafe(str(path), "not_regular")
    reason = _mode_problem(got.mode, got.uid)
    if reason:
        return None, Unsafe(str(path), reason)
    if got.truncated:
        raise _Problem(candidate.label, "The config file is over 1 MiB.")
    try:
        return got.data.decode("utf-8"), None
    except UnicodeDecodeError:
        raise _Problem(candidate.label, "The config file is not valid UTF-8.") from None


def _parse(text: str, label: str) -> dict[str, Any]:
    try:
        tree = parse.parse_text("yaml", text, max_bytes=MAX_FILE_BYTES)
    except parse.ParseError:
        raise _Problem(label, "The config file is not valid YAML within the bounds.") from None
    if tree is None:
        return {}
    if not isinstance(tree, dict):
        raise _Problem(label, "The config file must hold a mapping.")
    return tree


def _plan(config_path: str | None, home: Path) -> tuple[list[Unsafe], list[_Candidate]]:
    """The chain check and the files to read (empty when a directory is unsafe)."""
    problems: list[Unsafe] = []
    candidates: list[_Candidate] = []
    if config_path is not None:
        target = Path(os.path.abspath(config_path))
        chain = [target.parent]
        if home in target.parents:
            chain = [p for p in reversed(target.parents) if p == home or home in p.parents]
        for index, directory in enumerate(chain):
            _, problem = _check_dir(directory, follow=directory == home and index == 0)
            if problem:
                problems.append(problem)
        if not problems:
            candidates.append(_Candidate(target, "--config", required=True))
        return problems, candidates
    base = home.joinpath(*CONFIG_SUBDIR)
    chain = [home, home / CONFIG_SUBDIR[0], base]
    for index, directory in enumerate(chain):
        exists, problem = _check_dir(directory, follow=index == 0)
        if problem:
            problems.append(problem)
        if not exists:
            return problems, []
    if problems:
        return problems, []
    candidates.append(_Candidate(base / "config.yaml", "config.yaml"))
    exists, problem = _check_dir(base / "config.d")
    if problem:
        problems.append(problem)
    elif exists:
        for path in _dropins(base / "config.d"):
            candidates.append(_Candidate(path, f"config.d/{path.name}"))
    return problems, candidates


_RULE_TEXT = {
    "symlink": "a symlink",
    "foreign_owner": "owned by another user",
    "group_writable": "group-writable",
    "other_writable": "other-writable",
    "not_regular": "not a regular file",
    "not_directory": "not a directory",
    "unreadable": "unreadable",
}


def _unsafe_message(problems: list[Unsafe]) -> str:
    """The ``config_unsafe`` text: the first offending path and rule (the user's own path)."""
    first = problems[0]
    shown = re.sub(r"[^\x20-\x7e]", "?", first.path)[:300]
    text = f"The config is unsafe: {shown} is {_RULE_TEXT.get(first.reason, first.reason)}."
    if first.reason in ("group_writable", "other_writable"):
        text += " Fix it with chmod g-w,o-w on that path."
    if len(problems) > 1:
        text += f" ({len(problems) - 1} more unsafe)"
    return text


def load(
    *, strict: bool, config_path: str | None = None, env: Mapping[str, str] | None = None
) -> Config:
    """Load the config.

    ``strict=True`` (``propose``, ``resolve``, ``scan``, ``edit``, ``accept``, ``undo``,
    ``reject``, ``prune``, ``cron install``) raises exit 20 ``config_unsafe`` before any file is
    parsed when anything in the ownership walk fails. ``strict=False`` (``list``, ``show``,
    ``export``, ``validate``) skips the unsafe files, reads the rest and reports the problems in
    ``Config.unsafe``. ``config_path`` (``--config``, read commands only) names one file with no
    drop-ins. ``env`` defaults to the process environment and is read for the four overrides only.
    Raises ``config_invalid`` (exit 2) with ``details.field`` for anything invalid.
    """
    environ = os.environ if env is None else env
    home = Path(gateway.home_dir())
    origin: dict[str, str] = {}
    try:
        problems, candidates = _plan(config_path, home)
        texts: list[tuple[str, str]] = []
        deferred: list[_Problem] = []  # a read problem must not hide an unsafe file (exit 20)
        for candidate in candidates:
            try:
                text, problem = _read(candidate)
            except _Problem as read_problem:
                deferred.append(read_problem)
                continue
            if problem:
                problems.append(problem)
            elif text is not None:
                texts.append((candidate.label, text))
        if problems and strict:
            raise CliError("refused.config_unsafe", _unsafe_message(problems))
        if deferred:
            raise deferred[0]
        merged: dict[str, Any] = {}
        for label, text in texts:
            merged = _merge(merged, _parse(text, label), ())
        origin = _apply_env(merged, environ)
        _check(merged, _schema(), "")
        _check_no_nul(merged, "")
        _check_rules(merged)
    except _Problem as problem:
        raise _invalid(problem.path, problem.message, origin) from None
    data = _finish(merged)
    return Config(data, tuple(problems), tuple(label for label, _ in texts))
