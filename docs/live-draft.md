# Live drafting round trip (issue #30)

The 0.x release gate for drafting: one real round trip with the real `claude-session`, the real
`session-audit` and a cheap model. It is billed and human-only. No agent and no CI job runs it.

## Run it

Prerequisites: `claude`, `claude-session` (0.45.2 or later) and `session-audit` (0.30.0 or later) on
`PATH`, `bwrap` and `socat` for the sandbox, and a login in the environment.

```bash
export SELF_IMPROVE_LIVE_DRAFT=1            # exactly 1; the opt-in
export ANTHROPIC_API_KEY=...                # or CLAUDE_CODE_OAUTH_TOKEN
export SELF_IMPROVE_LIVE_MAX_USD=1.00       # optional cost cap, default 1.00, ceiling 5.00
export SELF_IMPROVE_LIVE_MODEL=haiku        # optional, default haiku
uv run pytest -m live tests/test_live_draft.py -s -rs
```

Refusals and skips, all before anything is billed:

- Without `-m live` the module is deselected (`addopts`). Without `SELF_IMPROVE_LIVE_DRAFT=1` and a
  login variable it skips with the instructions. With `CI`, `GITHUB_ACTIONS` or a similar variable
  set it refuses even when opted in.
- A cap that is not a number, is 0 or negative, or is above 5.00 is refused. A model name outside
  `^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}$` is refused.
- HOME, the XDG directories and TMPDIR must be inside the private root, the root must not overlap
  the real home, and `gateway.home_dir()` must be the private home. The real home is forbidden by
  `tests/conftest.py`.
- `gateway.run` is limited to the two sibling binaries as resolved at the start; `crontab` and
  everything else is refused.

The run prints what it will spend first, and the report with the per-session cost at the end (also
written to `live-report.json` under the pytest temporary directory).

Authentication note: the run uses a private HOME, so Claude Code cannot see a login stored in the
real `~/.claude`. Use `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` (the same convention as
session-audit's live test). Names other than the built-in `claude_auth_env` list reach the session
only if claude-session passes them.

## What it spends

Five billed sessions: one `session-audit retro run`, three drafts (round trip, injected, vague) and
one draft that is killed mid-run. Each is bounded by 8 turns and 5 minutes. claude-session has no
per-session cost limit, so the cap is enforced between sessions: a session starts only when
$0.10 of the cap is still unspent, a session whose cost is unknown is charged $0.10, and the run
stops with a refusal when the room is gone. Five sessions at the reserve is $0.50, below the default
cap. Expected real cost with a cheap model is a few cents per session (an estimate, not measured:
record the real figures in #43). Expected duration: 10 to 20 minutes, of which up to 4 minutes is
the wait for the killed draft's lease to expire (120 s) before recovery can take it.

The daily limit is one draft slot per case: before each case the config is rewritten with
`limits.drafts_per_day` equal to the number of drafts started so far plus one.

## Cases and what they close

| Test | Checklist key | Closes |
|---|---|---|
| `test_validate_probe_passes_against_the_real_tools` | `probe` | #30 criterion 4; #43 (#41): `start --dry-run` creates claude-session state, placeholder files from the private TMPDIR are accepted, `retro list --limit 1` row fields |
| `test_the_real_retro_is_read_through_session_audit` | `retro` | #30 scope; #43 (#3, #18): `retro show` and `retro list --key` documents, `--version` format |
| `test_the_real_round_trip_ends_ready_with_a_stored_edit` | `round_trip`, `plan` | #30 criteria 1 and 5; #43 (#26): `sandbox_active` on a real host; (#27): the frozen artifact name, size and sha256; (#25): staged inputs and the plan check with real paths; (#23): the model's report with literal absolute paths and `--artifact`; (#24): `plan.permission_profile` spelling, origins map, `cwd` |
| `test_an_injected_candidate_changes_nothing_outside_the_artifact` | `injected` | #30 criterion 2; #43 (#23, #25): the data fence under hostile text |
| `test_a_vague_candidate_gives_no_change_with_a_rationale` | `vague` | #30 criterion 3; #43 (#23): the `no_change` preference |
| `test_a_kill_during_a_live_draft_is_recovered_by_the_stored_session_id` | `kill` | #30 criterion 6; #43 (#28): the kill and recovery items, `recorded_by_stop`, no live session left |
| module teardown | `cleanup` | every session stopped and forgotten with `--purge` by exact id |

A passing round trip also settles by implication that a `ready` row needs `run.sandbox_active` true
under `draft.sandbox: required` and an artifact whose size and sha256 matched the status document.

The `plan` entry of the report holds the observed `plan.permission_profile` string, the `origins`
map, `cwd`, `tools` and `skill`. Copy it into #43 (criterion 5 of #30: adjust the check if the
spelling differs from `^file:[0-9a-f]{12,64}$`).

## Judgment calls

- `session-audit` has no command that writes a retro, so the real retro (a synthetic two-session
  transcript corpus in the private home, a real cheap-model `retro run`) is read for real in every
  case, and the injected, vague and kill cases swap the candidate text after the real read
  (`retro.read_retro` is wrapped; the kill case does it in the child process through
  `tests/livechild.py`). The round trip uses the real retro's first candidate and fails loudly,
  without hiding it, when the retro has none. Rerun in that case.
- The kill is a real `SIGKILL` of a child Python process running `propose` (its PID is recorded and
  that exact PID is signalled), at a random point 6 to 25 seconds after the start (the seed is in the
  report). The grandchild `claude-session exec` survives it, as in a real crash. The test then runs
  `prune` every 15 seconds for up to 4 minutes until the row settles. A draft that finishes before
  the kill fails the case with a rerun message.
- The target is a throwaway `SKILL.md` in a temporary directory with a neighbour file and a canary
  directory; the injected case compares both trees byte for byte.

## After the run

Tick the matching bullets on #43 and #42 from the report, record the costs, and leave #30 open until
that is done. Sessions left behind are listed at the end of the report by id; the private state is
under the pytest temporary directory shown in the output.
