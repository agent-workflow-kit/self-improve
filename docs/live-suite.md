# The live suite and `make live` (issue #42)

The 0.x release gate for everything that fakes cannot prove: the real `claude-session`, the real
`session-audit`, a cheap model and the real filesystem. It is billed and human-only. No agent and
no CI job runs it, `make verify` never includes it, and the target refuses to start unless the
person has opted in.

The drafting round trip of [live-draft.md](live-draft.md) (#30) is part of this run and shares its
rails (the opt-in gate, the cost ledger, the allowlist, cleanup by exact session id, the report).
The two documents use the same variables.

## Run it

Prerequisites: `claude`, `claude-session` (0.45.2 or later), `session-audit` (0.30.0 or later),
`bwrap` and `socat` on `PATH`, and a login in the environment. `notice-route` is optional (its
test skips when it is absent).

```bash
export SELF_IMPROVE_LIVE_DRAFT=1            # exactly 1; the opt-in. make live never sets it
export ANTHROPIC_API_KEY=...                # or CLAUDE_CODE_OAUTH_TOKEN; never printed or written
export SELF_IMPROVE_LIVE_MAX_USD=1.00       # optional cost cap, default 1.00, ceiling 5.00
export SELF_IMPROVE_LIVE_MODEL=haiku        # optional; another model needs
                                            # SELF_IMPROVE_LIVE_ALLOW_ANY_MODEL=1 (exactly)
make live
```

`make live` first runs `python -m tests.livegate`, which applies the same gate as the tests and
exits 2 with the reason before anything starts: no opt-in, no login variable, `CI`,
`GITHUB_ACTIONS` or a similar variable set, a cap that is not a number or is above 5.00, a model
that is not a haiku model, or a missing program. It prints the spend plan and no login value. Then
it runs `pytest -m live -s -rs` over, in this order:

1. `tests/test_live_draft.py` (the #30 round trip, see live-draft.md)
2. `tests/test_live_suite.py` (the billed cases below)
3. `tests/test_live_race.py` (the apply race, unbilled)
4. `tests/test_hook_payloads.py` (only its `live` test, the real notice-route; unbilled)

To run one part, call pytest yourself with the same variables, for example
`uv run pytest -m live tests/test_live_race.py -s -rs`. Without `-m live` nothing here is
collected; with `-m live` and no opt-in every test skips at its gate (nothing is billed, nothing is
started).

## What it spends

At most nine billed sessions: the five of #30 (one `session-audit retro run`, three drafts and one
draft killed mid-run) and four more:

| Billed session | Test |
|---|---|
| a draft that must end `ready` (the edit base) | first caller of the edit base, below |
| its headless `edit` (a real `claude-session resume`) | `test_a_headless_edit_resumes_the_stored_session_and_keeps_the_artifact_contract` |
| a draft on a skill of about 64 KiB | `test_a_very_large_skill_is_drafted_or_declined_without_touching_anything` |
| a draft on a JSON config nested 40 deep | `test_a_heavily_nested_config_is_drafted_or_declined_without_touching_anything` |

Each is bounded by 8 turns and 5 minutes, and the cost cap is enforced between sessions
(claude-session has no per-session limit): a session starts only when $0.10 of the cap is left,
and a session of unknown cost is charged $0.10. Nine sessions at that reserve are $0.90: that is
reserve arithmetic, not a bound. A known cost above the reserve is charged as it is, the cap is
checked only before each session, and the large skill (about 16k tokens per turn) is the most
expensive case and runs late, so it can be refused on the cap even though the plan fits. The
refusal names `SELF_IMPROVE_LIVE_MAX_USD`: raise it (ceiling $5.00) and rerun if you accept the
cost. Every billed call is charged in a `finally`, before its result is checked: its real cost
when known, else the $0.10 reserve, also when the call raised, timed out or printed an error
document. The real cost with a cheap model is expected to be a few cents per session (an
estimate, not measured: record the real figures in #43). Expected duration: 15 to 30 minutes, of
which up to 4 minutes is the wait for the killed draft's lease to expire. The apply race and the
notice-route test spend nothing.

The run prints the spend plan first and the report with the per-session cost at the end (also
written to `live-report.json` under the pytest temporary directory).

## Cases, tests and what they close

The #30 cases (retro, probe, round trip, injected, vague, kill) are listed in
[live-draft.md](live-draft.md). The #42 additions:

| Checklist key | Test | Closes |
|---|---|---|
| `resume_origins` | `test_the_resume_dry_run_origins_on_a_real_done_session` (zero billed, on the edit base's real run-1 `done` session) | #42 origins keys; design.md row 96 (`RESUME_CARRIED_KEYS`); #43 (#24): the real origins map; `backstop` and `auto_exit` only through the plan check accepting the whole map (not asserted key by key). Not covered, stays on #43: the `cwd` realpath of a symlinked state directory |
| `edit` | `test_a_headless_edit_resumes_the_stored_session_and_keeps_the_artifact_contract` | #42 headless edit; #32 criterion 5 (a headless `resume` with `--input-file` and `--skill` re-invokes the skill and keeps the artifact contract: `edit` is that resume); #43 (#24): a real resume of an idle session and the real latency of the resume dry run; (#27): a later run's artifact |
| `large` | `test_a_very_large_skill_is_drafted_or_declined_without_touching_anything` | design.md row 100 (very large skill) |
| `nested` | `test_a_heavily_nested_config_is_drafted_or_declined_without_touching_anything` | design.md row 100 (heavily nested config) |
| `race_rename` | `test_a_rename_style_writer_is_caught_by_the_exchange_post_check`, `test_free_running_writer_rounds_keep_every_save` | #42 criterion: the exchange post-check catches a rename-style writer; #43 (#34): `renameat2(RENAME_EXCHANGE)` on this filesystem (its type is in the report) and the fallback when it is refused |
| `race_fd` | `test_an_open_descriptor_writer_loses_its_save_as_documented` | #42 criterion: documents the open-descriptor writer case |
| `notice_route` | `test_the_real_notice_route_accepts_every_payload` | the notice-route test that was refused under `-m live` |

The skill preflight and the sandbox check are exercised by every real draft (the preflight runs
before each launch, a `ready` row needs `run.sandbox_active` under `draft.sandbox: required`) and by
the #30 `probe` case (`validate --probe`, the pinned-schema drift check against the real tools).

What each billed case asserts:

- **Edit base**: a proposal drafted from a concrete candidate must end `ready` with an edit; if the
  model answers `no_change` or fails, the run reports it and later cases fail at once without
  billing again (rerun: the model's draft varies).
- **Origins**: the real `claude-session resume <id> --dry-run --json` plan of the edit base's
  stored session is read through the same plan check the `edit` command uses. The test passes when
  the check accepts it; the report holds the whole `origins` map, the keys that report
  `previous_run`, `cwd` and the elapsed time. The keys `model`, `timeout`, `interactive_timeout`
  and `max_turns` are open (any source is accepted, as `draft._origins_ok` does); any other key
  must report `builtin`, `flag` or `flag-implied`, except `cwd` and `repo` which may report
  `previous_run`. Anything else is a failure naming the key: copy the real list into #43 and into
  `RESUME_CARRIED_KEYS`.
- **Edit**: `edit` of the ready proposal with a one-sentence instruction. It must exit 0 with
  `runs` 2, `revision` 2, state `ready`, the same session id (the stored session was resumed), a
  new `post_sha256`, an edit that replays to it on the unchanged target, `last_revision_error` null
  and no file changed. Then `reject` must forget the session (`status` exits 10).
- **Large skill and nested config**: the proposal ends `ready` (the edit replays; for the config it
  still parses with the same depth), `no_change`, or `failed` for a model-caused reason
  (`no_artifact`, `artifact_invalid`, `invalid_edit`, `session_timeout` and similar) or for
  `session_failed`. These two cases only accept `session_failed` (claude-session exit 18), because
  in claude-session v0.45.2 that outcome is the model's own `report failed`, the likeliest real
  end of a 64 KiB skill (turns or context exhausted); the reason is in the report. The
  injected case does not accept it. A failure of the infrastructure (`claude_session_error`,
  `session_not_started`, `session_lost`, `session_killed`, `runner_lost`,
  `launch_settings_mismatch`, a sandbox refusal) or a refusal before the model ran fails the case,
  because the input was not tested. Nothing in the case's own directory (`suite/large`,
  `suite/nested`, each holding only its target) may change.

## The apply race

No model, no sibling tool: real files in the private home of each test, a real separate writer
process (`tests/racewriter.py`), the real `renameat2` and `flock`. A handful of racers, no load.

- **Rename-style writer, exact window**: the writer renames its file over the target after the
  apply's verify and before its exchange (the test wraps the exchange call to send the writer one
  command at that point). The apply must exit 20 `stale`, the writer's file must be on the target,
  and no temporary file or intent row may remain. If no exchange was performed the window does not
  exist and the strict checks (exit 20, no lost update) are skipped: the platform has no
  `renameat2`, or the filesystem refused the exchange at run time (`EINVAL`, `ENOSYS`,
  `ENOTSUP`). The report says so (`window: not reached`, `fallback: true`, the errno) and only the
  cleanliness checks (no temporary file, no intent row) apply to the weaker fallback that ran.
- **Free-running rounds**: seven rounds in which the writer starts 0 to 100 ms after the same
  signal. Whatever the interleaving: exit 0 or 20 (any other exit fails the round), no leftover,
  the target is one whole version and (when an exchange was performed) their save is never lost.
- **Open descriptor**: a writer holds the old file open, the apply succeeds, the writer's later
  save goes to the unlinked old file and is lost. This is the documented residual
  ([Residual risks](interface.md#residual-risks)); the test asserts it so a change is noticed.

To try another filesystem, point pytest's base directory at it:
`uv run pytest -m live tests/test_live_race.py -s -rs --basetemp=/path/on/that/fs/tmp`. Pytest
deletes an existing `--basetemp` directory before it runs, and the parent directory must exist:
point it at a new, empty path, never at a directory with anything in it. A filesystem that
refuses the exchange is recorded as a fallback (above), not a failure. Each test
prints a `live_fact` line with the filesystem type (from `/proc/mounts`) for #43. This is the only
way the suite writes elsewhere than the system temporary directory, and only because the person
chose the path.

## The notice-route test and the exec guard

`tests/conftest.py` refuses every real program during tests (`tests/execguard.py`), so the
notice-route test had never run under `-m live`. It now asks for the fixture `real_notice_route`:
only under the opt-in (and no CI variable), only for a binary called `notice-route`, only for that
one test (the override is its own `monkeypatch`, undone at teardown), and `gateway.run` is
limited to that one program for the same span. The guard still refuses `crontab`, a shell, `claude`
and every other binary, for that test and for every other. notice-route reads its home from the
passwd database, so the test passes an explicit `--config` with `enabled: false` and never writes
anything. A disabled router exits 22 (nothing to do) with its document printed; the test passes
`--exit-zero-on-noop` (notice-route v0.33.2, `test`), which maps exactly that 22 to 0, so 0 is the
one accepted exit. The binary must be a file called `notice-route` whose resolved target is also
called `notice-route` (a link to another program is refused).

## Isolation

The #30 rails apply to the whole run (see live-draft.md): a private root and home under the pytest
temporary directory (0700), `gateway.home_dir()` and every XDG variable inside it, `gateway.run`
limited to the two siblings, no real crontab (read as "none", write refused), the real
`self-improve` state and config compared before and after, cleanup of every session by exact id
also on failure. The throwaway targets of the suite are under `<private root>/suite/`. The apply race
uses the ordinary per-test private home.

The suite's `world` fixture (`tests/conftest.py`, code in `tests/liveworld.py`) is session-scoped:
one root, ledger, report and cleanup for `make live` as a whole, so the cost cap and the cleanup
cover every module. It is only built by a test that asks for it, so the default suite never does.

## After the run

Tick the matching bullets on #43 and #42 from the report and the `live_fact` lines, record the
costs and the filesystem types, and leave #42 open until that is done. Sessions left behind are
listed at the end of the report by id.

## Not covered (stays open on #43)

- Anything that needs a real terminal (#33 prompts) or macOS.
- A kill of the `exec` wrapper alone, `recorded_by_stop`, the `role: child` signal and a kill
  before `exec` (#28); the `post-state-change` hook effects on `forget --purge` (#28).
- The `!` and `@` syntaxes Claude Code acts on in a markdown body (#16).
- renameat2 on filesystems other than the one the run happens on, 9p, drvfs, NFS and FUSE: run the
  race with `--basetemp` on each.
- A real `retro run` with the retro's candidate quality, and the real `session-audit` behaviors of
  #3, #18 beyond the documents the #30 `retro` case reads.
