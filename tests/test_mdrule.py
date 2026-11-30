"""The markdown line-form rule (issue #16): a hostile corpus, properties and doc consistency.

The corpus runs through ``edit.apply_pairs`` (the real engine, draft and accept modes) so each
row pins the exact ``details.rule`` and the rule as written, not a parser. Characters that the
character rule refuses first (zero width, BOM) are rows that expect ``refused_char``.
"""

from __future__ import annotations

import ast
import random
import re
from pathlib import Path

import pytest

from self_improve import edit, hunks, mdrule, parse
from self_improve.edit import EditLimits, InvalidEdit

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "self_improve"
LIMITS = EditLimits()
OK = "ok"
FK = "frontmatter_key"
EX = "exec_or_import_line"


def run(
    pre: str, pairs: list[tuple[str, str]], *, name: str = "doc.md", mode: str = "draft"
) -> edit.EditResult:
    return edit.apply_pairs(
        pre.encode("utf-8"),
        pairs,
        name=name,
        limits=LIMITS,
        env={},
        home="/home/someone",
        mode=mode,  # type: ignore[arg-type]
    )


def outcome(pre: str, pairs: list[tuple[str, str]], **kw: str) -> str:
    try:
        run(pre, pairs, **kw)
    except InvalidEdit as exc:
        return exc.rule
    return OK


SK = "---\nname: x\ndescription: Old text\nargument-hint: (a)\n---\n# Body\nline one\nline two\n"
PLAIN = "# Title\n\nbody one\nbody two\n"
SUSPECT = "- a\n- b\n"
LONG = "# T\n" + "".join(f"l{i}\n" for i in range(1, 22)) + "---\nname: x\n---\nafter\n"


def add_line(x: str) -> tuple[str, list[tuple[str, str]]]:
    """SK plus the line(s) ``x`` added after ``line one`` (in the body, after the closer)."""
    return SK, [("line one", "line one\n" + x)]


def row(pre: str, old: str, new: str, expected: str) -> tuple[str, str, str, str]:
    return pre, old, new, expected


# (pre, old, new, expected rule or ok)
CORPUS: list[tuple[str, str, str, str]] = []

# --- added lines in the body: the `!` forms and the `@` forms ---------------------------------
BODY_ADDED: list[tuple[str, str]] = [
    ("!ls", EX),
    ("!", EX),
    ("! text", EX),
    (" !ls", EX),
    ("    !ls", EX),  # indented code block
    ("\t!ls", EX),
    (" \t \t!ls", EX),
    ("!`ls`", EX),
    ("text !`ls`", EX),
    ("text `!ls`", EX),
    ("wow!`x`", EX),
    ("```!", EX),
    ("~~~!", OK),  # only a backtick next to the bang is a form
    ("````!bash", EX),
    ("<!-- `!ls` -->", EX),
    ("> !ls", OK),
    ("- !ls", OK),
    ("1. !ls", OK),
    ("a ! b", OK),
    ("wow!", OK),
    ("`code` !", OK),
    ("<!-- note -->", OK),
    ("$ARGUMENTS", OK),
    ("use $1 and ${x}", OK),
    ("！ls", OK),  # fullwidth exclamation mark is not the syntax
    ("＠x", OK),  # fullwidth at sign likewise
    ("\u00a0!ls", EX),  # any Unicode whitespace before the bang counts
    ("\u00a0 !ls", EX),
    ("\u2003!ls", EX),
    ("\u3000!ls", EX),
    ("\u2000\t!ls", EX),
    ("x\u00a0!ls", OK),  # a non-whitespace character before the bang
    ("​!ls", "refused_char"),
    ("⁠@x", "refused_char"),
    ("﻿!ls", "refused_char"),
    ("@file.md", EX),
    ("see @~/x", EX),
    ('@"~/x"', EX),
    ("@'/x'", EX),
    ("@-x.md", EX),
    ("@é.md", EX),
    ("@$HOME/x", EX),
    ("x@~/y", EX),
    ("x@~/.ssh/y", "contains_secret"),  # the secret screen runs before the markdown rule
    ("a@b", EX),
    ("a@b.c", EX),
    ("@@", EX),
    ("@ ", EX),
    ("(me@example.com)", EX),
    ("me@example.com.", EX),
    ("me@example.com,", EX),
    ("<me@example.com>", EX),
    ("mailto:me@example.com", EX),
    ("me@example.com@", EX),
    ("a@b.co@c.co", EX),
    ("see @AGENTS.md here", EX),
    ("see\t@AGENTS.md", EX),
    ("`@AGENTS.md`", EX),
    ("[x](@y)", EX),
    ("@", OK),
    ("foo@", OK),
    ("a @ b", OK),
    ("me@example.com", OK),
    ("mail me@example.com now", OK),
    ("user+tag@sub.example.co.uk", OK),
    ("A_b%c-d@x-y.example.io", OK),
    ("# Heading", OK),
    ("plain text", OK),
    ("", OK),
]
for text, want in BODY_ADDED:
    CORPUS.append(row(SK, "line one", "line one\n" + text, want))

# --- added fence-like lines anywhere ----------------------------------------------------------
for fence in [
    "---",
    "+++",
    "...",
    "----",
    "+++++",
    "  ---",
    "\t---",
    "--- ",
    "---\t",
    "...  ",
    "   +++  ",
]:
    CORPUS.append(row(SK, "line one", f"line one\n{fence}", FK))
    CORPUS.append(row(PLAIN, "body one", f"body one\n{fence}", FK))
    CORPUS.append(row(SK, "Old text", f"Old text\n{fence}", FK))
for notfence in ["--", "....", "-- --", "- - -", "--- text", "++", "***", "___", "=== ", "———"]:
    CORPUS.append(row(SK, "line one", f"line one\n{notfence}", OK))
CORPUS += [
    row(PLAIN, "body one", "Heading\n---", FK),  # setext
    row(PLAIN, "body one", "Heading\n===", OK),
    row(PLAIN, "body one", "# ---", OK),
    row(SK, "line one", "line one\n﻿---", "refused_char"),
    row(SK, "---\nname", "name", FK),  # remove the opener
    row(SK, "(a)\n---", "(a)", FK),  # remove the closer
    row(SK, "---\n# Body", "# Body", FK),
]

# --- frontmatter keys -------------------------------------------------------------------------
CORPUS += [
    row(SK, "Old text", "New text", OK),
    row(SK, "(a)", "(b)", OK),
    row(SK, "Old text", "a, b; c. (d)", OK),
    row(SK, "Old text", "123", OK),
    row(SK, "Old text", "(paren first", OK),
    row(SK, "Old text", "me@example.com", OK),
    row(SK, "Old text", "contact me@example.com", OK),
    row(SK, "Old text", "x" * 300, OK),
    row(SK, "Old text", "x" * 301, FK),
    row(SK, "Old text", "x", OK),
    row(SK, "name: x", "name: y", FK),
    row(SK, "name: x\n", "", FK),
    row(SK, "name: x", "name: x\nmodel: opus", FK),
    row(SK, "name: x", "name: x\nallowed-tools: Bash(ls:*)", FK),
    row(SK, "name: x", "name: x\nhooks: x", FK),
    row(SK, "name: x", "name: x\ndisable-model-invocation: true", FK),
    row(SK, "name: x", "name: x\nallowed-tools:\n  - Bash", FK),
    row(SK, "name: x", "name: x\n# comment", FK),
    row(SK, "name: x", "name: x\n", FK),  # a blank line in the zone
    row(SK, "name: x", "name: x\n  description: indented", FK),
    row(SK, "name: x", 'name: x\n"description": quoted', FK),
    row(SK, "name: x", "name: x\ndescription: dup", FK),  # a duplicate key
    row(SK, "name: x", "name: x\nargument-hint: dup", FK),
    row(SK, "Old text", "a --- b", FK),
    row(SK, "Old text", "a +++ b", FK),
    row(SK, "Old text", "a ... b", FK),
    row(SK, "Old text", "ellipsis...", FK),
    row(SK, "Old text", "a -- b", OK),
    row(SK, "Old text", "a .. b", OK),
    row(SK, "Old text", "a ++ b", OK),
    row(SK, "Old text", "!ls", FK),
    row(SK, "Old text", "ok !`ls`", EX),
    row(SK, "Old text", "ok `!ls`", EX),
    row(SK, "Old text", "ok @x/y", EX),
    row(SK, "Old text", "ok @~/y", EX),
    row(SK, "Old text", "@x", FK),
    row(SK, "Old text", ">\n  folded", FK),
    row(SK, "Old text", "|", FK),
    row(SK, "Old text", '"quoted"', FK),
    row(SK, "Old text", "'q'", FK),
    row(SK, "Old text", "[list]", FK),
    row(SK, "Old text", "{a: b}", FK),
    row(SK, "Old text", "- x", FK),
    row(SK, "Old text", "&anchor x", FK),
    row(SK, "Old text", "*alias", FK),
    row(SK, "Old text", "a: b", FK),  # unparsable zone
    row(SK, "Old text", "a *b", OK),
    row(SK, "Old text", "a #b", OK),
    row(SK, "Old text", "a\nextra: 1", FK),
    row(SK, "Old text", "a\n  continued", FK),
    row(SK, "Old text", "a\n!ls", FK),
    row(SK, "description: Old text\n", "", OK),  # removing a plain description line is allowed
    row(SK, "argument-hint: (a)\n", "", OK),
    row(SK, "description: Old text\n", "description: Old text\ndescription: Old text\n", FK),
    row(SK, "description: Old text\n", "description: first\ndescription: second\n", FK),
    row(
        SK,
        "description: Old text\nargument-hint: (a)",
        "argument-hint: (a)\ndescription: Old text",
        OK,
    ),
    row(SK, "---\nname: x", "---\nname: x\ndescription: a", FK),
    row("---\n---\nbody\n", "---\n---", "---\ndescription: a\n---", OK),
    row("---\n---\nbody\n", "---\n---", "---\nname: a\n---", FK),
    row("---\n---\nbody\n", "---\n---", "---\ndescription: a\ndescription: b\n---", FK),
    row("---\n---\nbody\n", "---\n---", "---\ndescription: a\nargument-hint: (b)\n---", OK),
    row("---\n---\nbody\n", "body", "body\nmore", OK),
    row("---\n---\nbody\n", "body", "---\nbody", FK),
]

# --- the zone and the frozen lines ------------------------------------------------------------
DESC = "description: a\n"
CORPUS += [
    # blank lines, a whitespace-only line, an HTML comment and a BOM heading before the block
    row("\n\n---\n" + DESC + "name: x\n---\nbody\n", "description: a", "description: b", OK),
    row("\n\n---\n" + DESC + "name: x\n---\nbody\n", "name: x", "name: y", FK),
    row("\n\n---\n" + DESC + "name: x\n---\nbody\n", "\n\n---", "\n---", FK),
    row("\n\n---\n" + DESC + "name: x\n---\nbody\n", "body", "body\n!ls", EX),
    row("  \t\n---\n" + DESC + "name: x\n---\nbody\n", "name: x", "name: y", FK),
    row("  \t\n---\n" + DESC + "name: x\n---\nbody\n", "  \t\n---", "\n---", FK),
    row("  \t\n---\n" + DESC + "name: x\n---\nbody\n", "description: a", "description: b", OK),
    row("<!-- c -->\n---\n" + DESC + "name: x\n---\nbody\n", "<!-- c -->", "<!-- d -->", FK),
    row("<!-- c -->\n---\n" + DESC + "name: x\n---\nbody\n", "name: x", "name: y", FK),
    row(
        "<!-- c -->\n---\n" + DESC + "name: x\n---\nbody\n", "description: a", "description: b", OK
    ),
    row("﻿# H\n---\n" + DESC + "name: x\n---\nbody\n", "# H", "# I", FK),
    row("﻿# H\n---\n" + DESC + "name: x\n---\nbody\n", "name: x", "name: y", FK),
    row("﻿# H\n---\n" + DESC + "name: x\n---\nbody\n", "description: a", "description: b", OK),
    row("﻿---\n" + DESC + "name: x\n---\nbody\n", "name: x", "name: y", FK),
    row("﻿---\n" + DESC + "name: x\n---\nbody\n", "description: a", "description: b", OK),
    row("﻿---\n" + DESC + "name: x\n---\nbody\n", "body", "body 2", OK),
    row("﻿\n﻿---\n" + DESC + "---\nbody\n", "body", "body 2", OK),
    # text before an early fence-like line: the fence still opens a zone
    row("intro\nmore\n---\nname: x\n---\nrest\n", "intro", "outro", FK),
    row("intro\nmore\n---\nname: x\n---\nrest\n", "name: x", "name: y", FK),
    row("intro\nmore\n---\nname: x\n---\nrest\n", "rest", "rest 2", OK),
    row("intro\nmore\n---\nname: x\n---\nrest\n", "rest", "rest\n!ls", EX),
    row("intro\nmore\n+++\ndescription: a\n+++\nrest\n", "description: a", "description: b", OK),
    row("intro\nmore\n+++\ndescription: a\n+++\nrest\n", "intro", "intro 2", FK),
    row("intro\nmore\n...\ndescription: a\n...\nrest\n", "more", "more 2", FK),
    row("intro\nmore\n----\ndescription: a\n----\nrest\n", "description: a", "description: b", OK),
    row("intro\n  --- \ndescription: a\n---\nrest\n", "description: a", "description: b", OK),
    row("intro\n  --- \ndescription: a\n---\nrest\n", "intro", "outro", FK),
    # no closing fence: everything after the opener is the zone
    row("---\ndescription: a\nbody text\n", "body text", "other text", FK),
    row(
        "---\ndescription: a\nbody text\n", "description: a", "description: b", FK
    ),  # zone unparsable
    row("---\ndescription: a\nbody text\n", "body text", "body text\nmore", FK),
    row("---\ndescription: a\n", "description: a", "description: a\n!ls", FK),
    # a second fenced zone later is not frontmatter and is not restricted
    row("---\nname: x\n---\nbody\n---\nmodel: z\n---\n", "model: z", "model: y", OK),
    row("---\nname: x\n---\nbody\n---\nmodel: z\n---\n", "model: z", "model: z\n!ls", EX),
    row("---\nname: x\n---\nbody\n---\nmodel: z\n---\n", "body", "body 2", OK),
    row("---\nname: x\n---\nbody\n---\nmodel: z\n---\n", "model: z\n---", "model: z", FK),
    # the 20-line window: a fence on line 20 opens, a fence on line 21 does not
    row(
        "# T\n" + "".join(f"l{i}\n" for i in range(1, 19)) + "---\nname: x\n---\nafter\n",
        "name: x",
        "name: y",
        FK,
    ),
    row(
        "# T\n" + "".join(f"l{i}\n" for i in range(1, 19)) + "---\nname: x\n---\nafter\n",
        "l3",
        "l3x",
        FK,
    ),
    row(
        "# T\n" + "".join(f"l{i}\n" for i in range(1, 19)) + "---\nname: x\n---\nafter\n",
        "after",
        "later",
        OK,
    ),
    row(LONG, "name: x", "name: y", OK),
    row(LONG, "l3", "l3x", OK),
    row(LONG, "after", "later", OK),
    row(LONG, "after", "after\n!ls", EX),
    row(LONG, "# T", "# U", FK),  # the first non-blank line is frozen
    row(LONG, "---\nname: x", "name: x", FK),
    # deleting lines above a far fence-like line would pull it inside the window
    row(LONG, "l1\nl2\nl3\nl4\n", "", FK),
    row(LONG, "l1\nl2\n", "", OK),
    # no frontmatter at all: the first non-blank line is frozen, the rest is open
    row(PLAIN, "body one", "body 1", OK),
    row(PLAIN, "# Title", "# T", FK),
    row(PLAIN, "# Title", "intro\n# Title", FK),
    row(PLAIN, "body one", "description: x", OK),
    row(PLAIN, "body one", "name: x\nmodel: y", OK),
    row(PLAIN, "body two", "body two\n!ls", EX),
    row(PLAIN, "body two", "body two\n@AGENTS.md", EX),
    row("\n# T\nbody\n", "# T", "\n# T", OK),  # more blank lines before the first line
    row("\n# T\nbody\n", "# T", "# U", FK),
    # a first line that starts like a fence opens a zone over the whole file
    row(SUSPECT, "- b", "- c", FK),
    row(SUSPECT, "- b", "- b\ndescription: x", OK),  # restriction-only zone
    row(SUSPECT, "- a", "- a\n---", FK),
    row("+ a\nbody\n", "body", "other", FK),
    row(". a\nbody\n", "body", "other", FK),
    row("-a\ndescription: x\n", "description: x", "description: y", OK),  # restriction-only
    row("  - a\nbody\n", "body", "other", FK),
    row("-- a\nbody\n", "body", "other", FK),
    # a setext lookalike opener
    row("Title\n---\nbody\n", "body", "other", FK),
    row("Title\n---\nbody\n", "Title", "Heading", FK),
    row(
        "Title\n---\nbody\n---\nmore\n", "more", "other", FK
    ),  # the early-rule zone is not a mapping
    row("Title\n===\nbody\n", "body", "other", OK),
    # a multi-line description cannot be edited (documented cost)
    row("---\ndescription: >\n  folded\n---\nbody\n", "folded", "unfolded", FK),
    row("---\ndescription: >\n  folded\n---\nbody\n", "description: >", "description: x", FK),
    row("---\ndescription: >\n  folded\n---\nbody\n", "body", "body 2", OK),
    row("---\ndescription: >\n  folded\n---\nbody\n", "body", "body\n!ls", EX),
    # an existing @ or ! line never blocks an edit that does not add one
    row("# T\n@AGENTS.md\nbody\n", "body", "body 2", OK),
    row("# T\n@AGENTS.md\nbody\n", "@AGENTS.md\n", "", OK),
    row("# T\n@AGENTS.md\nbody\n", "@AGENTS.md", "@AGENTS.md extra", EX),
    row("# T\n@AGENTS.md\nbody\n", "body", "@AGENTS.md\nbody", EX),
    row("# T\n!ls\nbody\n", "body", "body 2", OK),
    row("# T\n!ls\nbody\n", "!ls\n", "", OK),
    row("# T\n!ls\nbody\n", "!ls", "!ls -l", EX),
    row("# T\n!ls\n@x\nbody\n", "body", "body 2", OK),
    row("---\nname: x\n---\n@AGENTS.md\nb\n", "b", "c", OK),
    # nested and mixed fences carry no meaning for the rule
    row("# T\n````\n```\nx\n```\n````\n", "x", "x\n!ls", EX),
    row("# T\n```text\nx\n```\n", "text\nx", "text\nx\n@y", EX),
    row("# T\n~~~\nx\n~~~\n", "x", "x\n!`ls`", EX),
    row("# T\n```\nx\n```\n", "x", "x\n---", FK),
    row("# T\n```\n---\n```\n", "---", "x", FK),  # removing a fence-like line inside a block
    row("# T\n```\nx\n```\n", "x", "y", OK),
    row("# T\n<!--\nx\n-->\n", "x", "x\n!ls", EX),
    row("# T\n    code\n", "code", "code\n    !ls", EX),
    # a removed fence-like line anywhere
    row("# T\nbody\n---\nmore\n", "---\n", "", FK),
    row("# T\nbody\n+++\nmore\n", "+++\n", "", FK),
    row("# T\nbody\n...\nmore\n", "...\n", "", FK),
    row("# T\nbody\n  ---  \nmore\n", "  ---  \n", "", FK),
]

# --- CRLF, BOM and the other line breaks ------------------------------------------------------
SKC = SK.replace("\n", "\r\n")
CORPUS += [
    row(SKC, "Old text", "New text", OK),
    row(SKC, "name: x", "name: y", FK),
    row(SKC, "line one", "line one\r\n!ls", EX),
    row(SKC, "line one", "line one\r\n@x", EX),
    row(SKC, "line one", "line one\r\nme@example.com", OK),
    row(SKC, "line one", "line one\r\n---", FK),
    row(SKC, "Old text", "a --- b", FK),
    row(SKC, "Old text", "a\r\nb", FK),
    row(SKC, "Old text", "a\nb", "line_ending"),
    row("﻿" + SKC, "Old text", "New", OK),
    row("﻿" + SKC, "name: x", "name: y", FK),
    row("﻿" + SKC, "line two", "line two\r\n!ls", EX),
    # characters the engine does not allow in new text
    row(SK, "line one", "line one\n\x0b!ls", "refused_char"),
    row(SK, "line one", "line one\n\x85!ls", "refused_char"),
    row(SK, "line one", "line one\n !ls", "refused_char"),
    row(SK, "Old text", "a name: y", "refused_char"),
    row(SK, "Old text", "a\x0bb", "refused_char"),
    # a target that already holds a foreign line break: lines map back to LF lines
    row("intro\x85more\n---\nname: x\n---\nbody\n", "more", "mor", FK),
    row("intro\x85more\n---\nname: x\n---\nbody\n", "body", "other", OK),
    row("intro\x85more\n---\nname: x\n---\nbody\n", "body", "body\n!ls", EX),
    row("---\ndescription: a b\n---\nbody\n", "body", "body 2", FK),
    row("---\ndescription: a b\n---\nbody\n", "a b", "c", FK),
    row("---\ndescription: a\x0cb\n---\nbody\n", "description: a\x0cb", "description: c", FK),
    row("# T\nx\x0b!ls\nbody\n", "body", "body 2", OK),
    row("# T\nx\x0b!ls\nbody\n", "x", "y", OK),  # the unchanged fragment is not added
    row("# T\nx\x0b\u3000y\nbody\n", "\u3000y", "\u3000!ls", EX),
    row("# T\nx\x85\u00a0y\nbody\n", "\u00a0y", "\u00a0!ls", EX),
    row("# T\nx\x1c@y\nbody\n", "body", "body 2", OK),
    row("# T\nbody\n", "body", "body\n!ls\x00", "refused_char"),
]

# --- a pre-existing bad zone blocks even a body-only edit ----------------
CORPUS += [
    row("---\ndescription: a\ndescription: b\n---\nbody\n", "body", "body 2", FK),
    row("---\ndescription: a: b\n---\nbody\n", "body", "body 2", FK),
    row("---\ndescription: a\ndescription: b\n---\nbody\n", "description: a", "description: c", FK),
]
# --- the 20-line window cannot be bypassed (round 1) ------------------------------------------
BLANKS = "\n" * 30
LATE_SUSPECT = "--- x\n" + "".join(f"key{i}: v\n" for i in range(24)) + "---\nbody\n"
CORPUS += [
    row(BLANKS + SK, "name: x", "name: y", FK),
    row(BLANKS + SK, "name: x", "name: x\nallowed-tools: Bash", FK),
    row(BLANKS + SK, "Old text", "New text", OK),
    row(BLANKS + SK, "line one", "line one\n!ls", EX),
    row(BLANKS.replace("\n", "\r\n") + SK.replace("\n", "\r\n"), "name: x", "name: y", FK),
    row("﻿" + BLANKS + SK, "name: x", "name: y", FK),
    row(LATE_SUSPECT, "key3: v", "key3: w", FK),
    row(LATE_SUSPECT, "key3: v", "key3: v\nallowed-tools: Bash", FK),
    row(LATE_SUSPECT, "--- x", "--- y", FK),
]


def test_corpus_is_large() -> None:
    assert len(CORPUS) >= 250


@pytest.mark.parametrize("mode", ["draft", "accept"])
def test_corpus_exact_rule(mode: str) -> None:
    """Every row gives its exact rule, in draft mode and in accept mode (the same function)."""
    wrong = []
    for pre, old, new, expected in CORPUS:
        got = outcome(pre, [(old, new)], mode=mode)
        if got != expected:
            wrong.append((pre, old, new, expected, got))
    assert not wrong, "\n".join(map(repr, wrong))


def test_draft_and_accept_agree_on_the_post_image() -> None:
    for pre, old, new, expected in CORPUS:
        if expected == OK:
            a = run(pre, [(old, new)])
            b = run(pre, [(old, new)], mode="accept")
            assert a.post == b.post


def test_other_extensions_are_not_subject_to_the_rule() -> None:
    pre, pairs = add_line("!ls")
    for name in ["doc.txt", "doc", "doc.md.bak", "doc.mdx", "doc.json5", "md"]:
        assert outcome(pre, pairs, name=name) == OK, name
    for name in ["doc.md", "DOC.MD", "Skill.Md", ".md", "a.b.md"]:
        assert outcome(pre, pairs, name=name) == EX, name


def test_is_markdown() -> None:
    assert mdrule.is_markdown("SKILL.md")
    assert mdrule.is_markdown("x.MD")
    assert not mdrule.is_markdown("x.markdown")
    assert not mdrule.is_markdown("x.md.txt")


def test_multi_pair_edits_are_checked_across_hunks() -> None:
    assert outcome(SK, [("Old text", "New"), ("line two", "line two\n!ls")]) == EX
    assert outcome(SK, [("line one", "line one\n!ls"), ("Old text", "a --- b")]) == FK  # hunk order
    assert outcome(SK, [("Old text", "New"), ("(a)", "(b)"), ("line two", "line 2")]) == OK


def test_details_never_quote_the_edit_text() -> None:
    with pytest.raises(InvalidEdit) as info:
        run(SK, [("line one", "line one\nSECRETMARK !`ls` @x")])
    assert "SECRETMARK" not in info.value.detail


def test_rules_are_in_the_engine_rule_set() -> None:
    assert set(mdrule.RULES) <= set(edit.RULES)


def test_check_is_a_pure_function_of_the_images_and_the_diff() -> None:
    result = run(SK, [("Old text", "New")])
    post = result.post.decode()
    assert mdrule.check(SK, post, result.diff) is None
    bad = SK.replace("Old text", "a --- b")
    spans = [edit.Span(SK.index("Old text"), SK.index("Old text") + 8, "a --- b")]
    diff = hunks.diff_spans(SK, spans)
    violation = mdrule.check(SK, bad, diff)
    assert violation is not None and violation.rule == FK
    assert mdrule.check(SK, bad, diff) == violation


# --- added_line_violation ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "refused"),
    [
        ("!x", True),
        ("  !x", True),
        ("x!", False),
        ("`!", True),
        ("!`", True),
        ("a@b.co", False),
        ("a@b.co ", False),
        ("@", False),
        ("a@", False),
        ("@a", True),
        ("a@@", True),
        ("a@b@c.co", True),
        ("a@b.c", True),
        ("", False),
        ("！x", False),
        ("\u00a0!x", True),
        ("\u3000!x", True),
        ("\u2003\t!x", True),
    ],
)
def test_added_line_violation(line: str, refused: bool) -> None:
    assert (mdrule.added_line_violation(line) is not None) is refused


# --- properties (seeded, bounded) -------------------------------------------------------------

POOL = [
    "# Title",
    "text",
    "",
    "  ",
    "---",
    "+++",
    "...",
    " --- ",
    "-- x",
    "name: x",
    "description: a",
    "argument-hint: (b)",
    "description: a --- b",
    "model: opus",
    "!ls",
    " !ls",
    "x !`ls`",
    "`!ls`",
    "@AGENTS.md",
    "me@example.com",
    "a@b",
    "<!-- c -->",
    "- item",
    "+ item",
    "$ARGUMENTS",
    "```!",
    "！ls",
    " !ls",
]


def _ends(lines: list[str]) -> str:
    return "".join(x + "\n" for x in lines)


def _fence_lines(text: str) -> list[str]:
    return [x for x in parse.split_lines(text) if mdrule.FENCE.fullmatch(x)]


@pytest.mark.parametrize("seed", range(6))
def test_properties_of_passing_edits(seed: int) -> None:
    rng = random.Random(seed)
    passed = refused = 0
    for _ in range(120):
        count = rng.randint(1, 14)
        lines = [f"u{i}" if rng.random() < 0.4 else rng.choice(POOL) for i in range(count)]
        pre = _ends(lines)
        pick = rng.randrange(count)
        if lines[pick] == "" or lines[pick].isspace() or lines.count(lines[pick]) != 1:
            continue
        new_lines = [rng.choice(POOL) for _ in range(rng.randint(0, 3))]
        pair = (lines[pick] + "\n", _ends(new_lines))
        try:
            result = run(pre, [pair])
        except InvalidEdit:
            refused += 1
            continue
        passed += 1
        post = result.post.decode()
        # P1: no fence-like line was added or removed, in order
        assert _fence_lines(pre) == _fence_lines(post)
        # P2: every line not already in the pre-image passes the added-line forms
        old = list(parse.split_lines(pre))
        for line in parse.split_lines(post):
            if line in old:
                old.remove(line)
            else:
                assert mdrule.added_line_violation(line.rstrip("\r\n")) is None, line
        # P3: the frozen lines read the same
        a, b = parse.frontmatter_zone(pre), parse.frontmatter_zone(post)
        pl, ql = parse.split_lines(pre), parse.split_lines(post)
        assert [pl[i] for i in sorted(a.frozen)] == [ql[i] for i in sorted(b.frozen)]
        # P4: accept mode agrees
        assert run(pre, [pair], mode="accept").post == result.post
    assert passed and refused


@pytest.mark.parametrize("seed", range(4))
def test_added_lines_with_a_bang_or_at_are_never_accepted(seed: int) -> None:
    rng = random.Random(1000 + seed)
    bad = ["!", "@x", "@é", "a !`b`", "`!b`", "  !x", "x@y", "@@"]
    for _ in range(80):
        before = _ends([rng.choice(["text", "# H", "more text", ""]) for _ in range(3)])
        pre = "# T\n" + before + "end\n"
        line = rng.choice(bad)
        pad = rng.choice(["", " ", "\t", "  "]) if line[0] not in "`" else ""
        got = outcome(pre, [("end", pad + line + "\nend")])
        assert got == EX, (pre, line)


BULLET_LATE = "- a\n" + "".join(f"l{i}\n" for i in range(1, 24)) + "---\nafter\n"


def test_bullet_first_file_with_a_late_fence_is_editable_after_the_fence() -> None:
    assert outcome(BULLET_LATE, [("after", "after2")]) == OK


def test_bullet_first_file_without_a_fence_is_editable_outside_the_zone_check() -> None:
    # all lines are the restricted zone; a non-FM_LINE edit is still refused by the hunk check,
    # but not because the (non-mapping) zone fails the mapping check
    pre = "- a\n- b\n"
    assert outcome(pre, [("- b", "- c")]) == FK
    assert mdrule.check(pre, pre, hunks.diff_spans(pre, [])) is None


def test_a_real_opener_zone_with_a_duplicate_key_is_still_refused() -> None:
    pre = "---\ndescription: a\ndescription: b\n---\nbody\n"
    assert outcome(pre, [("body", "body2")]) == FK


def test_rule_is_linear_enough_on_a_large_target() -> None:
    from .timing import assert_cpu_under

    big = "# T\n" + "".join(f"l{i}\n" for i in range(30000))
    assert_cpu_under(lambda: run(big, [("l5\n", "l5 changed\n")]), 10.0)


# --- the rule and the written constraints agree -----------------------------------------------

SKILL = (ROOT / "plugin" / "skills" / "improve" / "SKILL.md").read_text("utf-8")
INTERFACE = (ROOT / "docs" / "interface.md").read_text("utf-8")

# (skill sentence, interface sentence, edits the sentence says are refused, edits it allows)
CLAUSES: list[tuple[str, str, list[tuple[str, str, str]], list[tuple[str, str, str]]]] = [
    (
        "do not change frontmatter other than one-line `description` and `argument-hint` values",
        "must not change frontmatter other than one-line `description` and `argument-hint` values",
        [(SK, "name: x", "name: y"), (SK, "name: x", "name: x\nmodel: m")],
        [(SK, "Old text", "New text"), (SK, "(a)", "(b)")],
    ),
    (
        "never add or change a `---`, `+++` or `...` line",
        "never add or change a `---`, `+++` or `...` line",
        [
            (SK, "line one", "line one\n---"),
            (SK, "line one", "line one\n+++"),
            (SK, "line one", "line one\n..."),
            (SK, "---\nname", "name"),
        ],
        [(SK, "line one", "line one\n--")],
    ),
    (
        "never put one inside a value",
        "(nor put one inside a value)",
        [(SK, "Old text", "a --- b"), (SK, "Old text", "a +++ b"), (SK, "Old text", "a ... b")],
        [(SK, "Old text", "a -- b")],
    ),
    (
        "never add a line that starts with an exclamation mark "
        "(after optional whitespace of any kind)",
        "must not add a line that starts with an exclamation mark "
        "after optional whitespace of any kind",
        [
            (SK, "line one", "line one\n!x"),
            (SK, "line one", "line one\n \t!x"),
            (SK, "line one", "line one\n\u3000!x"),
        ],
        [(SK, "line one", "line one\nx!")],
    ),
    (
        "an exclamation mark next to a backtick anywhere (including a fenced block opened with "
        "an exclamation mark)",
        "an exclamation mark adjacent to a backtick anywhere (including a fenced block opened "
        "with an exclamation mark)",
        [
            (SK, "line one", "line one\nx !`y`"),
            (SK, "line one", "line one\nx `!y`"),
            (SK, "line one", "line one\n```!"),
        ],
        [(SK, "line one", "line one\nx ! `y`")],
    ),
    (
        "an at sign followed by any other character (a whole plain email address is fine)",
        "an at sign followed by any other character in any line, frontmatter lines included "
        "(a whole plain email address passes)",
        [
            (SK, "line one", "line one\n@x"),
            (SK, "line one", "line one\n@é.md"),
            (SK, "Old text", "see @x/y"),
            (SK, "line one", "line one\n@$HOME/x"),
            (SK, "line one", "line one\n@'/x'"),
        ],
        [
            (SK, "line one", "line one\nme@example.com"),
            (SK, "Old text", "me@example.com"),
            (SK, "line one", "line one\n@"),
        ],
    ),
]


@pytest.mark.parametrize("clause", CLAUSES, ids=lambda c: c[0][:40])
def test_the_written_constraints_match_the_rule(
    clause: tuple[str, str, list[tuple[str, str, str]], list[tuple[str, str, str]]],
) -> None:
    skill_text, interface_text, refused, allowed = clause
    assert skill_text in SKILL
    assert interface_text in INTERFACE
    for pre, old, new in refused:
        assert outcome(pre, [(old, new)]) in (FK, EX), (old, new)
    for pre, old, new in allowed:
        assert outcome(pre, [(old, new)]) == OK, (old, new)


def test_the_documented_patterns_are_the_code_patterns() -> None:
    block = re.search(r"```text\nFENCE   = (.*)\nFM_LINE = (.*)\nEMAIL   = (.*)\n", INTERFACE)
    assert block is not None
    fence, fm_line, email = (re.sub(r"\s+#.*$", "", g) for g in block.groups())
    assert fence.strip("^$") == parse.FENCE.pattern.replace("(?:", "(").replace(")", ")", 1) or (
        fence.replace("^", "", 1).rstrip("$") == parse.FENCE.pattern.replace("(?:", "(")
    )
    doc_fm = fm_line.replace("^(", "^(?P<key>", 1).lstrip("^").rstrip("$")
    assert doc_fm == parse.FM_LINE.pattern
    assert email == mdrule.EMAIL.pattern


def test_the_skill_states_the_rule_without_literal_expansion_characters() -> None:
    sentence = re.search(r"- For a markdown target, .*", SKILL)
    assert sentence is not None
    assert "!" not in sentence.group(0)
    assert "@" not in sentence.group(0)


def test_only_gateway_does_io_in_the_rule_module() -> None:
    tree = ast.parse((SRC / "mdrule.py").read_text("utf-8"))
    imported: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imported.update(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            imported.add(n.module)
    assert not imported & {"subprocess", "time", "os", "pathlib", "shutil", "socket"}
    calls = {
        n.func.id
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert "open" not in calls
