"""Schema validation helper for tests: validate a document against a file under ``schemas/``.

Cross-file ``$ref`` between schemas (pinned copies reference their siblings by relative id) is
resolved from the files themselves, never from the network.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"


def schema_files() -> list[Path]:
    return sorted(SCHEMAS.rglob("*.json"))


@lru_cache(maxsize=1)
def _registry() -> Registry:
    registry: Registry = Registry()
    for path in schema_files():
        doc = json.loads(path.read_text(encoding="utf-8"))
        resource = Resource.from_contents(doc, default_specification=DRAFT202012)
        registry = registry.with_resource(
            doc.get("$id", path.relative_to(SCHEMAS).as_posix()), resource
        )
    return registry


def errors(instance: Any, schema: str) -> list[str]:
    """Validation errors of ``instance`` against ``schemas/<schema>`` (empty when valid).

    ``schema`` may end in ``#/$defs/name`` to validate against one definition.
    """
    rel, _, fragment = schema.partition("#")
    doc = json.loads((SCHEMAS / rel).read_text(encoding="utf-8"))
    if fragment:
        doc = {"$schema": doc["$schema"], "$ref": f"{doc['$id']}#{fragment}"}
    validator = Draft202012Validator(doc, registry=_registry())
    return [
        f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
        for e in sorted(
            validator.iter_errors(instance), key=lambda e: list(map(str, e.absolute_path))
        )
    ]


def assert_valid(instance: Any, schema: str) -> None:
    found = errors(instance, schema)
    assert not found, f"{schema}: " + "; ".join(found[:5])
