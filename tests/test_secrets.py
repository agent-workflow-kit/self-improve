"""Secret screening (issue #11).

Every fixture is synthetic and assembled at run time from short pieces, so this file holds no
string that looks like a credential to a scanner. No test prints a matched value.
"""

from __future__ import annotations

import ast
import base64
import json
import logging
import re
import time
from collections.abc import Mapping
from pathlib import Path

import pytest

from self_improve import secrets

from .schemacheck import assert_valid

SRC = Path(__file__).resolve().parent.parent / "src" / "self_improve"
HOME = "/home/someone"
LONG = "Zq7" + "Lm9x" * 4  # 19 characters, not a path, not a known shape


def screen(text: str, env: Mapping[str, str] | None = None, **kw: object) -> secrets.Hit | None:
    return secrets.screen(
        text,
        env=env or {},
        mask_env=kw.get("mask_env", ()),  # type: ignore[arg-type]
        home=str(kw.get("home", HOME)),
    )


def t(*parts: str) -> str:
    return "".join(parts)


# ---- the shape corpus: every built-in pattern has a sample that hits it --------------------------

A36 = "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG5"  # 36 alphanumerics
JWT = t("ey", "Jhbgci", ".", "eyJzdWIi", ".", "c2lnbmF0dXJl")

CORPUS: dict[str, str] = {
    "aws_access_key_id": t("AK", "IA", "ABCDEFGH", "IJKLMNOP"),
    "github_token": t("gh", "p_", A36),
    "github_fine_grained_token": t("github", "_pat_", "A1b2C3d4E5f6G7h8I9j0K1l2M3"),
    "gitlab_token": t("gl", "pat-", "abcdefghij0123456789"),
    "slack_token": t("xo", "xb-", "1234567890-abcdef"),
    "slack_app_token": t("xa", "pp-1-", "A1B2C3D4E5F6"),
    "slack_webhook": t("hooks.slack.com", "/services/", "T0000000/B0000000/", "abcdefghij"),
    "telegram_bot_token": t("12345678", ":", "A" * 35),
    "anthropic_api_key": t("sk", "-ant-", "api03-abcdefghijklmnop0123"),
    "openai_api_key": t("s", "k-", "abcdefghijklmnopqrstuvwxyz012345"),
    "google_api_key": t("AI", "za", "S" * 35),
    "google_oauth_token": t("ya", "29.", "a0AfB_byCdEfGhIjKlMnOp"),
    "stripe_key": t("s", "k_live_", "abcdefghijklmnop"),
    "stripe_webhook_secret": t("wh", "sec_", "abcdefghijklmnop"),
    "npm_token": t("np", "m_", A36),
    "pypi_token": t("py", "pi-", "A" * 50),
    "huggingface_token": t("h", "f_", "a" * 30),
    "sendgrid_key": t("S", "G.", "a" * 16, ".", "b" * 16),
    "jwt": JWT,
    "url_userinfo": "https://alice:" + LONG + "@example.invalid/x",
    "cookie_header": "Cookie: session=" + LONG,
    "authorization_header": "Authorization: Basic " + LONG,
    "bearer_token": "Bearer abcdefgh0123456789xyz",
    "cli_long_flag": "tool --password " + LONG,
    "cli_user_pass": "curl -u alice:" + LONG + " https://example.invalid",
    "cli_user_then_p": "mysql -u alice -p" + "=" + LONG,
    "cli_sshpass": "sshpass -p " + LONG + " ssh host",
    "cli_p_equals": "tool -p=" + LONG,
    "cli_openssl_pass": "openssl enc -pass pass:" + LONG,
    "cli_cookie_quoted": "curl -b 'sid=" + LONG + "'",
    "cli_cookie_bare": "curl -b sid=" + LONG,
    "sql_identified_by": "CREATE USER x IDENTIFIED BY '" + LONG + "'",
    "sql_password_literal": "ALTER ROLE x PASSWORD '" + LONG + "'",
    "netrc_login_password": "machine h login alice password " + LONG,
    "netrc_password_line": "machine h\n  password " + LONG + "\n",
    "connection_string_password": "Server=h;User=a;Password=" + LONG + ";",
    "json_double_quoted": '{"password": "' + LONG + '"}',
    "json_escaped": '{\\"password\\": \\"' + LONG + '\\"}',
    "json_single_quoted": "{'password': '" + LONG + "'}",
    "yaml_key": "db:\n  password: " + LONG + "\n",
    "yaml_flow_key": "{user: a, password: " + LONG + "}",
    "yaml_quoted_key": "'password': " + LONG,
    "xml_element": "<password>" + LONG + "</password>",
    "xml_key_value_attribute": '<add key="password" value="' + LONG + '"/>',
    "assignment": "API_TOKEN=" + LONG,
    "assignment_spaced": 'api_token = "' + LONG + '"',
    "assignment_bare_line": "api_token = " + LONG,
}

PRIVATE_KEY_BLOCK = "-----BEGIN " + "RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----\n"


def test_corpus_covers_every_shipped_pattern() -> None:
    shipped = {name for name, _ in secrets.shape_names_and_regexes()}
    assert shipped == set(CORPUS)


@pytest.mark.parametrize("name", sorted(CORPUS))
def test_each_shape_is_a_hit(name: str) -> None:
    hit = screen("intro line\n" + CORPUS[name] + "\noutro line\n")
    assert hit is not None
    assert hit.rule == "contains_secret"


@pytest.mark.parametrize("name", sorted(CORPUS))
def test_each_shape_hits_its_own_pattern(name: str) -> None:
    assert name in secrets.shape_hits(CORPUS[name])


def test_private_key_block_is_a_hit() -> None:
    hit = screen(PRIVATE_KEY_BLOCK)
    assert hit is not None and hit.kind == "private_key"


def test_private_key_header_without_end_is_a_hit() -> None:
    assert screen("-----BEGIN " + "OPENSSH PRIVATE KEY-----\nAAAA") is not None


def test_private_key_end_without_begin_is_a_hit() -> None:
    assert screen("AAAA\n-----END " + "PRIVATE KEY-----") is not None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Plain prose about a bearer authentication-mechanism and tokens.",
        '{"max_tokens": 4096, "token_type": "bearer"}',
        "def f(a: int, token: str = None, n: int = 3): pass",
        "bypass: enabled-for-everybody",
        "password required",
        "Use `--password-stdin` to read it from standard input.",
        "https://example.invalid/path?x=1",
        "# A heading\n\nSome text about keys and auth that names no value.\n",
        "ghp_short",
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----",
    ],
)
def test_ordinary_text_is_not_a_hit(text: str) -> None:
    assert screen(text) is None


# ---- masked environment names -------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "API_TOKEN", "TOKEN", "MY_SECRET_THING", "DB_PASSWORD", "OLD_PASSWD", "GPG_PASSPHRASE",
        "AWS_CREDENTIALS", "XTOKENX", "mytoken", "api_secret",
        "API_KEY", "API_KEYS", "KEY", "GH_AUTH", "AUTH", "AUTHORIZATION", "HTTP_AUTHORIZATION",
        "api_key", "Gh_Auth", "SSH_AUTH_SOCK", "A__KEY",
    ],
)  # fmt: skip
def test_masked_names(name: str) -> None:
    assert secrets.is_masked_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "KEYBOARD_LAYOUT", "MONKEY_BUSINESS", "AUTHOR",
        "AUTHENTICATED", "KEYSTONE", "HOME", "PATH", "", "_", "XKEYX_Y", "TURKEYS",
    ],
)  # fmt: skip
def test_unmasked_names(name: str) -> None:
    assert not secrets.is_masked_name(name)


def test_the_documented_three_names() -> None:
    # SSH_AUTH_SOCK matches the whole-word rule by name; it is the path exemption that keeps its
    # (path) value out of the masks, as the interface says.
    sock = "/run/user/1000/keyring/ssh"
    assert screen("socket " + sock, {"SSH_AUTH_SOCK": sock}) is None
    assert screen("name " + LONG, {"GIT_AUTHOR_NAME": LONG}) is None
    assert screen("layout " + LONG, {"KEYBOARD_LAYOUT": LONG}) is None
    for name in ("API_KEY", "API_KEYS", "GH_AUTH"):
        assert screen("x " + LONG, {name: LONG}) is not None, name


# ---- masked values ------------------------------------------------------------------------------


def test_masked_value_in_text_is_a_hit() -> None:
    hit = screen("see " + LONG + " here", {"DEPLOY_TOKEN": LONG})
    assert hit is not None and hit.kind == "masked_value"


def test_masked_value_absent_from_text_is_not_a_hit() -> None:
    assert screen("nothing here", {"DEPLOY_TOKEN": LONG}) is None


@pytest.mark.parametrize("n", [0, 1, 7])
def test_values_shorter_than_eight_are_ignored(n: int) -> None:
    value = "q" * n
    assert screen("text " + value + " text", {"DEPLOY_TOKEN": value}) is None


def test_value_of_exactly_eight_is_masked() -> None:
    value = "q9w8e7r6"
    assert screen("a " + value + " b", {"DEPLOY_TOKEN": value}) is not None


def test_whole_absolute_path_is_exempt() -> None:
    for value in ("/usr/local/bin", "/a", "/a/b/", "/home/u/.config/x_y-z.d"):
        assert screen("file " + value, {"DEPLOY_TOKEN": value}) is None, value


@pytest.mark.parametrize(
    "value",
    [
        "/abc/def?x=1",  # starts with a path but is not fully one
        "/abc/def ghijkl",
        "/abc//def",  # empty segment
        "/abc/def\n",  # a trailing newline is not part of the path
        "/",
        "//abcdefgh",
        "/abc/de f",
        "/abcdefég",  # non-ASCII segment
        "/abc/def/../x=",
        "/pa$$word1",
    ],
)
def test_value_that_merely_starts_with_a_slash_stays_masked(value: str) -> None:
    # "/" alone is shorter than 8 and is ignored; the others must hit.
    expected = len(value) >= 8
    assert (screen("x " + value + " y", {"DEPLOY_TOKEN": value}) is not None) is expected


def test_mask_env_names_a_variable_that_the_name_rule_misses() -> None:
    env = {"PLAIN_THING": LONG}
    assert screen(LONG, env) is None
    assert screen(LONG, env, mask_env=["PLAIN_THING"]) is not None


def test_mask_env_value_is_still_exempt_when_a_whole_path() -> None:
    assert screen("/usr/bin/x", {"PLAIN_THING": "/usr/bin/x"}, mask_env=["PLAIN_THING"]) is None


def test_mask_env_short_or_unset_variable_is_ignored() -> None:
    env = {"PLAIN_THING": "short"}
    assert screen("short", env, mask_env=["PLAIN_THING", "NOT_SET"]) is None


def test_mask_env_entry_that_is_not_a_string_is_an_error() -> None:
    with pytest.raises(ValueError, match="mask_env"):
        secrets.screen("x", env={}, mask_env=[7], home=HOME)  # type: ignore[list-item]


def test_non_string_environment_value_is_an_error_without_the_value() -> None:
    with pytest.raises(ValueError) as info:
        secrets.screen("x", env={"API_KEY": 12345678}, mask_env=(), home=HOME)  # type: ignore[dict-item]
    assert "12345678" not in str(info.value)


def test_name_match_is_case_insensitive_for_masks() -> None:
    assert screen(LONG, {"api_key": LONG}) is not None


def test_each_line_of_a_multiline_value_is_masked() -> None:
    value = "first-line-" + LONG + "\nsecond-line-" + LONG + "\n"
    assert screen("x\nsecond-line-" + LONG + "\ny", {"DEPLOY_TOKEN": value}) is not None
    assert screen("x\n    first-line-" + LONG + "  \ny", {"DEPLOY_TOKEN": value}) is not None


def test_value_with_surrounding_whitespace_is_masked_stripped() -> None:
    assert screen("x " + LONG + " y", {"DEPLOY_TOKEN": "  " + LONG + "\n"}) is not None


def test_whitespace_only_value_masks_nothing() -> None:
    assert screen("        indented\n        more", {"DEPLOY_TOKEN": " " * 12}) is None


# ---- hostile inputs -----------------------------------------------------------------------------


def test_nfd_text_matches_an_nfc_value_and_back() -> None:
    import unicodedata

    value = "café-" + LONG
    decomposed = unicodedata.normalize("NFD", value)
    assert decomposed != value
    assert screen("x " + decomposed, {"DEPLOY_TOKEN": value}) is not None
    assert screen("x " + value, {"DEPLOY_TOKEN": decomposed}) is not None


@pytest.mark.parametrize("junk", ["​", "‍", "⁠", "﻿", "­", "́"])
def test_invisible_or_combining_characters_inside_a_secret_do_not_hide_it(junk: str) -> None:
    value = LONG
    split = value[:6] + junk + value[6:]
    assert screen("x " + split, {"DEPLOY_TOKEN": value}) is not None
    token = CORPUS["github_token"]
    assert screen(token[:8] + junk + token[8:]) is not None


def test_a_secret_split_across_lines_or_spaces_is_a_hit() -> None:
    value = LONG
    assert screen(value[:8] + "\n" + value[8:], {"DEPLOY_TOKEN": value}) is not None
    assert screen(value[:8] + " \t " + value[8:], {"DEPLOY_TOKEN": value}) is not None


def test_json_escaped_forms_of_a_value_are_masked() -> None:
    value = 'pa"ss\\wordé\n' + LONG
    for ascii_only in (True, False):
        doc = json.dumps({"k": value}, ensure_ascii=ascii_only)
        assert screen(doc, {"DEPLOY_TOKEN": value}) is not None


def test_base64_of_a_value_is_a_documented_miss() -> None:
    # Residual risk, pinned so a change is deliberate (see docs/design.md).
    encoded = base64.b64encode(LONG.encode()).decode()
    assert screen("x " + encoded, {"DEPLOY_TOKEN": LONG}) is None


def test_overlapping_and_adjacent_matches_still_hit() -> None:
    a, b = CORPUS["github_token"], CORPUS["slack_token"]
    assert screen(a + b) is not None
    assert screen(a[:-3] + a) is not None
    assert screen(LONG + LONG, {"DEPLOY_TOKEN": LONG}) is not None
    assert screen(LONG[:-4] + LONG, {"DEPLOY_TOKEN": LONG}) is not None


def test_binary_and_odd_text_does_not_crash() -> None:
    blob = "".join(chr(i) for i in range(0, 256)) * 50
    assert screen(blob) is None
    assert screen("\x00" * 1000 + CORPUS["github_token"] + "\x00") is not None
    assert screen("a\ud800b\udfffc " + LONG, {"DEPLOY_TOKEN": LONG}) is not None
    assert screen("\ud800" * 100) is None


def test_environment_value_with_a_lone_surrogate_does_not_crash() -> None:
    assert screen("x " + LONG, {"DEPLOY_TOKEN": LONG + "\ud800"}) is None
    assert screen("x y", {"DEPLOY_TOKEN": "\ud800" * 20}) is None


def test_text_over_the_bound_is_an_error_not_a_pass() -> None:
    with pytest.raises(ValueError, match="too long"):
        screen("a" * (secrets.MAX_TEXT_CHARS + 1))
    assert screen("a" * secrets.MAX_TEXT_CHARS) is None


def test_non_string_text_is_an_error() -> None:
    with pytest.raises(TypeError):
        secrets.screen(b"abc", env={}, mask_env=(), home=HOME)  # type: ignore[arg-type]


# ---- linear time on hostile shapes -------------------------------------------------------------

ADVERSARIAL = {
    "plain": "a" * 262_144,
    "upper": "A" * 262_144,
    "token_words": "token" * 52_000,
    "key_words": "password:" * 29_000,
    "quote_runs": '"' * 262_144,
    "ws_runs": " \t" * 131_072,
    "newlines": "\n" * 262_144,
    "bearer": "bearer " * 37_000,
    "dashes": "-" * 262_144,
    "eyj": "eyJ" + "a" * 262_000,
    "scheme": "://" + ":" * 262_000,
    "key_eq": "KEY=" * 65_000,
    "login": "login x " * 32_000,
    "slashes": "/" * 262_144,
    "xml": "<password>" * 26_000,
    "begin": "-----BEGIN " * 23_000,
    "end": "-----END " * 29_000,
}


@pytest.mark.parametrize("name", sorted(ADVERSARIAL))
def test_adversarial_input_finishes_quickly(name: str) -> None:
    text = ADVERSARIAL[name]
    start = time.perf_counter()
    screen(text, {"DEPLOY_TOKEN": LONG, "OTHER_SECRET": "x9" * 30})
    elapsed = time.perf_counter() - start
    assert elapsed < 10, f"{name}: {elapsed:.1f}s"


def test_patterns_have_no_unbounded_repetition() -> None:
    from re import _parser as sre  # type: ignore[attr-defined]

    maxrepeat = sre.MAXREPEAT

    def unbounded(items: object) -> bool:
        for op, av in items:  # type: ignore[attr-defined]
            if op in (sre.MAX_REPEAT, sre.MIN_REPEAT) and av[1] >= maxrepeat:
                return True
            for part in av if isinstance(av, tuple) else (av,):
                if isinstance(part, sre.SubPattern) and unbounded(part):
                    return True
                if isinstance(part, list | tuple):
                    for sub in part:
                        if isinstance(sub, sre.SubPattern) and unbounded(sub):
                            return True
        return False

    for name, regex in secrets.shape_names_and_regexes():
        assert not unbounded(sre.parse(regex)), name


# ---- ~/.ssh references --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "~/.ssh/id_ed25519",
        "~/.ssh",
        "cat ~/.ssh/config",
        "$HOME/.ssh/known_hosts",
        "${HOME}/.ssh/id_rsa",
        HOME + "/.ssh/id_rsa",
        HOME + "/.ssh",
        "~/./.ssh/x",
        "~//.ssh/x",
        "~root/.ssh/x",
        "~/.SSH/x",
        "see ~/.ssh.",
        "path='~/.ssh'",
    ],
)
def test_path_under_ssh_is_a_hit(text: str) -> None:
    hit = screen(text)
    assert hit is not None and hit.kind == "ssh_path"


def test_ssh_path_check_works_for_a_bare_path_argument() -> None:
    assert screen(HOME + "/.ssh/authorized_keys") is not None
    assert screen(HOME + "/projects/x/SKILL.md") is None


def test_home_with_a_trailing_slash_and_the_root_home() -> None:
    assert screen("/h/.ssh/x", home="/h/") is not None
    assert screen("/etc/passwd", home="/") is None
    assert screen("/.ssh/x", home="/") is not None


@pytest.mark.parametrize(
    "text",
    ["~/.sshx/y", "~/ssh/y", "~/.config/ssh", HOME + "/.sshd/x", "x.ssh", "a/.ssh-keygen-notes"],
)
def test_lookalikes_are_not_ssh_paths(text: str) -> None:
    assert screen(text) is None


# ---- no value ever leaves the module -----------------------------------------------------------


def test_hit_reveals_no_text(caplog: pytest.LogCaptureFixture) -> None:
    secret = CORPUS["github_token"]
    with caplog.at_level(logging.DEBUG):
        hit = screen("x " + secret + " y", {"DEPLOY_TOKEN": LONG})
        masked = screen(LONG, {"DEPLOY_TOKEN": LONG})
    assert hit is not None and masked is not None
    for obj in (hit, masked):
        shown = repr(obj) + str(obj) + repr(vars(obj))
        assert secret not in shown and LONG not in shown
    assert caplog.text == ""


def test_hit_is_a_closed_value_object() -> None:
    hit = secrets.Hit(kind="jwt")
    with pytest.raises(AttributeError):
        hit.kind = "x"  # type: ignore[misc]
    assert hit.rule == "contains_secret"


def test_every_hit_kind_is_a_fixed_name() -> None:
    names = {n for n, _ in secrets.shape_names_and_regexes()}
    allowed = names | {"private_key", "masked_value", "ssh_path"}
    for text in [*CORPUS.values(), PRIVATE_KEY_BLOCK, "~/.ssh/x"]:
        hit = screen(text)
        assert hit is not None and hit.kind in allowed
    value = screen(LONG, {"DEPLOY_TOKEN": LONG})
    assert value is not None and value.kind in allowed


def test_errors_never_carry_a_value() -> None:
    secret = LONG
    with pytest.raises(ValueError) as info:
        secrets.screen("x", env={"DEPLOY_TOKEN": secret}, mask_env=[secret, 3], home=HOME)  # type: ignore[list-item]
    assert secret not in str(info.value) and secret not in repr(info.value)
    with pytest.raises(ValueError) as info2:
        secrets.screen(secret * (secrets.MAX_TEXT_CHARS // len(secret) + 2), env={}, home=HOME)
    assert secret not in str(info2.value)


def test_screen_does_not_keep_the_environment_between_calls() -> None:
    assert screen("x " + LONG, {"DEPLOY_TOKEN": LONG}) is not None
    assert screen("x " + LONG, {}) is None
    assert not hasattr(secrets, "_MASKS")


# ---- refusal output ----------------------------------------------------------------------------


def test_target_refusal_is_the_documented_envelope(golden) -> None:  # type: ignore[no-untyped-def]
    hit = screen("x " + CORPUS["github_token"])
    assert hit is not None
    envelope = {"error": secrets.target_refusal(hit)}
    assert_valid(envelope, "cli/error.json")
    assert envelope["error"]["details"] == {"reason": "refused_target", "rule": "contains_secret"}
    golden.check_json("secrets/refused_target.json", envelope)


def test_refusal_envelope_is_identical_for_every_kind() -> None:
    first = secrets.target_refusal(secrets.Hit(kind="jwt"))
    second = secrets.target_refusal(secrets.Hit(kind="ssh_path"))
    assert first == second


def test_invalid_edit_rule_name_matches_the_schema() -> None:
    assert secrets.RULE == "contains_secret"
    assert_valid(secrets.RULE, "defs.json#/$defs/invalid_edit_rule")


# ---- one implementation ------------------------------------------------------------------------


def test_one_screening_function_exists() -> None:
    public = [
        n
        for n in secrets.__all__
        if callable(getattr(secrets, n)) and n not in {"Hit", "target_refusal", "is_masked_name"}
    ]
    assert public == ["screen"]


def test_no_other_module_screens_for_secrets() -> None:
    offenders = []
    for path in sorted(SRC.glob("*.py")):
        if path.name == "secrets.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value == "contains_secret" or re.search(
                    r"PRIVATE KEY|TOKEN\|SECRET|ghp_|AKIA", node.value
                ):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, offenders


def test_the_module_reads_no_environment_and_no_home() -> None:
    text = (SRC / "secrets.py").read_text(encoding="utf-8")
    assert "os.environ" not in text and "getenv" not in text and "expanduser" not in text


# ---- round 1 review fixes ----------------------------------------------------------------------

PROSE_256K = ("The quick brown fox jumps over the lazy dog.\n" * 6000)[:262_144]


@pytest.mark.parametrize("junk", ["﻿", "‍", "😀", "́"])
def test_one_format_character_in_256k_still_finishes_under_a_second(junk: str) -> None:
    # R1: a single dropped character used to run the whole shape set a second time (1.2-1.8 s).
    text = junk + PROSE_256K[:-1]
    start = time.perf_counter()
    assert screen(text) is None
    assert time.perf_counter() - start < 1.0


def test_one_format_character_in_the_middle_of_256k_is_fast() -> None:
    text = PROSE_256K[:131_072] + "​" + PROSE_256K[131_072:-1]
    start = time.perf_counter()
    assert screen(text) is None
    assert time.perf_counter() - start < 1.0


def test_a_shape_split_by_a_format_character_deep_in_large_text_is_a_hit() -> None:
    token = CORPUS["github_token"]
    text = PROSE_256K + token[:10] + "​" + token[10:] + PROSE_256K
    hit = screen(text)
    assert hit is not None and hit.kind == "github_token"


def test_a_match_that_only_exists_with_the_junk_present_still_hits() -> None:
    # 16 value characters including one combining mark: the squashed form is one shorter.
    text = "api_token = " + "Zq7Lm9xZq7Lm9x" + "́" + "Zq"
    assert screen(text) is not None


def test_one_million_clean_characters_is_not_slower_with_a_bom() -> None:
    text = "﻿" + ("a b c d e\n" * 200_000)[: secrets.MAX_TEXT_CHARS - 1]
    start = time.perf_counter()
    assert screen(text) is None
    assert time.perf_counter() - start < 10


@pytest.mark.parametrize("text", ["~john.doe/.ssh/x", "~+/.ssh/x", "~" + "a" * 70 + "/.ssh/x"])
def test_user_with_any_characters_is_an_ssh_path(text: str) -> None:
    hit = screen(text)
    assert hit is not None and hit.kind == "ssh_path"


@pytest.mark.parametrize("text", ["~" * 262_144, "~a" * 131_072, "~" + "a" * 262_000])
def test_tilde_runs_are_linear(text: str) -> None:
    start = time.perf_counter()
    screen(text)
    assert time.perf_counter() - start < 10


@pytest.mark.parametrize(
    "text",
    [
        '"$HOME"/.ssh/id',
        '"${HOME}"/.ssh/id',
        '"~"/.ssh/id',
        "'$HOME'/.ssh/id",
        "'~'/.ssh/id",
        '"' + HOME + '"/.ssh/id',
    ],
)
def test_quoted_home_before_ssh_is_a_hit(text: str) -> None:
    hit = screen(text)
    assert hit is not None and hit.kind == "ssh_path"


def test_dotdot_segments_are_a_documented_miss() -> None:
    # R6: text is screened, never resolved; pinned so a change is deliberate.
    assert screen("~/x/../.ssh/id") is None


@pytest.mark.parametrize("bad", ["FOO", b"FOO"])
def test_mask_env_as_a_bare_string_is_an_error(bad: object) -> None:
    with pytest.raises(ValueError, match="mask_env"):
        secrets.screen("x", env={"FOO": LONG}, mask_env=bad, home=HOME)  # type: ignore[arg-type]


@pytest.mark.parametrize("home", [None, Path("/home/x"), b"/home/x", 7])
def test_home_must_be_a_string(home: object) -> None:
    with pytest.raises(TypeError, match="home"):
        secrets.screen("x", env={}, mask_env=(), home=home)  # type: ignore[arg-type]


@pytest.mark.parametrize("home", ["", "relative/dir", "~", "./x"])
def test_home_must_be_absolute(home: str) -> None:
    with pytest.raises(ValueError, match="home"):
        secrets.screen("x", env={}, mask_env=(), home=home)


@pytest.mark.parametrize("env", [None, [("A", "b")], "A=b"])
def test_env_must_be_a_mapping(env: object) -> None:
    with pytest.raises(TypeError, match="env"):
        secrets.screen("x", env=env, mask_env=(), home=HOME)  # type: ignore[arg-type]


def _wide(text: str) -> str:
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in text)


def test_fullwidth_token_is_a_hit() -> None:
    assert screen(_wide(CORPUS["github_token"])) is not None
    assert screen(_wide(CORPUS["aws_access_key_id"])) is not None


def test_fullwidth_ssh_path_is_a_hit() -> None:
    hit = screen(_wide("~/.ssh/id"))
    assert hit is not None and hit.kind == "ssh_path"


def test_fullwidth_json_key_is_a_hit() -> None:
    assert screen(_wide('{"password": "') + LONG + '"}') is not None


def test_fullwidth_env_value_is_masked_both_ways() -> None:
    assert screen("x " + _wide(LONG), {"DEPLOY_TOKEN": LONG}) is not None
    assert screen("x " + LONG, {"DEPLOY_TOKEN": _wide(LONG)}) is not None


def test_normalization_that_explodes_the_text_is_an_error_not_a_pass() -> None:
    with pytest.raises(ValueError, match="too long"):
        screen("ﷺ" * 200_000)


@pytest.mark.parametrize(
    "text",
    [
        "-----begin rsa private key-----\nAAAA",
        "-----BEGIN\tPRIVATE KEY-----\nAAAA",
        "-----Begin  OpenSSH   Private   Key-----",
        "AAAA\n-----end\tprivate\nkey-----",
        "-----BEGIN ENCRYPTED PRIVATE KEY-----",
        "-----BEGIN PGP PRIVATE KEY BLOCK-----",
    ],
)
def test_private_key_lines_are_case_and_whitespace_tolerant(text: str) -> None:
    hit = screen(text)
    assert hit is not None and hit.kind == "private_key"


@pytest.mark.parametrize("text", ["-----BEGIN CERTIFICATE-----", "-----BEGIN PRIVATE-----"])
def test_other_pem_blocks_are_not_hits(text: str) -> None:
    assert screen(text) is None


def test_private_key_regexes_stay_fast() -> None:
    for text in ("-----BEGIN" + " " * 262_000, "-----BEGIN " + "A " * 130_000):
        start = time.perf_counter()
        screen(text)
        assert time.perf_counter() - start < 10


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Bearer <token>",
        "auth: required",
        "password: example",
    ],
)
def test_prose_that_looks_like_a_shape_is_a_documented_over_refusal(text: str) -> None:
    # R3: shapes are verbatim and fail closed; pinned so a change is deliberate.
    assert screen(text) is not None


def test_shape_table_matches_the_pinned_hash() -> None:
    import hashlib
    import tomllib

    path = SRC / "secret_shapes.toml"
    table = tomllib.loads(path.read_text(encoding="utf-8"))["pattern"]
    canon = json.dumps(sorted(table, key=lambda e: e["name"]), sort_keys=True)
    digest = hashlib.sha256(canon.encode()).hexdigest()
    assert digest == PINNED_SHAPES_SHA256, (
        "secret_shapes.toml changed. It is a verbatim copy of the pinned session-audit table "
        "(schemas/pinned/PINNED.md). Refresh PINNED_SHAPES_SHA256 only when you re-pin on purpose."
    )


PINNED_SHAPES_SHA256 = "a387e583af769351e3345a34b6fd2a516e7c64313121b3059cf175741fe35931"


# ---- shape widths without private modules ------------------------------------------------------


def test_shape_widths_cover_the_parser_width_of_every_shape() -> None:
    # The test (not the module) may use the parser: it proves the public-API bound never undercuts.
    from importlib import import_module

    parser = import_module("re._parser")
    for (name, rx), width in zip(secrets._shapes(), secrets._shape_widths(), strict=True):
        true_max = parser.parse(rx.pattern, rx.flags).getwidth()[1]
        assert true_max < 2**30, name  # no unbounded repetition
        assert width >= true_max, name


def test_the_module_does_not_import_private_re_modules() -> None:
    assert "re._parser" not in (SRC / "secrets.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", sorted(CORPUS))
def test_each_corpus_token_split_by_a_format_character_is_still_found(name: str) -> None:
    token = CORPUS[name]
    mid = len(token) // 2
    text = token[:mid] + "​" + token[mid:]
    assert screen(text) is not None
