"""Bounded safe parsers for JSON, YAML and TOML targets, and the markdown frontmatter zone reader.

Everything here is a pure function of text: no files, no clock, no subprocess. The parsed tree
never leaves this module except through ``parse_text`` (for the tests and the zone check); the
edit engine uses ``check_structured`` and ``frontmatter_zone`` and nothing else walks or
serializes a parsed tree.

Bounds (all explicit, all documented in docs/interface.md, Edit rules):

- the text is at most ``max_bytes`` UTF-8 bytes (callers pass ``limits.target_max_bytes``), holds
  no NUL and encodes to UTF-8 (no lone surrogates);
- JSON has a bracket-depth pre-scan of at most ``MAX_DEPTH`` before the parser sees the text, so
  the C scanner is never asked to recurse deeply;
- the parsed tree is walked iteratively: at most ``MAX_NODES`` visited nodes (a node reached
  through a YAML alias is counted each time it is reached; dict keys count as nodes) and
  container depth at most ``MAX_DEPTH`` (the top-level container is depth 1);
- ``RecursionError``, ``MemoryError`` and any other parser failure mean "does not parse".

YAML is read only with the safe loader (``CSafeLoader`` when libyaml is present); a lint test
bans every other loader. YAML duplicate mapping keys are accepted (last wins), as PyYAML does;
the rule only refuses them for JSON. YAML merge keys are refused before loading: they expand
exponentially inside the loader.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass, field
from typing import Any, Literal

import yaml

MAX_NODES = 100_000
"""Visited-node cap for one parsed tree (and for one structural comparison)."""
MAX_DEPTH = 64
"""Container nesting cap, for the JSON bracket pre-scan and for every parsed tree."""
DEFAULT_MAX_BYTES = 262_144
"""The default ``limits.target_max_bytes``, used where a caller has no config value."""
FRONTMATTER_OPENER_LINES = 20
"""A fence-like line within this many first lines opens the frontmatter zone."""
FM_LINE_MAX = 300

Kind = Literal["json", "yaml", "toml"]
KINDS: tuple[Kind, ...] = ("json", "yaml", "toml")
_EXTENSIONS: dict[str, Kind] = {".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml"}

TRUST_KEYS = frozenset(
    {
        "hooks",
        "env",
        "permissions",
        "sandbox",
        "mcpServers",
        "enabledPlugins",
        "extraKnownMarketplaces",
        "apiKeyHelper",
        "statusLine",
        "allow",
        "deny",
    }
)
"""Top-level keys whose change sets the ``trust_key_changed`` warning."""


class ParseError(Exception):
    """The text does not parse within the bounds; the message says which bound or failure."""


class MergeKeyRefused(ParseError):
    """YAML text refused before loading because of a merge key or a ``%TAG`` directive."""


def classify(name: str) -> Kind | None:
    """The structured kind of a target by its last extension, or ``None`` (not structured)."""
    dot = name.rfind(".")
    if dot <= 0 or "/" in name[dot:]:
        return None
    return _EXTENSIONS.get(name[dot:].lower())


# --- text checks ------------------------------------------------------------------------------


def _check_text(text: str, max_bytes: int) -> None:
    if len(text) > max_bytes:  # every character is at least one byte
        raise ParseError(f"text is over {max_bytes} bytes")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        raise ParseError("text is not valid UTF-8 (lone surrogate)") from None
    if size > max_bytes:
        raise ParseError(f"text is {size} bytes, over {max_bytes} bytes")
    if "\x00" in text:
        raise ParseError("text holds a NUL byte")


def _json_depth_prescan(text: str, max_depth: int = MAX_DEPTH) -> None:
    """Refuse bracket nesting over ``max_depth`` outside strings, in one linear pass."""
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "[" or ch == "{":
            depth += 1
            if depth > max_depth:
                raise ParseError(f"JSON nesting depth is over {max_depth}")
        elif ch == "]" or ch == "}":
            depth -= 1


def _json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ParseError("JSON has a duplicate key")
        result[key] = value
    return result


def _json_constant(name: str) -> Any:
    raise ParseError(f"JSON holds the non-finite number {name}")


def _json_float(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ParseError("JSON holds a number that overflows to infinity")
    return value


def _json_load(text: str, max_depth: int = MAX_DEPTH) -> Any:
    _json_depth_prescan(text, max_depth)
    return json.loads(
        text,
        object_pairs_hook=_json_pairs,
        parse_constant=_json_constant,
        parse_float=_json_float,
    )


YAML_C_LOADER_MAX_INDICATORS = 500
"""The libyaml loader composes nodes with C recursion and segfaults on very deep nesting (a run of
100 000 ``[`` crashes the process), so it is used only for text whose count of nesting
indicators is small enough that no nesting can approach that depth. Nesting needs one of ``[``,
``{``, ``-``, ``?`` or ``:`` per level, so their total count bounds the depth. Any other text
goes to the pure-Python safe loader, which fails with ``RecursionError`` (counted as "does not
parse") instead of crashing."""
_YAML_INDICATORS = "[{-?:"


_YAML_MERGE = re.compile(r"<<\s*:|!!merge|tag:yaml\.org,2002:merge|(?m:^%TAG)")
"""A merge key in any spelling; a ``%TAG`` directive can rename the merge tag to a shorthand
(``!m!merge``), so any directive of that kind is refused too."""


def _yaml_load(text: str) -> Any:
    # Cost: about 2.5 s per parse at the default cap on the pure loader (the C loader is rarely
    # used, see above). The edit engine bounds the total with a ``ParseBudget`` (see below).
    if _YAML_MERGE.search(text):
        # merge keys expand exponentially inside the loader, before any tree walk can stop them
        raise MergeKeyRefused("yaml holds a merge key (<< or a %TAG directive)")
    if yaml.__with_libyaml__ and (
        sum(text.count(c) for c in _YAML_INDICATORS) <= YAML_C_LOADER_MAX_INDICATORS
    ):
        return yaml.load(text, Loader=yaml.CSafeLoader)
    return yaml.safe_load(text)


def _toml_load(text: str) -> Any:
    return tomllib.loads(text)


# --- tree walk --------------------------------------------------------------------------------


def _children(node: object) -> list[object] | None:
    if isinstance(node, dict):
        return [*node.keys(), *node.values()]
    if isinstance(node, (list, tuple, set, frozenset)):
        return list(node)
    return None


def _walk_check(tree: object, max_nodes: int = MAX_NODES) -> None:
    """Iteratively enforce ``max_nodes`` (default ``MAX_NODES``) and ``MAX_DEPTH``.

    Aliases count at each reach.
    """
    count = 1
    stack: list[tuple[object, int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        kids = _children(node)
        if kids is None:
            continue
        depth += 1
        if depth > MAX_DEPTH:
            raise ParseError(f"nesting depth is over {MAX_DEPTH}")
        count += len(kids)
        if count > max_nodes:
            raise ParseError(f"more than {max_nodes} nodes")
        stack.extend((kid, depth) for kid in kids)


def load_strict_json(text: str, *, max_depth: int) -> Any:
    """Strict JSON for a model artifact: no duplicate key, no ``NaN`` or infinity (a number that
    overflows is one), bracket depth at most ``max_depth``. Any failure, an integer over Python's
    digit limit included, is a ``ParseError``. The caller bounds the text length."""
    try:
        return _json_load(text, max_depth)
    except ParseError:
        raise
    except (ValueError, RecursionError):
        raise ParseError("the text is not strict JSON") from None


def parse_text(kind: str, text: str, *, max_bytes: int, max_nodes: int = MAX_NODES) -> Any:
    """Parse ``text`` as ``kind`` within every bound; raise ``ParseError`` otherwise.

    ``ValueError`` is for programmer errors (unknown kind, negative cap).
    """
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    if max_bytes < 0:
        raise ValueError("max_bytes must not be negative")
    loader = {"json": _json_load, "yaml": _yaml_load, "toml": _toml_load}[kind]
    _check_text(text, max_bytes)
    try:
        tree = loader(text)
        _walk_check(tree, max_nodes)
    except ParseError:
        raise
    except (RecursionError, MemoryError):
        raise ParseError(f"{kind} does not parse: too deep or too large") from None
    except Exception as exc:  # any parser error is "does not parse"
        raise ParseError(f"{kind} does not parse: {type(exc).__name__}") from None
    return tree


# --- parse budget -----------------------------------------------------------------------------

PARSE_BUDGET_BYTES = 1_048_576
"""Default total text size one ``ParseBudget`` lets through the parsers: one pre-image and three
post-images at the default 256 KiB target cap, about 10 s of the pure YAML loader."""
_BUDGET_CACHE_ENTRIES = 4


class BudgetExceeded(ParseError):
    """The parse budget is spent; the edit is refused (never silently unchecked)."""


class ParseBudget:
    """Bounds the total parse work of one operation and reuses parses of identical text.

    One budget is shared by every ``check_structured`` call of a command (propose, edit and
    accept each build one). Text seen before (same kind, same bytes) is served from a small cache
    without charge, so the unchanged pre-image is parsed once however many checks use it. New
    text is charged its UTF-8 size before it is parsed; a failure is cached too, and a text
    that would overrun the budget raises ``BudgetExceeded`` without parsing. Pure: no files.
    """

    def __init__(self, total_bytes: int = PARSE_BUDGET_BYTES) -> None:
        if total_bytes < 0:
            raise ValueError("total_bytes must not be negative")
        self.remaining = total_bytes
        self._cache: dict[tuple[str, str, int], object] = {}

    def parse(self, kind: str, text: str, *, max_bytes: int) -> Any:
        """``parse_text`` with caching and the budget; raises ``ParseError`` like it does."""
        raw = text.encode("utf-8", "surrogatepass")
        key = (kind, hashlib.sha256(raw).hexdigest(), max_bytes)
        if key in self._cache:
            hit = self._cache.pop(key)
            self._cache[key] = hit  # a hit makes the entry the newest (LRU)
            if isinstance(hit, ParseError):
                raise hit
            return hit
        if len(raw) > self.remaining:
            raise BudgetExceeded("the parse budget for this operation is spent")
        self.remaining -= len(raw)
        try:
            tree = parse_text(kind, text, max_bytes=max_bytes)
        except ParseError as exc:
            self._remember(key, exc)
            raise
        self._remember(key, tree)
        return tree

    def _remember(self, key: tuple[str, str, int], value: object) -> None:
        if len(self._cache) >= _BUDGET_CACHE_ENTRIES:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = value


# --- structural equality ----------------------------------------------------------------------


def _same(left: object, right: object) -> bool:
    """Type-strict structural equality, iterative, with its own ``MAX_NODES`` budget.

    Running out of budget counts as "different" (conservative for a warning).
    """
    stack: list[tuple[object, object]] = [(left, right)]
    visited = 0
    while stack:
        a, b = stack.pop()
        visited += 1
        if visited > MAX_NODES or type(a) is not type(b):
            return False
        if isinstance(a, dict) and isinstance(b, dict):
            if len(a) != len(b):
                return False
            lookup = {(type(k), k): v for k, v in b.items()}
            for key, value in a.items():
                try:
                    other = lookup[(type(key), key)]
                except KeyError:
                    return False
                stack.append((value, other))
        elif isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
            if len(a) != len(b):
                return False
            stack.extend(zip(a, b, strict=True))
        elif isinstance(a, float) and a != a and b != b:  # both NaN: same text, no change
            continue
        elif a != b:  # scalars and sets of scalars; NaN against anything else differs
            return False
    return True


# --- the structured rule ----------------------------------------------------------------------


@dataclass(frozen=True)
class StructuredCheck:
    """Result of the structured-target rules for one edit.

    ``checked`` is false when the rule did not apply (not structured, or the pre-image does not
    parse). ``rule`` is ``"parse"`` for a failure, else ``None``.
    """

    checked: bool
    rule: str | None = None
    detail: str = field(default="")
    trust_key_changed: bool = False

    @property
    def ok(self) -> bool:
        return self.rule is None


def check_structured(
    name: str, pre: str, post: str, *, max_bytes: int, budget: ParseBudget | None = None
) -> StructuredCheck:
    """Apply the parse rule and the trust-key warning to a target's pre- and post-image.

    With a ``budget`` the parses are cached and bounded; an exhausted budget fails the parse
    rule (fail closed) instead of skipping it.
    """
    kind = classify(name)
    if kind is None:
        return StructuredCheck(checked=False)
    parse_one = parse_text if budget is None else budget.parse
    try:
        before = parse_one(kind, pre, max_bytes=max_bytes)
    except BudgetExceeded as exc:
        return StructuredCheck(checked=True, rule="parse", detail=str(exc))
    except MergeKeyRefused:
        # the structure cannot be checked, so warn whenever the text changed
        return StructuredCheck(checked=False, trust_key_changed=pre != post)
    except ParseError:
        return StructuredCheck(checked=False)  # JSONC and other pre-existing breakage
    try:
        after = parse_one(kind, post, max_bytes=max_bytes)
    except ParseError as exc:
        return StructuredCheck(checked=True, rule="parse", detail=str(exc))
    if type(before) is not type(after):
        detail = f"top-level type changed from {type(before).__name__} to {type(after).__name__}"
        return StructuredCheck(checked=True, rule="parse", detail=detail)
    return StructuredCheck(checked=True, trust_key_changed=_trust_changed(before, after))


_MISSING = object()


def _trust_changed(before: object, after: object) -> bool:
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    for key in sorted(TRUST_KEYS):
        old = before.get(key, _MISSING)
        new = after.get(key, _MISSING)
        if old is _MISSING and new is _MISSING:
            continue
        if old is _MISSING or new is _MISSING or not _same(old, new):
            return True
    return False


# --- frontmatter zone reader ------------------------------------------------------------------

FENCE = re.compile(r"﻿?[ \t]*(?:-{3,}|\.{3}|\+{3,})[ \t]*\r?\n?")
"""A fence-like line; use with ``fullmatch``."""
_YAML_LINE_BREAKS = frozenset("\r\x0b\x0c\x85\u2028\u2029")
"""Characters PyYAML treats as line breaks besides LF (a trailing CR of CRLF is tolerated)."""
_ZONE_KEY = re.compile(r"""["']?(description|argument-hint)["']?\s*:""")
FM_LINE = re.compile(
    r"(?P<key>description|argument-hint): [A-Za-z0-9(]"
    rf"(?:(?!---|\+\+\+|\.\.\.)[^\r\n\x0b\x0c\x85\u2028\u2029]){{0,{FM_LINE_MAX - 1}}}\r?\n?"
)
"""The only editable frontmatter line forms; use with ``fullmatch``."""


@dataclass(frozen=True)
class FrontmatterZone:
    """Zero-based line indices: ``zone`` is the restricted range, ``frozen`` never changes."""

    zone: range
    frozen: frozenset[int]
    opened: bool = False
    """True when the zone follows a real fence-like opener (restriction-only otherwise)."""


def split_lines(text: str) -> list[str]:
    """Split on LF only (keeping line ends); other Unicode separators are not line breaks."""
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _is_blank(line: str) -> bool:
    return line.rstrip("\r\n").strip(" \t") == ""


def frontmatter_zone(text: str) -> FrontmatterZone:
    """Locate the frontmatter zone and the frozen lines of a markdown image (see Edit rules)."""
    lines = split_lines(text)
    first: int | None = None
    for index, line in enumerate(lines):
        probe = line[1:] if index == 0 and line.startswith("﻿") else line
        if not _is_blank(probe):
            first = index
            break
    suspect = False
    if first is not None:
        probe = lines[first]
        if first == 0 and probe.startswith("﻿"):
            probe = probe[1:]
        suspect = probe.lstrip(" \t")[:1] in ("-", ".", "+")
    fences = [i for i, line in enumerate(lines) if FENCE.fullmatch(line)]
    opener = next((i for i in fences if i < FRONTMATTER_OPENER_LINES), None)
    if opener is None and first is not None and FENCE.fullmatch(lines[first]):
        opener = first  # blank lines before a real opener cannot push it out of the window
    frozen: set[int] = set()
    if first is not None:
        frozen.add(first)
    if opener is not None:
        frozen.update(range(opener + 1))
        closer = next((i for i in fences if i > opener), None)
        end = len(lines) if closer is None else closer
        zone = range(opener + 1, end)
    elif suspect and first is not None:
        # no opener: from the suspect first line to the first (late) fence line, or to the end
        zone = range(first if fences else 0, fences[0] if fences else len(lines))
    else:
        zone = range(0)
    return FrontmatterZone(zone=zone, frozen=frozenset(frozen), opened=opener is not None)


def zone_is_valid(lines: list[str], *, max_bytes: int = DEFAULT_MAX_BYTES) -> bool:
    """True when no line holds a foreign line break, no key repeats and the zone is a mapping.

    The editable keys count at most once per zone in any column-0 form (plain, quoted or block
    scalar header), not only in ``FM_LINE`` form. An empty zone, or one that is only comments,
    is valid. Parsing is bounded like any target.
    """
    seen: set[str] = set()
    for line in lines:
        body = line[:-2] if line.endswith("\r\n") else line.rstrip("\n")
        if any(ch in _YAML_LINE_BREAKS for ch in body):
            return False
        match = _ZONE_KEY.match(line)
        if match:
            key = match.group(1)
            if key in seen:
                return False
            seen.add(key)
    try:
        tree = parse_text("yaml", "".join(lines), max_bytes=max_bytes)
    except ParseError:
        return False
    return tree is None or isinstance(tree, dict)


# propose creates one ParseBudget per command and carries it in ``prepare.Prepared.budget``
# (artifact.py passes it to edit.apply_pairs).
# edit (cmd_edit.py) creates one ParseBudget per command, as propose does.
# The markdown line-form rule (mdrule.py) consumes frontmatter_zone, FENCE, FM_LINE and
# zone_is_valid.
