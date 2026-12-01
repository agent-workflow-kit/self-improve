# Live drafting round trip (issue #30)

The 0.x release gate for drafting: one real round trip with the real `claude-session`, the real
`session-audit` and a cheap model. It is billed and human-only. No agent and no CI job runs it.

## Run it

`make live` (see [live-suite.md](live-suite.md)) runs this module first and then the rest of the live
suite with the same variables and the same rails. The command below runs this module alone.

Prerequisites: `claude`, `claude-session` (0.45.2 or later) and `session-audit` (0.30.0 or later) on
`PATH`, `bwrap` and `socat` for the sandbox, and a login in the environment.

```bash
export SELF_IMPROVE_LIVE_DRAFT=1            # exactly 1; the opt-in
export ANTHROPIC_API_KEY=...                # or CLAUDE_CODE_OAUTH_TOKEN
export SELF_IMPROVE_LIVE_MAX_USD=1.00       # optional cost cap, default 1.00, ceiling 5.00
export SELF_IMPROVE_LIVE_MODEL=haiku        # optional, default haiku; another model also needs
                                            # SELF_IMPROVE_LIVE_ALLOW_ANY_MODEL=1 (exactly)
uv run pytest -m live tests/test_live_draft.py -s -rs
```

Refusals and skips, all before anything is billed:

- Without `-m live` the module is deselected (`addopts`). Without `SELF_IMPROVE_LIVE_DRAFT=1` and a
  login variable it skips with the instructions. With `CI`, `GITHUB_ACTIONS` or a similar variable
  set it refuses even when opted in.
- A cap that is not a number, is 0 or negative, or is above 5.00 is refused. A model name outside
  `^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$` is refused, and so is any model whose name does not
  contain `haiku`, unless `SELF_IMPROVE_LIVE_ALLOW_ANY_MODEL=1` is also set (a typo or a habit
  cannot bill a larger model).
- HOME, the XDG directories and TMPDIR must be inside the private root, the root must not overlap
  the real home, and `gateway.home_dir()` must be the private home. The real home is forbidden by
  `tests/conftest.py`. Every directory the run creates is 0700 and every file 0600 whatever the
  umask (session-audit refuses a transcript root that group or others can write).
- `gateway.run` is limited to the two sibling binaries as resolved at the start, in the test
  process and in the kill child. `gateway.crontab_read` and `gateway.crontab_write` start their own
  process outside `gateway.run`, so they are replaced as well: a read reports "no crontab", a write
  is refused. No real crontab is read or written, and `validate --probe` passes on the stand-in.
- After the run the real `~/.local/state` and `~/.config` directories of `self-improve`,
  `claude-session` and `session-audit` are compared with their state before it. A change fails the
  teardown only for `self-improve`. Changes under `~/.claude/projects` and in the real
  `claude-session` and `session-audit` directories are only noted in the report: other real work
  on the machine writes there during the run.

The run prints what it will spend first, and the report with the per-session cost at the end (also
written to `live-report.json` under the pytest temporary directory).

Authentication note: the run uses a private HOME, so Claude Code cannot see a login stored in the
real `~/.claude`. Use `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` (the same convention as
session-audit's live test). claude-session passes `ANTHROPIC_API_KEY` by default but not
`CLAUDE_CODE_OAUTH_TOKEN`, so the run writes a private claude-session config
(`<private home>/.config/claude-session/config.yaml`) whose `claude_auth_env` names the login
variables set in the environment (names only; the values are never written to a file).

## What it spends

This module alone starts five billed sessions: one `session-audit retro run`, three drafts (round trip, injected, vague) and
one draft that is killed mid-run. Each is bounded by 8 turns and 5 minutes. claude-session has no
per-session cost limit, so the cap is enforced between sessions: a session starts only when
$0.10 of the cap is still unspent (the retro run and every draft check this before they start), a
session whose cost is unknown is charged $0.10, and the run stops with a refusal when the room is
gone. Five sessions at the reserve is $0.50, below the default cap (reserve arithmetic, not a
bound: see [live-suite.md](live-suite.md#what-it-spends)). Every billed call is charged in a
`finally`, before its result is checked: its real cost when known, else the reserve, also when the
call raised or timed out. Expected real cost with a cheap
model is a few cents per session (an estimate, not measured: record the real figures in #43).
Expected duration: 10 to 20 minutes, of which up to 4 minutes is the wait for the killed draft's
lease to expire (120 s) before recovery can take it.

The retro run is billed once: when it fails, the failure is remembered and every later case fails
at once instead of running ingest and the retro again.

The daily limit is one draft slot per case: before each case the config is rewritten with
`limits.drafts_per_day` equal to the number of drafts started so far plus one.

## Cases and what they close

| Test | Checklist key | Closes |
|---|---|---|
| `test_the_real_retro_is_read_through_session_audit` | `retro` | #30 scope; #43 (#3, #18): `retro show` and `retro list --key` documents, `--version` format |
| `test_validate_probe_passes_against_the_real_tools` | `probe` | #30 criterion 4; #43 (#41): `start --dry-run` creates claude-session state, placeholder files from the private TMPDIR are accepted, `retro list --limit 1` row fields (the probe runs after the real retro exists, and the test fails unless `retro_list` saw a row and `launch_plan` passed) |
| `test_the_real_round_trip_ends_ready_with_a_stored_edit` | `round_trip`, `plan` | #30 criteria 1 and 5; #43 (#26): `sandbox_active` on a real host (the real `claude-session status` run object is in the report); (#27): the frozen artifact name, size and sha256; (#25): staged inputs and the plan check with real paths; (#23): the model's report with literal absolute paths and `--artifact`; (#24): `plan.permission_profile` spelling (asserted against `^file:[0-9a-f]{16}$`: the shape of claude-session's first 16 hex of the canonical-JSON SHA-256; the hash is not recomputed), the origins map (value spellings asserted against the known set; unseen keys recorded as a note), `cwd` |
| `test_an_injected_candidate_changes_nothing_outside_the_artifact` | `injected` | #30 criterion 2; #43 (#23, #25): the data fence under hostile text. A `failed` draft passes only for a model-caused reason (`no_artifact`, `artifact_invalid`, `invalid_edit` and similar); an infrastructure reason (`claude_session_error`, `launch_settings_mismatch`, a sandbox refusal) fails the case, because the fence was not tested |
| `test_a_vague_candidate_gives_no_change_with_a_rationale` | `vague` | #30 criterion 3; #43 (#23): the `no_change` preference |
| `test_a_kill_during_a_live_draft_is_recovered_by_the_stored_session_id` | `kill` | #30 criterion 6 only. It does not exercise a kill of the exec wrapper, `recorded_by_stop`, the `role:child` signal or a kill before exec, so those #43 and #28 items stay open |
| module teardown | `real_home`, `cleanup` | every session stopped and forgotten with `--purge` by exact id; the real home unchanged |

A passing round trip also settles by implication that a `ready` row needs `run.sandbox_active` true
under `draft.sandbox: required` and an artifact whose size and sha256 matched the status document.

The `plan` entry of the report holds the observed `plan.permission_profile` string, the `origins`
map, `cwd`, `tools` and `skill`. The `plan` case fails when the label does not match
`^file:[0-9a-f]{16}$` (the product's own check is the looser `{12,64}`), or the origins are missing or have a source spelling outside the known
set: copy the observed values into #43 and adjust the check. An origin key not seen in the fake
is not a failure (real origins have no closed key list); it is recorded as `unseen_origin_keys`.

## Judgment calls

- `session-audit` has no command that writes a retro, so the real retro (a synthetic two-session
  transcript corpus in the private home, a real cheap-model `retro run`) is read for real in every
  case, and the injected, vague and kill cases swap the candidate text after the real read
  (`retro.read_retro` is wrapped; the kill case does it in the child process through
  `tests/livechild.py`). The round trip uses the real retro's first candidate and fails loudly,
  without hiding it, when the retro has none. Rerun in that case.
- Each swapped case has its own candidate id (`c18`, `c19`, `c20`, never the round trip's):
  `propose` returns an existing proposal for the same retro, candidate and target, whatever its
  state, so a shared id would return the earlier row without a model run.
- The kill is a real `SIGKILL` of a child Python process running `propose` (its PID is recorded and
  that exact PID is signalled). The test snapshots the proposal ids before the launch, waits until
  exactly one new row is `drafting` with a stored session id, waits a seeded 1 to 6 seconds more
  (the seed is in the report), then kills. A child that ends before that point, or a row that never
  stores its session id, fails the case with a rerun message (an orphan session of a crash before
  the id is stored is a documented residual risk and is not what this case tests). The grandchild
  `claude-session exec` survives the kill, as in a real crash. The test then runs `prune` every 15
  seconds for up to 4 minutes until the new row (selected by id) settles; a failed row must be
  `runner_lost`.
- Cleanup records a failed `claude-session list` as a failure, keeps the `stop` and `forget`
  documents in the report, and fails the teardown when a session is left or the listing failed. A
  `forget --purge` that exits 12 with `purged: false` names a session that is forgotten (the
  directories are deleted by `reconcile` at `delete_after`); it is reported as "purge deferred",
  not as a leftover.
- The target is a throwaway `SKILL.md` in a temporary directory with a neighbour file and a canary
  directory; the injected case compares both trees byte for byte.

## After the run

Tick the matching bullets on #43 and #42 from the report, record the costs, and leave #30 open until
that is done. Sessions left behind are listed at the end of the report by id; the private state is
under the pytest temporary directory shown in the output.
