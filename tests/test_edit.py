"""The edit engine (issue #14): pair rules, character rules, line endings, caps, secrets, parse.

Secret fixtures are assembled at run time from short pieces so this file holds no string that
looks like a credential to a scanner.
"""

from __future__ import annotations

import ast
import hashlib
import random
from collections.abc import Callable
from pathlib import Path

import pytest

from self_improve import edit, parse
from self_improve.edit import EditLimits, InvalidEdit, Pair, TargetRefused

SRC = Path(__file__).resolve().parent.parent / "src" / "self_improve"
HOME = "/home/someone"
LIMITS = EditLimits()
MASKED = "Zq7" + "Lm9x" * 4


def run(
    pre: str | bytes,
    pairs: list[tuple[str, str]],
    *,
    name: str = "notes.txt",
    limits: EditLimits = LIMITS,
    env: dict[str, str] | None = None,
    **kw: object,
) -> edit.EditResult:
    raw = pre if isinstance(pre, bytes) else pre.encode("utf-8")
    return edit.apply_pairs(raw, pairs, name=name, limits=limits, env=env or {}, home=HOME, **kw)  # type: ignore[arg-type]


def rule_of(pre: str | bytes, pairs: list[tuple[str, str]], **kw: object) -> str:
    with pytest.raises(InvalidEdit) as info:
        run(pre, pairs, **kw)  # type: ignore[arg-type]
    return info.value.rule


# --- the corpus: each row is (pre, pairs, expected post) or (pre, pairs, rule) -----------------

OK_ROWS: list[tuple[str, list[tuple[str, str]], str]] = [
    ("a\nb\nc\n", [("b", "B")], "a\nB\nc\n"),
    ("a\nb\nc\n", [("a\n", "")], "b\nc\n"),
    ("a\nb\nc\n", [("b\n", "b\nb2\n")], "a\nb\nb2\nc\n"),
    ("a\nb\nc\n", [("a", "A"), ("c", "C")], "A\nb\nC\n"),
    ("a\nb\nc\n", [("c", "C"), ("a", "A")], "A\nb\nC\n"),
    ("a\nb\nc\n", [("a", "A"), ("b", "B"), ("c", "C")], "A\nB\nC\n"),
    ("ab", [("a", "x"), ("b", "y")], "xy"),  # adjacent spans are not overlapping
    ("aaa", [("aaa", "b")], "b"),
    ("x\n", [("x\n", "y\n")], "y\n"),
    ("x", [("x", "y\n")], "y\n"),  # old covers the end: final newline may be added
    ("x\n", [("x\n", "y")], "y"),  # and removed
    ("x\ny", [("y", "z\n")], "x\nz\n"),
    ("tab\there\n", [("\t", "  ")], "tab  here\n"),
    ("a\n", [("a", "b\tc")], "b\tc\n"),
    ("héllo wörld\n", [("wörld", "welt")], "héllo welt\n"),
    ("日本語\n", [("本", "x")], "日x語\n"),
    ("a\n", [("a", "é")], "é\n"),
    ("a\n", [("a", "\U0001f600")], "\U0001f600\n"),  # an emoji (So) is not refused alone
    ("a  b\n", [("a  b", "a b")], "a b\n"),
    ("a\u00a0b\n", [("b", "c")], "a\u00a0c\n"),  # NBSP (Zs) is fine
    ("\n\n\n", [("\n\n\n", "x\n")], "x\n"),
    ("a\n\n\nb\n", [("\n\n\n", "\n\n")], "a\n\nb\n"),
    ("key: v\n", [("v", "w")], "key: w\n"),
]
CRLF_ROWS: list[tuple[str, list[tuple[str, str]], str]] = [
    ("a\r\nb\r\nc\r\n", [("b", "B")], "a\r\nB\r\nc\r\n"),
    ("a\r\nb\r\nc\r\n", [("b\r\n", "b\r\nb2\r\n")], "a\r\nb\r\nb2\r\nc\r\n"),
    ("a\r\nb\r\nc\r\n", [("a\r\n", "")], "b\r\nc\r\n"),
    ("a\r\nb", [("b", "b\r\n")], "a\r\nb\r\n"),
    ("a\r\nb\r\n", [("b\r\n", "b")], "a\r\nb"),
    ("a\r\nb\r\n", [("a\r\nb", "x\r\ny\r\nz")], "x\r\ny\r\nz\r\n"),
    ("one\r\n", [("one", "uno")], "uno\r\n"),
]

FAIL_ROWS: list[tuple[str, list[tuple[str, str]], str]] = [
    ("a\nb\n", [("", "x")], "old_not_found"),
    ("a\nb\n", [("zz", "x")], "old_not_found"),
    ("a\nb\n", [("A", "x")], "old_not_found"),
    ("a\nb\n", [("a\nb\n\n", "x")], "old_not_found"),
    ("a\nb\n", [("a\r\n", "x")], "old_not_found"),
    ("a\nb\n", [("\x00", "x")], "old_not_found"),
    ("aXa\n", [("a", "b")], "old_not_unique"),
    ("aaa\n", [("aa", "b")], "old_not_unique"),  # overlapping occurrences are two places
    ("a\na\n", [("a\n", "b\n")], "old_not_unique"),
    ("ab\n", [("a", "x"), ("a", "y")], "old_not_unique"),  # the same old twice
    ("ab\n", [("a", "x"), ("a", "x")], "old_not_unique"),
    ("a\n", [("a", "a")], "old_equals_new"),
    ("a\nb\n", [("b", "B"), ("a", "a")], "old_equals_new"),
    ("abcd\n", [("abc", "x"), ("bcd", "y")], "overlap"),
    ("abcd\n", [("abcd", "x"), ("bc", "y")], "overlap"),
    ("abcd\n", [("bc", "y"), ("abcd", "x")], "overlap"),
    ("a\n", [("a", "b\rc")], "line_ending"),
    ("a\n", [("a", "b\r\nc")], "line_ending"),
    ("a\n", [("a", "b\r")], "line_ending"),
    ("a\r\nb\r\n", [("a", "x\ny")], "line_ending"),
    ("a\r\nb\r\n", [("a", "x\r")], "line_ending"),
    ("a\r\nb\r\n", [("a", "x\ry")], "line_ending"),
    ("a\r\nb\r\n", [("a\r", "x")], "line_ending"),  # splits a CRLF
    ("a\r\nb\r\n", [("\nb", "b")], "line_ending"),  # splits a CRLF
    ("a\nb\n", [("a", "x\x00")], "refused_char"),
    ("a\nb\n", [("a", "x\x07")], "refused_char"),
    ("a\nb\n", [("a", "x\x1b[0m")], "refused_char"),
    ("a\nb\n", [("a", "x\x7f")], "refused_char"),
    ("a\nb\n", [("a", "x\x85")], "refused_char"),  # NEL
    ("a\nb\n", [("a", "x\u2028")], "refused_char"),
    ("a\nb\n", [("a", "x\u2029")], "refused_char"),
    ("a\nb\n", [("a", "x\u200b")], "refused_char"),  # ZWSP (Cf)
    ("a\nb\n", [("a", "x\u202e")], "refused_char"),  # bidi override (Cf)
    ("a\nb\n", [("a", "x\u2066")], "refused_char"),
    ("a\nb\n", [("a", "x\ufeff")], "refused_char"),  # BOM in new
    ("a\nb\n", [("a", "x\ue000")], "refused_char"),  # private use (Co)
    ("a\nb\n", [("a", "x\U000f0000")], "refused_char"),
    ("a\nb\n", [("a", "x\u0378")], "refused_char"),  # unassigned (Cn)
    ("a\nb\n", [("a", "x\U0010ffff")], "refused_char"),
    ("a\nb\n", [("a", "x\udc80")], "refused_char"),  # lone surrogate
    ("a\nb\n", [("a", "x\ud800y")], "refused_char"),
    ("a\nb\n", [("a", "x\u034f")], "refused_char"),
    ("a\nb\n", [("a", "x\u115f")], "refused_char"),
    ("a\nb\n", [("a", "x\u1160")], "refused_char"),
    ("a\nb\n", [("a", "x\u17b4")], "refused_char"),
    ("a\nb\n", [("a", "x\u17b5")], "refused_char"),
    ("a\nb\n", [("a", "x\u2800")], "refused_char"),
    ("a\nb\n", [("a", "x\u3164")], "refused_char"),
    ("a\nb\n", [("a", "x\uffa0")], "refused_char"),
    ("a\nb\n", [("a", "x\U000e0100")], "refused_char"),
    ("a\nb\n", [("a", "x\U000e01ef")], "refused_char"),
    # emoji ZWJ sequence and variation selector in new
    ("a\nb\n", [("a", "\U0001f468\u200d\U0001f469")], "refused_char"),
    ("a\nb\n", [("a", "\u2764\ufe0f")], "refused_char"),
    ("a\nb\n", [("a", "x\u180b")], "refused_char"),
    ("a\nb\n", [("a", "x\u180f")], "refused_char"),
    ("a\nb\n", [("a", "\u00ad")], "refused_char"),  # soft hyphen (Cf)
]
FAIL_ROWS += [("a\nb\n", [("a", f"x{chr(c)}")], "refused_char") for c in range(0xFE00, 0xFE10)]
FAIL_ROWS += [("a\nb\n", [("a", f"x{chr(c)}")], "refused_char") for c in (*range(0, 9), 11, 12)]
FAIL_ROWS += [("a\nb\n", [("a", f"x{chr(c)}")], "refused_char") for c in range(0x0E, 0x20)]
FAIL_ROWS += [("a\nb\n", [("a", f"x{chr(c)}")], "refused_char") for c in range(0x80, 0xA0)]

_MORE = [*range(0xFDD0, 0xFDF0), 0xFFFE, 0xFFFF, *range(0x200B, 0x2010), *range(0x202A, 0x202F)]
_MORE += [*range(0x2060, 0x2065), 0x2066, 0x2069, 0xE0001, 0xE0020]
FAIL_ROWS += [("a\nb\n", [("a", f"x{chr(c)}")], "refused_char") for c in _MORE]


@pytest.mark.parametrize(("pre", "pairs", "post"), OK_ROWS + CRLF_ROWS)
def test_corpus_applies(pre: str, pairs: list[tuple[str, str]], post: str) -> None:
    result = run(pre, pairs)
    assert result.post == post.encode("utf-8")
    assert result.post_sha256 == hashlib.sha256(post.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(("pre", "pairs", "rule"), FAIL_ROWS)
def test_corpus_refuses(pre: str, pairs: list[tuple[str, str]], rule: str) -> None:
    assert rule_of(pre, pairs) == rule


def _generated_rows() -> list[tuple[str, list[tuple[str, str]], str]]:
    """LF and CRLF variants of simple edits, with and without a final newline."""
    rows = []
    for ending in ("\n", "\r\n"):
        for final in (True, False):
            body = ending.join(["alpha", "beta", "gamma", "delta"]) + (ending if final else "")
            for old, new in [("beta", "BETA"), ("alpha", "a" + ending + "b"), ("delta", "")]:
                post = body.replace(old, new, 1)
                rows.append((body, [(old, new)], post))
            rows.append(
                (
                    body,
                    [("alpha", "A"), ("gamma", "G")],
                    body.replace("alpha", "A").replace("gamma", "G"),
                )
            )
    return rows


@pytest.mark.parametrize(("pre", "pairs", "post"), _generated_rows())
def test_generated_corpus(pre: str, pairs: list[tuple[str, str]], post: str) -> None:
    assert run(pre, pairs).post == post.encode("utf-8")


def test_corpus_has_at_least_200_cases() -> None:
    total = len(OK_ROWS) + len(CRLF_ROWS) + len(FAIL_ROWS) + len(_generated_rows())
    assert total >= 200


# --- rule names, one negative each ----------------------------------------------------------


def _final_newline_rule() -> str:
    with pytest.raises(InvalidEdit) as info:
        edit._check_final_newline("a\nb\n", "a\nb", [edit.Span(0, 1, "x")])
    return info.value.rule


_TINY = EditLimits(new_text_max_bytes=10)
_OK_HASH = hashlib.sha256(b"b\n").hexdigest()
_MANY = "".join(f"line{i:03d}\n" for i in range(30))
NEGATIVE_CASES: dict[str, Callable[[], str]] = {
    "old_not_unique": lambda: rule_of("aXa\n", [("a", "b")]),
    "old_not_found": lambda: rule_of("a\n", [("zz", "b")]),
    "old_equals_new": lambda: rule_of("a\n", [("a", "a")]),
    "overlap": lambda: rule_of("abcd\n", [("abc", "x"), ("bcd", "y")]),
    "too_many_pairs": lambda: rule_of(_MANY, [(f"line{i:03d}", f"L{i:03d}") for i in range(21)]),
    "refused_char": lambda: rule_of("a\n", [("a", "x\u200b")]),
    "frontmatter_key": lambda: rule_of("a\n", [("a", "b\n---")], name="s.md"),
    "exec_or_import_line": lambda: rule_of("# T\na\n", [("a", "b\n!ls")], name="s.md"),
    "line_ending": lambda: rule_of("a\n", [("a", "b\rc")]),
    "final_newline": _final_newline_rule,  # unreachable through apply_pairs, see below
    "too_large": lambda: rule_of("a\n", [("a", "x" * 11)], limits=_TINY),
    "ratio": lambda: rule_of(_MANY, [(f"line{i:03d}\n", "") for i in range(10)]),
    "diff_too_long": lambda: rule_of(
        _MANY, [("line001", "x")], limits=EditLimits(max_diff_lines=3)
    ),
    "post_mismatch": lambda: rule_of(
        "a\n", [("a", "c")], mode="accept", expected_post_sha256=_OK_HASH
    ),
    "contains_secret": lambda: rule_of("a\n", [("a", MASKED)], env={"API_TOKEN": MASKED}),
    "parse": lambda: rule_of('{"a": 1}\n', [("1", ",")], name="x.json"),
}


@pytest.mark.parametrize("rule", sorted(NEGATIVE_CASES))
def test_negative_case_produces_exact_rule_name(rule: str) -> None:
    assert NEGATIVE_CASES[rule]() == rule


def test_every_rule_has_a_negative_case_with_exact_name() -> None:
    assert set(edit.RULES) == set(NEGATIVE_CASES)


def test_too_many_pairs() -> None:
    pre = "".join(f"line{i:03d}\n" for i in range(60))
    pairs = [(f"line{i:03d}", f"L{i:03d}") for i in range(21)]
    assert rule_of(pre, pairs) == "too_many_pairs"
    wide = EditLimits(max_changed_ratio=1.0)  # 20 replaced lines are 40 changed lines
    assert run(pre, pairs[:20], limits=wide).post


def test_too_many_pairs_not_checked_at_accept() -> None:
    pre = "".join(f"line{i:03d}\n" for i in range(30))
    pairs = [(f"line{i:03d}", f"L{i:03d}") for i in range(25)]
    assert run(pre, pairs, mode="accept").post


def test_new_text_cap_and_result_cap() -> None:
    small = EditLimits(new_text_max_bytes=10)
    assert rule_of("a\n", [("a", "x" * 11)], limits=small) == "too_large"
    assert run("a\n", [("a", "x" * 10)], limits=small).post
    # bytes, not characters
    assert rule_of("a\n", [("a", "é" * 6)], limits=small) == "too_large"
    # the sum over pairs
    assert rule_of("a b\n", [("a", "x" * 6), ("b", "y" * 6)], limits=small) == "too_large"
    capped = EditLimits(target_max_bytes=20)
    assert rule_of("a" * 10 + "b\n", [("b", "x" * 15)], limits=capped) == "too_large"


def test_cap_rules_are_draft_only() -> None:
    small = EditLimits(new_text_max_bytes=10, target_max_bytes=20)
    pre = "a" * 10 + "\n"
    assert run(pre, [("a" * 10, "x" * 30)], limits=small, mode="accept").post == b"x" * 30 + b"\n"


def test_huge_new_is_refused_cheaply() -> None:
    assert rule_of("a\n", [("a", "x" * 5_000_000)]) == "too_large"


def test_too_long_to_screen_is_too_large() -> None:
    from self_improve import secrets

    big = "x" * (secrets.MAX_TEXT_CHARS + 1)
    limits = EditLimits(new_text_max_bytes=2 * secrets.MAX_TEXT_CHARS)
    with pytest.raises(InvalidEdit) as info:
        run("a\n", [("a", big)], limits=limits, mode="accept")
    assert (info.value.rule, info.value.pair) == ("too_large", 0)


def test_other_value_errors_from_the_screen_propagate() -> None:
    with pytest.raises(ValueError) as info:
        edit.apply_pairs(
            b"a\n", [("a", "b")], name="n.txt", limits=LIMITS, env={}, home="relative/home"
        )
    assert not isinstance(info.value, InvalidEdit)


def test_target_over_cap_is_refused() -> None:
    with pytest.raises(TargetRefused) as info:
        run("a" * 30, [("a" * 30, "b")], limits=EditLimits(target_max_bytes=20))
    assert info.value.rule == "target_too_large"


def test_final_newline_helper() -> None:
    """The rule is deliberately unreachable through ``apply_pairs``.

    The spec exempts spans that cover the end of the target, and with disjoint non-empty spans
    only such a span can change the last character. The check stays as a safety net for the
    splice logic and for later extensions, so it is tested on the helper directly.
    """
    spans = [edit.Span(0, 1, "x")]
    with pytest.raises(InvalidEdit) as info:
        edit._check_final_newline("a\nb\n", "a\nb", spans)
    assert info.value.rule == "final_newline"
    edit._check_final_newline("a\nb\n", "a\nb", [edit.Span(2, 4, "b")])
    edit._check_final_newline("a\nb\n", "a\nb\n", spans)


def test_final_newline_state_holds_through_apply() -> None:
    assert run("a\nb\n", [("a", "A\n")]).post == b"A\n\nb\n"
    assert run("a\nb", [("a", "A")]).post == b"A\nb"


def test_post_mismatch_at_accept() -> None:
    good = run("a\n", [("a", "b")]).post_sha256
    assert run("a\n", [("a", "b")], mode="accept", expected_post_sha256=good).post == b"b\n"
    assert rule_of("a\n", [("a", "c")], mode="accept", expected_post_sha256=good) == "post_mismatch"


# --- target decoding ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "rule"),
    [
        (b"a\xffb\n", "not_utf8"),
        (b"\xc0\xaf\n", "not_utf8"),  # overlong
        (b"\xed\xa0\x80\n", "not_utf8"),  # encoded surrogate
        (b"a\x00b\n", "nul_byte"),
        (b"a\rb\n", "bare_cr"),
        (b"a\r\r\nb\n", "bare_cr"),
        (b"a\r", "bare_cr"),
        (b"a\r\nb\n", "mixed_line_endings"),
        (b"a\nb\r\n", "mixed_line_endings"),
    ],
)
def test_bad_targets(raw: bytes, rule: str) -> None:
    with pytest.raises(TargetRefused) as info:
        run(raw, [("a", "b")])
    assert info.value.rule == rule


def test_target_without_newline_counts_as_lf() -> None:
    assert edit.decode_target(b"abc", max_bytes=100).ending == "\n"
    assert edit.decode_target(b"a\r\nb", max_bytes=100).ending == "\r\n"


def test_empty_target_and_empty_pairs() -> None:
    assert rule_of("", [("a", "b")]) == "old_not_found"
    with pytest.raises(ValueError):
        run("a", [])
    with pytest.raises(ValueError):
        run("a", [("a", "b")], mode="later")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        run("a", [("a", 1)])  # type: ignore[list-item]


# --- BOM ------------------------------------------------------------------------------------


def test_bom_kept_when_untouched() -> None:
    result = run("\ufeffa\nb\n", [("b", "B")])
    assert result.post == b"\xef\xbb\xbfa\nB\n"


def test_bom_cannot_be_removed() -> None:
    with pytest.raises(InvalidEdit) as info:
        run("\ufeffa\nb\n", [("\ufeffa", "a")])
    assert info.value.rule == "refused_char"


def test_bom_cannot_be_added() -> None:
    assert rule_of("a\n", [("a", "\ufeffa")]) == "refused_char"


def test_unchanged_refused_chars_are_not_revalidated() -> None:
    pre = "ok \u200d\U0001f468\u200d\U0001f469 \ufe0f \u202e end\nb\n"
    result = run(pre, [("b", "B")])
    assert result.post == pre.replace("b\n", "B\n").encode()
    # old may hold refused characters too: it is being removed
    assert run(pre, [("\u202e end", "")]).post


def test_same_chars_in_new_are_refused() -> None:
    assert rule_of("a\n", [("a", "\U0001f468\u200d\U0001f469")]) == "refused_char"
    assert rule_of("a\n", [("a", "\u2764\ufe0f")]) == "refused_char"


def test_detail_does_not_echo_new_text() -> None:
    with pytest.raises(InvalidEdit) as info:
        run("a\n", [("a", "SECRETPREFIX\u200b")])
    assert "SECRETPREFIX" not in info.value.detail
    assert info.value.pair == 0


# --- hostile pair shapes --------------------------------------------------------------------


def test_old_matching_many_places_is_cheap_and_refused() -> None:
    pre = "a" * 200_000 + "\n"
    assert rule_of(pre, [("a", "b")]) == "old_not_unique"
    assert rule_of(pre, [("aa", "b")]) == "old_not_unique"


def test_old_longer_than_target() -> None:
    assert rule_of("a\n", [("a" * 1_000_000, "b")]) == "old_not_found"


def test_overlap_is_checked_in_target_order_not_pair_order() -> None:
    pre = "0123456789\n"
    assert rule_of(pre, [("567", "x"), ("2345", "y")]) == "overlap"
    assert (
        run(pre, [("567", "x"), ("234", "y")]).post == run(pre, [("234", "y"), ("567", "x")]).post
    )


def test_order_independence() -> None:
    pre = "a1 b2 c3 d4\n"
    pairs = [("a1", "A"), ("b2", "B"), ("c3", "C"), ("d4", "D")]
    expected = run(pre, pairs).post
    rng = random.Random(14)
    for _ in range(20):
        shuffled = pairs[:]
        rng.shuffle(shuffled)
        assert run(pre, shuffled).post == expected


def test_new_is_not_searched_for_later_olds() -> None:
    # pairs apply to the original target at once, never one after another
    assert run("a b\n", [("a", "b"), ("b", "c")]).post == b"b c\n"


def test_new_that_recreates_old_is_fine() -> None:
    assert run("a\n", [("a", "aa")]).post == b"aa\n"


def test_many_unicode_forms_nfc_nfd_are_distinct() -> None:
    nfd = "e\u0301"
    assert rule_of("\u00e9\n", [(nfd, "x")]) == "old_not_found"
    assert run("e\u0301\n", [(nfd, "x")]).post == b"x\n"


def test_pair_accepts_plain_tuples_and_pair_tuples() -> None:
    assert run("a\n", [Pair("a", "b")]).post == b"b\n"  # type: ignore[list-item]
    assert run("a\n", [("a", "b")]).post == b"b\n"


# --- secrets --------------------------------------------------------------------------------


def test_masked_env_value_in_new_is_refused() -> None:
    env = {"API_TOKEN": MASKED}
    assert rule_of("a\n", [("a", f"token {MASKED}")], env=env) == "contains_secret"
    assert run("a\n", [("a", "token")], env=env).post == b"token\n"


def test_private_key_header_in_new_is_refused() -> None:
    header = "-----BEGIN " + "RSA PRIVATE " + "KEY-----"
    assert rule_of("a\n", [("a", header)]) == "contains_secret"


def test_ssh_path_in_new_is_refused() -> None:
    assert rule_of("a\n", [("a", "cat ~/.ssh/id_x")]) == "contains_secret"
    assert rule_of("a\n", [("a", f"cat {HOME}/.ssh/id_x")]) == "contains_secret"


def test_secret_in_second_pair_names_the_pair() -> None:
    env = {"API_TOKEN": MASKED}
    with pytest.raises(InvalidEdit) as info:
        run("a b\n", [("a", "x"), ("b", MASKED)], env=env)
    assert (info.value.rule, info.value.pair) == ("contains_secret", 1)
    assert MASKED not in str(info.value)


def test_secret_in_old_or_target_is_not_this_modules_concern() -> None:
    env = {"API_TOKEN": MASKED}
    assert run(f"{MASKED}\n", [(MASKED, "gone")], env=env).post == b"gone\n"


def test_secret_screen_runs_at_accept_with_that_env() -> None:
    env = {"API_TOKEN": MASKED}
    assert rule_of("a\n", [("a", MASKED)], env=env, mode="accept") == "contains_secret"


def test_char_rules_win_over_secret_screen_order() -> None:
    env = {"API_TOKEN": MASKED}
    assert rule_of("a\n", [("a", MASKED + "\x00")], env=env) == "refused_char"


# --- structured targets ---------------------------------------------------------------------


def test_json_edit_must_still_parse() -> None:
    pre = '{"a": 1, "b": 2}\n'
    assert run(pre, [("1", "3")], name="x.json").post == b'{"a": 3, "b": 2}\n'
    assert rule_of(pre, [("1,", "1")], name="x.json") == "parse"
    assert rule_of(pre, [('{"a"', '["a"')], name="x.json") == "parse"


def test_duplicate_key_detail_does_not_echo_new_text() -> None:
    pre = '{"a": 1}\n'
    pairs = [("1", '2, "zzSECRETISH": 3, "zzSECRETISH": 4')]
    with pytest.raises(InvalidEdit) as info:
        run(pre, pairs, name="x.json")
    assert info.value.rule == "parse"
    assert "zzSECRETISH" not in info.value.detail
    assert "zzSECRETISH" not in str(info.value)


def test_json_top_level_type_change_is_parse() -> None:
    assert rule_of("[1]\n", [("[1]", '{"a": 1}')], name="x.json") == "parse"


def test_unparsable_pre_image_skips_the_rule() -> None:
    assert run('{"a": 1, // c\n}\n', [("1", "2")], name="x.json").post


def test_yaml_and_toml() -> None:
    assert rule_of("a: [1, 2]\n", [("2]", "2")], name="x.yaml") == "parse"
    assert run("a: 1\n", [("1", "2")], name="x.yml").post == b"a: 2\n"
    assert rule_of("a = 1\n", [("1", '"')], name="x.toml") == "parse"


def test_trust_key_change_sets_the_warning() -> None:
    pre = '{"hooks": {}, "x": 1}\n'
    assert run(pre, [("1", "2")], name="s.json").trust_key_changed is False
    assert run(pre, [("{}", '{"a": 1}')], name="s.json").trust_key_changed is True


def test_yaml_merge_key_in_new_is_parse() -> None:
    assert rule_of("a: 1\nb: 2\n", [("b: 2", "b:\n  <<: {c: 1}")], name="x.yaml") == "parse"


def test_parse_budget_exhaustion_fails_closed() -> None:
    budget = parse.ParseBudget(10)
    assert rule_of('{"a": 1}\n', [("1", "2")], name="x.json", budget=budget) == "parse"
    # not silently unchecked: a bad edit under a spent budget is refused too
    assert rule_of('{"a": 1}\n', [("1", ",")], name="x.json", budget=budget) == "parse"


def test_parse_budget_reuses_the_pre_image() -> None:
    pre = '{"a": 1}\n'
    budget = parse.ParseBudget(len(pre) + 3 * len('{"a": 2}\n'))
    for value in "234":
        assert run(pre, [("1", value)], name="x.json", budget=budget).post
    assert budget.remaining == 0 or budget.remaining >= 0
    # a fifth distinct post-image no longer fits
    assert rule_of(pre, [("1", "5")], name="x.json", budget=budget) == "parse"


def test_budget_charges_per_distinct_text_once() -> None:
    budget = parse.ParseBudget(100)
    budget.parse("json", "[1]", max_bytes=1000)
    left = budget.remaining
    budget.parse("json", "[1]", max_bytes=1000)
    assert budget.remaining == left
    with pytest.raises(parse.ParseError):
        budget.parse("json", "[", max_bytes=1000)
    left = budget.remaining
    with pytest.raises(parse.ParseError):
        budget.parse("json", "[", max_bytes=1000)
    assert budget.remaining == left  # failures are cached too


def test_budget_keeps_the_pre_image_cached_across_many_post_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pre = "[" + "1," * 98 + "10]"
    assert len(pre) == 200
    calls: list[str] = []
    real = parse.parse_text

    def counting(kind: str, text: str, *, max_bytes: int) -> object:
        calls.append(text)
        return real(kind, text, max_bytes=max_bytes)

    monkeypatch.setattr(parse, "parse_text", counting)
    budget = parse.ParseBudget(10_000)
    for i in range(6):
        budget.parse("json", pre, max_bytes=1000)
        budget.parse("json", pre.replace("[1", f"[{i + 2}", 1), max_bytes=1000)
    assert calls.count(pre) == 1
    assert budget.remaining == 10_000 - 7 * len(pre)


def test_budget_rejects_negative() -> None:
    with pytest.raises(ValueError):
        parse.ParseBudget(-1)


# --- property tests (seeded; no external library) -------------------------------------------

ALPHABET = ["a", "b", "c", " ", "é", "日", "\t", "x1", "--", "{", "}"]


def _random_text(rng: random.Random, ending: str) -> str:
    lines = ["".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, 8))) for _ in range(10)]
    return ending.join(lines) + rng.choice(["", ending])


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_property_disjoint_pairs_match_a_reference_splice(ending: str) -> None:
    rng = random.Random(1400 + len(ending))
    done = 0
    for _ in range(400):
        pre = _random_text(rng, ending)
        cuts = sorted(rng.sample(range(len(pre) + 1), 4)) if len(pre) >= 6 else []
        if not cuts:
            continue
        pairs = [(pre[cuts[0] : cuts[1]], "Q"), (pre[cuts[2] : cuts[3]], "R" + "z")]
        if any(not old or _count(pre, old) != 1 for old, _ in pairs) or pairs[0][0] == pairs[1][0]:
            continue
        expected = pre[: cuts[0]] + "Q" + pre[cuts[1] : cuts[2]] + "Rz" + pre[cuts[3] :]
        try:
            got = run(pre, pairs)
        except InvalidEdit as exc:
            # the line-ending rules can trip on splitting a CRLF or losing the end, and the
            # changed-line cap on a small file
            assert exc.rule in {"line_ending", "final_newline", "ratio"}, exc
            continue
        assert got.post == expected.encode()
        assert got.post_sha256 == hashlib.sha256(got.post).hexdigest()
        assert got.post != pre.encode()
        done += 1
    assert done > 20


def _count(text: str, old: str) -> int:
    count, i = 0, text.find(old)
    while i >= 0:
        count, i = count + 1, text.find(old, i + 1)
    return count


def test_property_refusals_match_a_brute_force_oracle() -> None:
    rng = random.Random(1406)
    seen: set[str] = set()
    for _ in range(600):
        pre = "".join(rng.choice("ab") for _ in range(rng.randint(1, 10)))
        pairs = [
            ("".join(rng.choice("ab") for _ in range(rng.randint(1, 3))), "Z")
            for _ in range(rng.randint(1, 3))
        ]
        olds = [old for old, _ in pairs]
        # oracle: the first failing pair, in pair order, then overlap between chosen places
        expected = None
        if len(set(olds)) < len(olds):
            expected = "old_not_unique"
        else:
            places = []
            for old in olds:
                starts = [i for i in range(len(pre)) if pre.startswith(old, i)]
                if not starts:
                    expected = "old_not_found"
                    break
                if len(starts) > 1:
                    expected = "old_not_unique"
                    break
                places.append((starts[0], starts[0] + len(old)))
            if expected is None:
                places.sort()
                if any(a[1] > b[0] for a, b in zip(places, places[1:], strict=False)):
                    expected = "overlap"
        if expected is None:
            run(pre, pairs)  # must apply
            continue
        assert rule_of(pre, pairs) == expected, (pre, pairs)
        seen.add(expected)
    assert seen == {"old_not_unique", "old_not_found", "overlap"}


def test_property_any_refused_char_in_new_is_refused_and_unchanged_ones_are_not() -> None:
    import unicodedata

    rng = random.Random(7)
    refused = edit.REFUSED_CATEGORIES
    seen_refused = seen_ok = 0
    for _ in range(3000):
        cp = rng.choice([rng.randrange(0x20, 0x3000), rng.randrange(0xE000, 0x110000)])
        ch = chr(cp)
        expect = unicodedata.category(ch) in refused or cp in edit.INVISIBLE
        if expect:
            assert rule_of("a\n", [("a", "x" + ch)]) == "refused_char"
            # in an unchanged region it never matters
            assert run("p" + ch + "\nq\n", [("q", "r")]).post
            seen_refused += 1
        else:
            assert run("a\n", [("a", "x" + ch)]).post == ("x" + ch + "\n").encode()
            seen_ok += 1
    assert seen_refused > 100 and seen_ok > 100


def test_property_ascii_controls() -> None:
    for cp in range(0, 0x80):
        ch = chr(cp)
        if ch in "\n":
            continue
        if ch == "\r":
            assert rule_of("a\n", [("a", "x" + ch)]) == "line_ending"
        elif ch == "\t" or cp >= 0x20 and cp != 0x7F:
            assert run("a\n", [("a", "x" + ch)]).post
        else:
            assert rule_of("a\n", [("a", "x" + ch)]) == "refused_char"


def test_property_result_of_apply_never_changes_unspanned_bytes() -> None:
    rng = random.Random(99)
    for _ in range(100):
        pre = _random_text(rng, "\n")
        words = sorted({w for w in pre.split() if pre.count(w) == 1 and w.isalnum()})
        if not words:
            continue
        old = rng.choice(words)
        got = run(pre, [(old, "ZZ")])
        span = got.spans[0]
        assert got.post.decode()[: span.start] == pre[: span.start]
        assert got.post.decode()[span.start + 2 :] == pre[span.end :]


# --- purity ---------------------------------------------------------------------------------

PROCESS_IMPORTS = {"subprocess", "shlex", "pty", "pexpect", "multiprocessing", "ctypes", "difflib"}
IO_IMPORTS = {"shutil", "pathlib", "socket", "tempfile"}
EDIT_BANNED = PROCESS_IMPORTS | IO_IMPORTS | {"os", "gateway", "time", "random", "datetime", "io"}
PARSE_BANNED = PROCESS_IMPORTS | IO_IMPORTS
BANNED_NAMES = {"open", "system", "popen", "Popen", "run", "check_output", "git", "patch"}


def _imported(source: str) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    return imported


def _called(source: str) -> set[str]:
    return {
        n.func.id if isinstance(n.func, ast.Name) else getattr(n.func, "attr", "")
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Call)
    }


def test_edit_module_imports_no_process_or_io_machinery() -> None:
    source = (SRC / "edit.py").read_text(encoding="utf-8")
    assert not _imported(source) & EDIT_BANNED
    assert not _called(source) & BANNED_NAMES


def test_parse_module_imports_no_process_or_io_machinery() -> None:
    source = (SRC / "parse.py").read_text(encoding="utf-8")
    assert not _imported(source) & PARSE_BANNED


def test_purity_lint_detects_a_banned_import() -> None:
    source = "import subprocess\nfrom os import path\nimport a.b"
    assert _imported(source) == {"subprocess", "os", "a"}
    assert _imported("import shutil") & EDIT_BANNED == {"shutil"}
    assert _imported("from pathlib import Path") & PARSE_BANNED == {"pathlib"}
    assert not _imported("import re") & EDIT_BANNED
