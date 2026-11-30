"""The live check of ``validate --probe`` that runs a plan: ``launch_plan``.

It calls ``claude-session start --dry-run`` once, read-only, and starts no session. It finds a
sibling change that breaks a field this tool reads (docs/interface.md, validate). Nothing a
sibling prints is echoed: failures are the fixed reasons of ``draft.LaunchGate``. The placeholder
files live in a private temporary directory (0700, ``scratch.private_state``) and never touch
self-improve's state directory, so the probe never writes self-improve state. The sibling's own
dry run runs its schema check first and may create or migrate claude-session's own ``state.db``;
that is the sibling's state, not this tool's. (The other probe check, ``retro_list``, is
registered in ``commands.cmd_validate`` with the other checks that call the retro reader.)
"""

from __future__ import annotations

from . import draft, scratch, validatechecks


@validatechecks.check("launch_plan")
def check_launch_plan(ctx: validatechecks.Context) -> validatechecks.Result:
    cfg = ctx.config()
    pre = draft.skill_preflight(cfg, draft.check_skill_flag(None, cfg))
    profile = draft.read_profile(draft.profile_path(cfg, pre), bundled=pre.bundled)
    launch = draft.launch_of(cfg, pre, profile)
    with scratch.private_state("self-improve-probe-") as state:
        draft.LaunchGate(launch, state).start_plan()
    return validatechecks.passed("launch_plan")
