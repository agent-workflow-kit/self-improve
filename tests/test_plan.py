"""The plan hash: canonical encoding, the documented golden value, and what it covers."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import pytest

from self_improve import plan

DOC_PLAN: dict[str, Any] = {
    "v": 1,
    "action": "accept",
    "proposal_id": "sp-k3m7q2xa",
    "revision": 1,
    "target": {
        "path": "/work/skills/review/SKILL.md",
        "parent": "/work/skills/review",
        "tier": "ordinary",
        "pre_sha256": "748b98a0ef5cc4cc99292b43b5c2e57e432cf5e1b3af946ed74340182bf85604",
        "size": 29,
    },
    "edit_sha256": "6a15dc2cc594d7781849e37f32c384e69986378adabf9a622ef027e97ad6c698",
    "post_sha256": "58cc326b699c5e66285562accfcf660f1ff9d607810eed6d1c7a58c874cfd25d",
}
DOC_HASH = "ce403cb092bf8ef6db4d51da8fa2c76c7f6d774cebedbd0b7aba0af580250191"
H1, H2, H3 = "1" * 64, "2" * 64, "3" * 64


def make(**kw: Any) -> plan.Plan:
    base: dict[str, Any] = {
        "action": "accept",
        "proposal_id": "sp-aaaaaaaa",
        "revision": 1,
        "path": "/w/a/SKILL.md",
        "tier": "ordinary",
        "pre_sha256": H1,
        "size": 10,
        "edit_sha256": H2,
        "post_sha256": H3,
    }
    base.update(kw)
    return plan.Plan(**base)


def test_documented_example_hash() -> None:
    p = plan.Plan(
        action="accept",
        proposal_id="sp-k3m7q2xa",
        revision=1,
        path="/work/skills/review/SKILL.md",
        tier="ordinary",
        pre_sha256=DOC_PLAN["target"]["pre_sha256"],
        size=29,
        edit_sha256=DOC_PLAN["edit_sha256"],
        post_sha256=DOC_PLAN["post_sha256"],
    )
    assert p.document() == DOC_PLAN
    assert p.sha256() == DOC_HASH


def test_canonical_json_is_sorted_compact_ascii() -> None:
    raw = plan.canonical_json({"b": 1, "a": ["é", "\U0001f600"]})
    assert raw == b'{"a":["\\u00e9","\\ud83d\\ude00"],"b":1}'
    assert raw.isascii()


def test_hash_is_the_sha256_of_the_canonical_document() -> None:
    p = make()
    assert p.sha256() == hashlib.sha256(plan.canonical_json(p.document())).hexdigest()


def test_parent_is_derived_not_given() -> None:
    assert make(path="/w/a/SKILL.md").document()["target"]["parent"] == "/w/a"
    assert make(path="/SKILL.md").document()["target"]["parent"] == "/"


CHANGES: list[dict[str, Any]] = [
    {"action": "undo", "edit_sha256": None},
    {"proposal_id": "sp-bbbbbbbb"},
    {"revision": 2},
    {"path": "/w/a/OTHER.md"},
    {"path": "/w/b/SKILL.md"},
    {"tier": "sensitive"},
    {"pre_sha256": "4" * 64},
    {"size": 11},
    {"edit_sha256": "5" * 64},
    {"post_sha256": "6" * 64},
]


@pytest.mark.parametrize("change", CHANGES)
def test_every_field_changes_the_hash(change: dict[str, Any]) -> None:
    assert make(**change).sha256() != make().sha256()


def test_hashes_are_pairwise_distinct() -> None:
    hashes = {make(**c).sha256() for c in CHANGES} | {make().sha256()}
    assert len(hashes) == len(CHANGES) + 1


def test_no_collision_across_field_boundaries() -> None:
    # path/size and path text that looks like the encoding of the next fields
    a = make(path='/w/a","parent":"/x')
    b = make(path="/w/a")
    assert a.sha256() != b.sha256()
    # the same bytes distributed differently over adjacent hashes
    c = make(pre_sha256="a" * 63 + "b", post_sha256="c" * 64)
    d = make(pre_sha256="a" * 64, post_sha256="b" + "c" * 63)
    assert c.sha256() != d.sha256()


def test_edit_hash_is_over_the_ordered_pairs() -> None:
    one = plan.edit_sha256([("a", "b"), ("c", "d")])
    assert one != plan.edit_sha256([("c", "d"), ("a", "b")])
    assert one != plan.edit_sha256([("a", "b"), ("c", "e")])
    expected = hashlib.sha256(b'[{"new":"b","old":"a"},{"new":"d","old":"c"}]').hexdigest()
    assert one == expected


def test_edit_hash_does_not_merge_pairs() -> None:
    assert plan.edit_sha256([("ab", "c")]) != plan.edit_sha256([("a", "bc")])
    assert plan.edit_sha256([("a", ""), ("b", "c")]) != plan.edit_sha256([("a", "b"), ("", "c")])


def test_edit_hash_needs_text_pairs() -> None:
    with pytest.raises(ValueError):
        plan.edit_sha256([])
    with pytest.raises(ValueError):
        plan.edit_sha256([("a", 1)])  # type: ignore[list-item]


BAD: list[dict[str, Any]] = [
    {"action": "apply"},
    {"proposal_id": "sp-AAAAAAAA"},
    {"revision": 0},
    {"revision": 1001},
    {"revision": True},
    {"path": "relative/a.md"},
    {"path": "/w/../a.md"},
    {"path": "/w/a\nb.md"},
    {"path": "/"},
    {"tier": "refused"},
    {"tier": "other"},
    {"pre_sha256": "A" * 64},
    {"pre_sha256": "1" * 63},
    {"size": -1},
    {"size": 2**32 + 1},
    {"size": 1.0},
    {"post_sha256": None},
    {"edit_sha256": None},  # accept needs an edit hash
    {"action": "undo"},  # undo has none
]


@pytest.mark.parametrize("change", BAD)
def test_bad_fields_are_programming_errors(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        make(**change)


def test_undo_plan_has_a_null_edit_hash() -> None:
    p = make(action="undo", edit_sha256=None)
    assert p.document()["edit_sha256"] is None
    json.dumps(p.document())


def test_document_is_a_copy() -> None:
    p = make()
    doc = p.document()
    before = p.sha256()
    doc["target"]["size"] = 99
    assert p.sha256() == before
    assert copy.deepcopy(p.document()) == p.document()


def test_review_digest_covers_review_and_summary_line() -> None:
    base = plan.review_digest("view\n", "line")
    assert base != plan.review_digest("view2\n", "line")
    assert base != plan.review_digest("view\n", "line2")
    assert plan.review_digest("a\nb", "c") != plan.review_digest("a", "b\nc")
