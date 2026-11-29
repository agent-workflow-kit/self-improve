"""The bounded changed-line counter and unified hunks (issue #15).

``hunks.diff_spans`` is the single counter; these tests check it against a reference minimal diff
(quadratic, test-only), against an independent hunk applier, and on hostile shapes.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from fractions import Fraction

import pytest

from self_improve import edit, hunks
from self_improve.edit import EditLimits, InvalidEdit, Span
from tests import timing

HOME = "/home/someone"


def splice(pre: str, spans: Sequence[Span]) -> str:
    out, cursor = [], 0
    for s in spans:
        out += [pre[cursor : s.start], s.new]
        cursor = s.end
    out.append(pre[cursor:])
    return "".join(out)


def apply_hunks(pre: str, diff: hunks.Diff) -> str:
    """An independent unified-diff applier: checks context and removed lines against ``pre``."""
    lines = pre.splitlines(keepends=True)
    out: list[str] = []
    pos = 0
    for h in diff.hunks:
        start = h.old_start - 1 if h.old_count > 0 else h.old_start
        assert start >= pos, "hunks overlap or are out of order"
        out += lines[pos:start]
        pos = start
        for line in h.lines:
            if line.kind in (" ", "-"):
                assert lines[pos] == line.text, (lines[pos], line.text)
                pos += 1
            if line.kind in (" ", "+"):
                out.append(line.text)
        assert pos - start == h.old_count
    out += lines[pos:]
    return "".join(out)


def minimal_changed(a: Sequence[str], b: Sequence[str]) -> int:
    """len(a) + len(b) - 2 * LCS: the minimal added + removed line count."""
    prev = [0] * (len(b) + 1)
    for x in a:
        cur = [0]
        for j, y in enumerate(b):
            cur.append(prev[j] + 1 if x == y else max(prev[j + 1], cur[j]))
        prev = cur
    return len(a) + len(b) - 2 * prev[-1]


def spans_for(pre: str, pairs: list[tuple[str, str]]) -> list[Span]:
    out = []
    for old, new in pairs:
        start = pre.index(old)
        assert pre.count(old) == 1
        out.append(Span(start, start + len(old), new))
    return sorted(out, key=lambda s: s.start)


# --- the cap ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "ratio", "cap"),
    [
        (0, 0.3, 6),
        (1, 0.3, 6),
        (20, 0.3, 6),  # 0.3 * 20 is exactly 6
        (21, 0.3, 6),  # 6.3 floors to 6
        (23, 0.3, 6),
        (24, 0.3, 7),  # 7.2
        (100, 0.3, 30),
        (10, 0.3, 6),
        (7, 1.0, 7),
        (1000, 0.1, 100),
        (30, 0.1, 6),
        (70, 0.3, 21),  # float 0.3 * 70 is 21.000000000000004 or 20.999999999999996; exact is 21
        (10_000, 0.3, 3000),
    ],
)
def test_cap_is_max_of_six_and_exact_share(lines: int, ratio: float, cap: int) -> None:
    assert hunks.changed_line_cap(lines, ratio) == cap


def test_cap_is_exact_for_many_sizes() -> None:
    for n in range(0, 400):
        assert hunks.changed_line_cap(n, 0.3) == max(6, (Fraction(3, 10) * n).__floor__())


@pytest.mark.parametrize("bad", [0, 0.0, -0.1, 1.5, float("nan"), float("inf"), True, "0.3", None])
def test_cap_rejects_bad_ratio(bad: object) -> None:
    with pytest.raises(ValueError, match="ratio"):
        hunks.changed_line_cap(10, bad)  # type: ignore[arg-type]


def test_cap_rejects_negative_lines() -> None:
    with pytest.raises(ValueError):
        hunks.changed_line_cap(-1, 0.3)


# --- counts -----------------------------------------------------------------------------------


def test_single_line_replace_counts_two() -> None:
    pre = "a\nb\nc\n"
    diff = hunks.diff_spans(pre, spans_for(pre, [("b", "B")]))
    assert (diff.removed, diff.added, diff.changed_lines, diff.pre_lines) == (1, 1, 2, 3)
    assert diff.changed_ratio == pytest.approx(2 / 3)


def test_moved_line_counts_twice() -> None:
    pre = "a\nb\nc\nd\n"
    spans = spans_for(pre, [("a\n", ""), ("d\n", "d\na\n")])
    diff = hunks.diff_spans(pre, spans)
    assert diff.changed_lines == 2  # -a in one region, +a in the other; the d lines trim away
    assert apply_hunks(pre, diff) == splice(pre, spans)


def test_pure_insertion_and_deletion() -> None:
    pre = "a\nb\nc\n"
    ins = hunks.diff_spans(pre, spans_for(pre, [("b\n", "b\nx\ny\n")]))
    assert (ins.removed, ins.added) == (0, 2)
    dele = hunks.diff_spans(pre, spans_for(pre, [("b\n", "")]))
    assert (dele.removed, dele.added) == (1, 0)


def test_change_inside_a_line_widens_to_whole_lines() -> None:
    pre = "keep\nhello world\nkeep2\n"
    diff = hunks.diff_spans(pre, spans_for(pre, [("lo wo", "LO WO")]))
    assert (diff.removed, diff.added) == (1, 1)
    kinds = [(line.kind, line.text) for line in diff.hunks[0].lines]
    assert ("-", "hello world\n") in kinds and ("+", "helLO WOrld\n") in kinds


def test_common_leading_and_trailing_lines_are_trimmed() -> None:
    pre = "a\nb\nc\nd\ne\n"
    # one pair spanning lines b..d where only c really changes
    diff = hunks.diff_spans(pre, spans_for(pre, [("b\nc\nd", "b\nC\nd")]))
    assert (diff.removed, diff.added) == (1, 1)


def test_touching_pairs_on_the_same_line_share_one_region() -> None:
    pre = "one two three\nz\n"
    spans = spans_for(pre, [("one", "1"), ("three", "3")])
    diff = hunks.diff_spans(pre, spans)
    assert (diff.removed, diff.added) == (1, 1)
    assert len(diff.hunks) == 1
    assert apply_hunks(pre, diff) == splice(pre, spans)


def test_pairs_on_adjacent_lines_merge_into_one_region() -> None:
    pre = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\n"
    spans = spans_for(pre, [("c\n", "C\n"), ("d\n", "D\n")])
    diff = hunks.diff_spans(pre, spans)
    assert (diff.removed, diff.added) == (2, 2)
    assert len(diff.hunks) == 1
    assert [x.kind for x in diff.hunks[0].lines].count("-") == 2


def test_spans_that_abut_exactly_share_a_region() -> None:
    pre = "ab\ncd\n"
    spans = [Span(0, 1, "X"), Span(1, 2, "Y")]
    diff = hunks.diff_spans(pre, spans)
    assert (diff.removed, diff.added) == (1, 1)


def test_region_trim_can_remove_everything() -> None:
    pre = "a\nb\n"
    # not producible by apply_pairs, but the counter must not crash or invent changes
    diff = hunks.diff_spans(pre, [Span(0, 1, "a")])
    assert (diff.removed, diff.added, diff.hunks) == (0, 0, ())


# --- hunks ------------------------------------------------------------------------------------


def numbered(n: int) -> str:
    return "".join(f"line{i}\n" for i in range(1, n + 1))


def test_three_lines_of_context_and_header() -> None:
    pre = numbered(20)
    diff = hunks.diff_spans(pre, spans_for(pre, [("line10\n", "X\n")]))
    (h,) = diff.hunks
    assert (h.old_start, h.old_count, h.new_start, h.new_count) == (7, 7, 7, 7)
    assert h.header == "@@ -7,7 +7,7 @@"
    assert [x.kind for x in h.lines] == [" "] * 3 + ["-", "+"] + [" "] * 3


def test_context_is_clipped_at_the_file_edges() -> None:
    pre = numbered(5)
    diff = hunks.diff_spans(pre, spans_for(pre, [("line1\n", "X\n")]))
    (h,) = diff.hunks
    assert (h.old_start, h.old_count) == (1, 4)
    diff = hunks.diff_spans(pre, spans_for(pre, [("line5\n", "X\n")]))
    (h,) = diff.hunks
    assert (h.old_start, h.old_count) == (2, 4)


def test_hunks_merge_when_contexts_touch_and_split_when_they_do_not() -> None:
    pre = numbered(40)
    # zones at lines 10 and 17: 6 unchanged lines between them (11..16): contexts abut -> merge
    merged = hunks.diff_spans(pre, spans_for(pre, [("line10\n", "A\n"), ("line17\n", "B\n")]))
    assert len(merged.hunks) == 1
    # zones at 10 and 18: 7 lines between -> two hunks
    split = hunks.diff_spans(pre, spans_for(pre, [("line10\n", "A\n"), ("line18\n", "B\n")]))
    assert len(split.hunks) == 2
    for diff, pairs in (
        (merged, [("line10\n", "A\n"), ("line17\n", "B\n")]),
        (split, [("line10\n", "A\n"), ("line18\n", "B\n")]),
    ):
        assert apply_hunks(pre, diff) == splice(pre, spans_for(pre, pairs))


def test_header_for_pure_insert_and_delete_uses_the_preceding_line() -> None:
    pre = "a\n"
    ins = hunks.diff_spans(pre, [Span(0, 2, "a\nb\n")])  # a, then b added
    (h,) = ins.hunks
    assert h.header == "@@ -1 +1,2 @@"
    only = hunks.diff_spans("a\n", [Span(0, 2, "")])
    assert only.hunks[0].header == "@@ -1 +0,0 @@"
    empty_old = hunks.diff_spans("x\n", [Span(0, 2, "y\nz\n")])
    assert empty_old.hunks[0].header == "@@ -1 +1,2 @@"


def test_no_newline_at_end_of_file_marker() -> None:
    pre = "a\nb"
    diff = hunks.diff_spans(pre, [Span(2, 3, "c")])
    rendered = diff.hunks[0].render_lines()
    assert rendered == ["@@ -1,2 +1,2 @@", " a\n", "-b", "\\ No newline at end of file\n", "+c",
                        "\\ No newline at end of file\n"]  # fmt: skip
    assert diff.diff_lines == 6
    assert apply_hunks(pre, diff) == "a\nc"


def test_adding_the_final_newline() -> None:
    pre = "a\nb"
    diff = hunks.diff_spans(pre, [Span(2, 3, "b\n")])
    assert apply_hunks(pre, diff) == "a\nb\n"
    rendered = diff.hunks[0].render_lines()
    assert rendered[-1] == "+b\n" and rendered[-2] == "\\ No newline at end of file\n"


def test_crlf_lines_keep_their_endings() -> None:
    pre = "a\r\nb\r\nc\r\n"
    diff = hunks.diff_spans(pre, [Span(3, 4, "B")])
    assert (diff.removed, diff.added) == (1, 1)
    assert apply_hunks(pre, diff) == "a\r\nB\r\nc\r\n"
    assert diff.max_line_bytes == 3


def test_unicode_is_counted_in_bytes_not_characters() -> None:
    pre = "é" * 999 + "\n"  # 1998 bytes + LF = 1999
    assert hunks.diff_spans(pre, [Span(0, 1, "e")]).max_line_bytes == 1999
    wide = "é" * 1000 + "\n"  # 1001 characters, 2001 bytes
    assert hunks.diff_spans(wide, [Span(0, 1, "e")]).max_line_bytes == 2001


def test_hunk_line_limit_boundary() -> None:
    assert hunks.MAX_HUNK_LINE_BYTES == 2000
    for size, expect_over in ((1999, False), (2000, False), (2001, True)):
        body = "a" * (size - 1)  # the line as stored, ending included, is exactly ``size`` bytes
        pre = f"{body}\nz\n"
        diff = hunks.diff_spans(pre, [Span(len(body) + 1, len(body) + 2, "y")])  # z -> y
        assert diff.max_line_bytes == size
        assert (diff.max_line_bytes > hunks.MAX_HUNK_LINE_BYTES) is expect_over


def test_line_limit_applies_to_changed_and_context_lines() -> None:
    long = "a" * 2000 + "\n"  # 2001 bytes
    pre = f"{long}b\nc\n"
    ctx = hunks.diff_spans(pre, [Span(len(long), len(long) + 1, "B")])
    assert ctx.max_line_bytes == 2001
    pre = f"x\n{long}y\n"
    chg = hunks.diff_spans(pre, [Span(2, 2 + 2001, "short\n")])
    assert chg.max_line_bytes == 2001


def test_context_beyond_three_lines_is_not_measured() -> None:
    long = "a" * 5000 + "\n"
    pre = f"{long}1\n2\n3\n4\nEDIT\n"
    diff = hunks.diff_spans(pre, [Span(len(long) + 8, len(long) + 12, "X")])
    assert diff.max_line_bytes < 100


def test_diff_lines_counts_headers_body_and_markers() -> None:
    pre = numbered(20)
    diff = hunks.diff_spans(pre, spans_for(pre, [("line10\n", "X\n")]))
    assert diff.diff_lines == 1 + 8


def test_precheck_boundaries() -> None:
    lim = 5
    assert hunks.pairs_within_line_bounds([("a\n" * 5, "b\n" * 5)], lim)
    assert not hunks.pairs_within_line_bounds([("a\n" * 6, "b")], lim)
    assert not hunks.pairs_within_line_bounds([("a", "b\n" * 6)], lim)
    assert hunks.pairs_within_line_bounds([("a\n" * 5, "b\n" * 5)] * 1, lim)
    three_two = ("a\n" * 3, "b\n" * 2)
    assert hunks.pairs_within_line_bounds([three_two, three_two], lim)  # 10 = 2 * L
    assert not hunks.pairs_within_line_bounds([three_two, three_two, ("e", "")], lim)
    assert not hunks.pairs_within_line_bounds([("a\n" * 5, "b\n" * 5), ("c", "d")], lim)
    assert hunks.pairs_within_line_bounds([("a", "")], lim)  # an empty new has 0 lines
    with pytest.raises(ValueError):
        hunks.pairs_within_line_bounds([("a", "b")], 0)


def test_span_preconditions_are_enforced() -> None:
    pre = "abc\n"
    for bad in (
        [Span(2, 2, "x")],
        [Span(0, 99, "x")],
        [Span(-1, 1, "x")],
        [Span(2, 3, "x"), Span(0, 1, "y")],
        [Span(0, 2, "x"), Span(1, 3, "y")],
    ):
        with pytest.raises(ValueError):
            hunks.diff_spans(pre, bad)


# --- property tests against a reference minimal diff ------------------------------------------

LINE_POOL = ["a", "b", "c", "", "x y", "é", "dup"]


def _random_file(rng: random.Random, ending: str) -> str:
    n = rng.randint(1, 30)
    text = ending.join(rng.choice(LINE_POOL) + f"{i % 7}" for i in range(n))
    return text + rng.choice(["", ending])


def _random_pairs(rng: random.Random, pre: str, ending: str) -> list[Span]:
    # no cut inside a CRLF: the engine refuses results that split one
    allowed = [i for i in range(len(pre) + 1) if pre[i - 1 : i + 1] != "\r\n"]
    cuts = sorted(rng.sample(allowed, min(len(allowed), rng.choice([2, 4, 6, 8]))))
    spans = []
    for a, b in zip(cuts[0::2], cuts[1::2], strict=False):
        if a == b:
            continue
        new = rng.choice(["", "Q", "Q" + ending + "R", ending + "S" + ending, pre[a:b][::-1]])
        if new != pre[a:b]:
            spans.append(Span(a, b, new))
    return spans


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_property_count_and_hunks_against_reference_minimal_diff(ending: str) -> None:
    rng = random.Random(1500 + len(ending))
    checked = 0
    tight = 0  # cases where the count meets the bound: a counter that overcounts by one fails
    for _ in range(600):
        pre = _random_file(rng, ending)
        spans = _random_pairs(rng, pre, ending)
        if not spans:
            continue
        post = splice(pre, spans)
        try:  # the engine refuses a result with mixed or bare line endings before it counts
            consistent = edit.line_ending(post) == ending or "\n" not in post
        except edit.TargetRefused:
            consistent = False
        if not consistent:
            continue
        diff = hunks.diff_spans(pre, spans)
        a, b = pre.splitlines(keepends=True), post.splitlines(keepends=True)
        minimal = minimal_changed(a, b)
        # never below the minimal diff; never above the size of the line groups the spans touch
        bound = _region_bound(pre, spans)
        assert minimal <= diff.changed_lines <= bound, (pre, spans)
        tight += diff.changed_lines == bound
        # the hunks agree with the counts and rebuild the result exactly
        marks = [x.kind for h in diff.hunks for x in h.lines]
        assert marks.count("-") == diff.removed and marks.count("+") == diff.added
        assert apply_hunks(pre, diff) == post
        assert diff.pre_lines == len(a)
        checked += 1
    assert checked > 250
    assert tight > checked // 4


def _region_bound(pre: str, spans: list[Span]) -> int:
    """Pre lines of each group of consecutive touched lines, plus the same groups after the edit."""
    lines = pre.splitlines(keepends=True)
    bounds, pos = [], 0
    for line in lines:
        bounds.append((pos, pos + len(line)))
        pos += len(line)
    touched = [
        i for i, (lo, hi) in enumerate(bounds) if any(s.start < hi and s.end > lo for s in spans)
    ]
    groups: list[list[int]] = []
    for i in touched:
        if groups and groups[-1][-1] == i - 1:
            groups[-1].append(i)
        else:
            groups.append([i])
    total = 0
    for g in groups:
        lo, hi = bounds[g[0]][0], bounds[g[-1]][1]
        inside = [s for s in spans if lo <= s.start and s.end <= hi]
        post = splice_range(pre, lo, hi, inside)
        pre_count = len(g)
        last = post.splitlines(keepends=True)[-1:] or [""]
        if hi < len(pre) and last[0] and not last[0].endswith(("\n", "\r")):
            # the result lacks a final terminator: it joins the next line, which is taken in
            hi = bounds[g[-1] + 1][1]
            post = splice_range(pre, lo, hi, inside)
            pre_count += 1
        total += pre_count + len(post.splitlines(keepends=True))
    return total


def splice_range(pre: str, lo: int, hi: int, spans: list[Span]) -> str:
    out, cursor = [], lo
    for s in spans:
        out += [pre[cursor : s.start], s.new]
        cursor = s.end
    out.append(pre[cursor:hi])
    return "".join(out)


def test_property_hunks_rebuild_post_with_many_pairs_and_dups() -> None:
    rng = random.Random(77)
    for _ in range(200):
        pre = "".join(f"{rng.choice('abc')}\n" for _ in range(rng.randint(5, 60)))
        spans = _random_pairs(rng, pre, "\n")
        if not spans:
            continue
        assert apply_hunks(pre, hunks.diff_spans(pre, spans)) == splice(pre, spans)


# --- hostile shapes and performance ------------------------------------------------------------


def test_one_line_huge_file_is_refused_by_line_length_not_slow() -> None:
    pre = "x" * 200_000
    diff = hunks.diff_spans(pre, [Span(5, 6, "y")])
    assert diff.max_line_bytes == 200_000
    assert (diff.removed, diff.added) == (1, 1)


def test_many_tiny_hunks() -> None:
    n = 400
    pre = "".join(f"{i}\n" if i % 10 else "m\n" for i in range(1, 8 * n))
    # edits at every 10th line: gap 9 > 6 -> separate hunks
    spans = []
    pos = 0
    for line in pre.splitlines(keepends=True):
        if line == "m\n":
            spans.append(Span(pos, pos + 1, "M"))
        pos += len(line)
    diff = hunks.diff_spans(pre, spans)
    assert len(diff.hunks) == len(spans) > 100
    assert apply_hunks(pre, diff) == splice(pre, spans)


def test_repeated_lines_65535_stay_linear() -> None:
    def make(n: int) -> tuple[str, list[Span]]:
        body = "same\n" * n
        pre = f"head\n{body}tail\n"
        return pre, [Span(0, 4, "HEAD"), Span(len(pre) - 5, len(pre) - 1, "TAIL")]

    small_pre, small_spans = make(1023)
    big_pre, big_spans = make(65_535)
    # the count touches only the pair regions; a quadratic walk over 65535 lines would take
    # thousands of times longer than the 64x line growth allows for
    timing.assert_cpu_within_ratio(
        lambda: hunks.diff_spans(big_pre, big_spans),
        lambda: hunks.diff_spans(small_pre, small_spans),
        factor=64 * 4,
    )
    diff = hunks.diff_spans(big_pre, big_spans)
    assert (diff.removed, diff.added, diff.pre_lines) == (2, 2, 65_537)
    assert apply_hunks(big_pre, diff) == splice(big_pre, big_spans)


def test_file_with_65535_identical_lines_edited_through_the_engine() -> None:
    def run_n(n: int) -> edit.EditResult:
        pre = ("same\n" * n) + "marker\n" + ("same\n" * n)
        return edit.apply_pairs(
            pre.encode(),
            [("marker", "MARK")],
            name="notes.txt",
            limits=EditLimits(target_max_bytes=2_000_000),
            env={},
            home=HOME,
        )

    timing.assert_cpu_within_ratio(lambda: run_n(32_767), lambda: run_n(511), factor=64 * 4)
    got = run_n(32_767)
    assert got.changed_lines == 2 and len(got.hunks) == 1


def test_replace_of_a_repeated_line_block_stays_bounded() -> None:
    block = "dup\n" * 500
    pre = f"a\n{block}z\n"
    diff = hunks.diff_spans(pre, [Span(2, 2 + len(block), "dup\n" * 499)])
    # the whole block is one region; common leading lines trim, one removed line remains
    assert (diff.removed, diff.added) == (1, 0)
    assert apply_hunks(pre, diff) == a_post(pre, 2, len(block), "dup\n" * 499)


def a_post(pre: str, start: int, length: int, new: str) -> str:
    return pre[:start] + new + pre[start + length :]


# --- the engine integration ---------------------------------------------------------------------


def apply(pre: str, pairs: list[tuple[str, str]], **kw: object) -> edit.EditResult:
    limits = kw.pop("limits", EditLimits(max_pairs=100))
    return edit.apply_pairs(
        pre.encode(),
        pairs,
        name="notes.txt",
        limits=limits,  # type: ignore[arg-type]
        env={},
        home=HOME,
        **kw,  # type: ignore[arg-type]
    )


def rule(pre: str, pairs: list[tuple[str, str]], **kw: object) -> str:
    with pytest.raises(InvalidEdit) as info:
        apply(pre, pairs, **kw)
    return info.value.rule


def lines_file(n: int) -> str:
    return "".join(f"row {i}\n" for i in range(n))


def test_six_changed_lines_in_a_small_file_pass_and_seven_fail() -> None:
    pre = lines_file(10)
    ok = apply(pre, [(f"row {i}", f"R{i}") for i in range(3)])  # 3 replaced = 6 changed
    assert ok.changed_lines == 6 and ok.max_changed_lines == 6
    assert rule(pre, [("row 0\n", "R0\n"), ("row 1\n", "R1\n"), ("row 2\n", "R2\nX\n")]) == "ratio"
    just_over = [("row 0\n", ""), ("row 1\n", ""), ("row 2\n", ""), ("row 3\n", ""),
                 ("row 4\n", ""), ("row 5\n", ""), ("row 6\n", "")]  # fmt: skip
    assert rule(pre, just_over) == "ratio"  # 7 removed
    assert apply(pre, just_over[:6]).changed_lines == 6


def test_thirty_percent_boundary_on_a_larger_file() -> None:
    pre = lines_file(100)  # cap max(6, 30) = 30
    at = [(f"row {i}\n", "") for i in range(30)]
    got = apply(pre, at)
    assert got.changed_lines == 30 and got.max_changed_lines == 30
    assert got.changed_ratio == pytest.approx(0.30)
    assert rule(pre, [(f"row {i}\n", "") for i in range(31)]) == "ratio"
    over = [(f"row {i}\n", f"R{i}\n") for i in range(16)]  # 32 changed
    assert rule(pre, over) == "ratio"
    assert apply(pre, over[:15]).changed_lines == 30


def test_ratio_is_exact_for_float_ratios() -> None:
    pre = lines_file(70)  # 0.3 * 70 is not exactly 21.0 in floats
    got = apply(pre, [(f"row {i}\n", "") for i in range(21)])
    assert got.max_changed_lines == 21 and got.changed_lines == 21
    assert rule(pre, [(f"row {i}\n", "") for i in range(22)]) == "ratio"


def test_custom_ratio_raises_and_lowers_the_cap() -> None:
    pre = lines_file(100)
    tight = EditLimits(max_changed_ratio=0.10, max_pairs=40)
    assert apply(pre, [(f"row {i}\n", "") for i in range(10)], limits=tight).max_changed_lines == 10
    assert rule(pre, [(f"row {i}\n", "") for i in range(11)], limits=tight) == "ratio"


def test_single_line_file_and_no_newline_file_use_the_floor() -> None:
    got = apply("only", [("only", "ONLY")])
    assert (got.changed_lines, got.max_changed_lines, got.changed_ratio) == (2, 6, 2.0)
    got = apply("a\nb", [("b", "c")])
    assert got.changed_lines == 2


def test_warning_above_half_the_cap() -> None:
    pre = lines_file(100)  # cap 30; half = 15
    at_half = apply(pre, [(f"row {i}\n", "") for i in range(15)])
    assert "changed_share_above_half_cap" not in at_half.warnings
    above = apply(pre, [(f"row {i}\n", "") for i in range(16)])
    assert above.warnings == ("changed_share_above_half_cap",)
    small = lines_file(10)  # cap 6, half 3
    four = [(f"row {i}\n", "") for i in range(4)]
    assert apply(small, four).warnings == ("changed_share_above_half_cap",)
    assert apply(small, four[:3]).warnings == ()
    assert apply(small, [("row 0\n", "")]).warnings == ()
    # the cap is odd: 7 -> half 3.5, three changed lines is not above, four is
    odd = lines_file(24)
    assert apply(odd, [("row 0\n", ""), ("row 1\n", ""), ("row 2\n", "")]).warnings == ()
    assert apply(odd, [(f"row {i}\n", "") for i in range(4)]).warnings != ()


def test_ratio_not_checked_at_accept_but_counts_are_reported() -> None:
    pre = lines_file(10)
    pairs = [(f"row {i}\n", "") for i in range(8)]
    got = apply(pre, pairs, mode="accept")
    assert got.changed_lines == 8 and got.hunks


def test_precheck_diff_too_long_before_counting() -> None:
    pre = lines_file(50)
    lim = EditLimits(max_diff_lines=4)
    # a pair with 5 lines in old: over L
    five = [("row 0\nrow 1\nrow 2\nrow 3\nrow 4\n", "x\n")]
    assert rule(pre, five, limits=lim) == "diff_too_long"
    with pytest.raises(InvalidEdit, match="pairs hold"):
        apply(pre, five, limits=lim)
    # the sum over pairs: 3 pairs of 3 lines (9 > 8) while each is fine
    three = [(f"row {i}\nrow {i + 1}\nrow {i + 2}\n", "a\nb\nc\n") for i in (0, 10, 20)]
    assert rule(pre, three, limits=EditLimits(max_diff_lines=4, max_pairs=5)) == "diff_too_long"


def test_precheck_runs_even_when_the_count_would_pass_the_ratio() -> None:
    pre = lines_file(5000)  # cap 1500
    big = "".join(f"row {i}\n" for i in range(700))
    assert rule(pre, [(big, "")]) == "diff_too_long"  # 700 > 600, no counting needed


def test_rendered_diff_longer_than_max_lines_is_refused() -> None:
    pre = lines_file(100)
    lim = EditLimits(max_diff_lines=20, max_pairs=20)
    # 3 pairs, 2 changed lines each, far apart: 3 hunks of 1 + 6 + 2 = 9 lines  -> 27 > 20
    pairs = [("row 10\n", "A\n"), ("row 40\n", "B\n"), ("row 70\n", "C\n")]
    assert rule(pre, pairs, limits=lim) == "diff_too_long"
    assert apply(pre, pairs, limits=EditLimits(max_diff_lines=27)).diff_lines == 27
    assert rule(pre, pairs, limits=EditLimits(max_diff_lines=26)) == "diff_too_long"


def test_diff_length_is_also_checked_at_accept() -> None:
    pre = lines_file(100)
    pairs = [("row 10\n", "A\n"), ("row 40\n", "B\n"), ("row 70\n", "C\n")]
    assert rule(pre, pairs, limits=EditLimits(max_diff_lines=26), mode="accept") == "diff_too_long"
    assert apply(pre, pairs, limits=EditLimits(max_diff_lines=27), mode="accept")


def test_hunk_line_over_2000_bytes_is_refused_through_the_engine() -> None:
    ok_line = "q" * 1999  # + LF = 2000 bytes
    pre = f"{ok_line}\nb\nc\n"
    assert apply(pre, [("b", "B")]).hunks
    bad_line = "q" * 2000  # + LF = 2001 bytes, as context
    pre = f"{bad_line}\nb\nc\n"
    assert rule(pre, [("b", "B")]) == "diff_too_long"
    assert rule(pre, [("b", "B")], mode="accept") == "diff_too_long"
    far = f"{bad_line}\n" + "k\n" * 10 + "b\n"
    assert apply(far, [("b", "B")]).hunks  # the long line is out of the hunk
    assert rule(f"x\n{bad_line}\n", [(bad_line, "short")]) == "diff_too_long"  # changed line


def test_one_line_huge_target_is_refused() -> None:
    assert rule("w" * 10 + "Z" + "w" * 100_000, [("Z", "z")]) == "diff_too_long"


def test_crlf_and_no_final_newline_through_the_engine() -> None:
    got = apply("a\r\nb\r\nc", [("c", "d")])
    assert got.changed_lines == 2 and got.post == b"a\r\nb\r\nd"
    got = apply("a\r\nb\r\nc\r\n", [("b", "B")])
    assert got.changed_lines == 2
    assert apply_hunks("a\r\nb\r\nc\r\n", got.diff) == got.post.decode()


def test_engine_hunks_rebuild_post() -> None:
    pre = lines_file(60)
    got = apply(
        pre,
        [("row 3\n", "THREE\n"), ("row 4\n", "FOUR\n"), ("row 30\n", ""), ("row 50\n", "A\nB\n")],
    )
    assert apply_hunks(pre, got.diff) == got.post.decode()
    assert got.changed_lines == got.diff.changed_lines


def test_bom_and_eof_spans() -> None:
    pre = "\ufeffa\nb\n"
    got = apply(pre, [("a", "A")])
    assert got.post == "\ufeffA\nb\n".encode()
    assert got.changed_lines == 2
    got = apply("a\nb\n", [("b\n", "c\nd\n")])
    assert got.changed_lines == 3
    assert apply_hunks("a\nb\n", got.diff) == "a\nc\nd\n"


def test_empty_target_cannot_be_edited_but_has_one_line_floor() -> None:
    assert hunks.diff_spans("x", [Span(0, 1, "y")]).pre_lines == 1


def test_same_line_pairs_count_once_per_line() -> None:
    got = apply("a b c\nz\n", [("a", "1"), ("c", "3")])
    assert got.changed_lines == 2 and len(got.hunks) == 1


def test_edit_limits_validation() -> None:
    bad_kwargs = [
        {"max_changed_ratio": 0},
        {"max_changed_ratio": 1.1},
        {"max_changed_ratio": True},
        {"max_changed_ratio": float("nan")},
        {"max_diff_lines": 0},
        {"max_diff_lines": True},
    ]
    for kw in bad_kwargs:
        with pytest.raises(ValueError):
            EditLimits(**kw)  # type: ignore[arg-type]


def test_new_text_without_a_terminator_joins_the_next_line() -> None:
    pre = "a\nb\nc\n"
    diff = hunks.diff_spans(pre, [Span(0, 2, "X")])  # "Xb\nc\n"
    assert (diff.removed, diff.added) == (2, 1)
    assert apply_hunks(pre, diff) == "Xb\nc\n"
    # and the same through the engine, where the lines merge and the count follows
    got = apply(pre, [("a\n", "X")])
    assert got.post == b"Xb\nc\n" and got.changed_lines == 3


def test_diff_spans_refuses_a_bare_cr() -> None:
    with pytest.raises(ValueError, match="bare CR"):
        hunks.diff_spans("a\rb\n", [Span(2, 3, "z")])  # bare CR in pre
    with pytest.raises(ValueError, match="bare CR"):
        hunks.diff_spans("a\nb\n", [Span(0, 1, "x\ry")])  # bare CR in new
    with pytest.raises(ValueError, match="bare CR"):
        hunks.diff_spans("a\nb\n", [Span(0, 1, "x\r")])  # trailing CR in new
    got = hunks.diff_spans("a\r\nb\r\n", [Span(0, 1, "x\r\ny")])  # CRLF is not a bare CR
    assert apply_hunks("a\r\nb\r\n", got) == "x\r\ny\r\nb\r\n"


def test_accept_mode_still_runs_the_precheck() -> None:
    pre = lines_file(50)
    five = [("row 0\nrow 1\nrow 2\nrow 3\nrow 4\n", "x\n")]
    assert rule(pre, five, limits=EditLimits(max_diff_lines=4), mode="accept") == "diff_too_long"


def test_merge_chain_of_unterminated_news_is_linear() -> None:
    def make(n: int) -> tuple[str, list[Span]]:
        # every "a\n" becomes an unterminated "X": each region takes the next line in and merges
        return "a\nb\n" * n, [Span(4 * i, 4 * i + 2, "X") for i in range(n)]

    small, big = make(250), make(4000)
    timing.assert_cpu_within_ratio(
        lambda: hunks.diff_spans(*big), lambda: hunks.diff_spans(*small), factor=16 * 4
    )
    diff = hunks.diff_spans(*big)
    assert apply_hunks(big[0], diff) == splice(*big)


@pytest.mark.parametrize("ratio", [10**400, -(10**400), 2, 0, float("inf"), float("-inf"), 1e999])
def test_cap_and_limits_reject_huge_or_infinite_ratio_with_value_error(ratio: float) -> None:
    with pytest.raises(ValueError, match="ratio"):
        hunks.changed_line_cap(70, ratio)
    with pytest.raises(ValueError, match="ratio"):
        EditLimits(max_changed_ratio=ratio)


def test_cap_accepts_the_int_one() -> None:
    assert hunks.changed_line_cap(70, 1) == 70
