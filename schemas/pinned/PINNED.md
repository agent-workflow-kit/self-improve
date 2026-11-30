# Pinned sibling schemas

Copies of the sibling tools' JSON schemas that the fakes and tests validate against. They are
refreshed by hand, never fetched at test time. Each entry names the repository, the release tag
the copy was taken from and what was changed.

## claude-session

- Tag: v0.45.2 (the documented minimum, see the interface Overview). The fake
  `claude-session --version` prints this version.
- Files under `claude-session/cli/`: `error.json`, `exec-dry-run.json`, `kinds.json`,
  `outcome.json`, `resume.json`, `start.json`, `status.json`, `stop.json`.
- Relaxations: none. Every file is byte-identical to the tag.
- Not pinned yet: `forget.json` (owned by #28). The fake's forget document follows the
  sibling's current schema but is not validated here. `stop.json` is pinned (issue #26) and the
  fake's stop documents are validated against it.

### claude-session `permission-profiles.json` (fragment)

- Source: tag v0.45.2, the same tag as above (the property body is identical in v0.45.4).
- Not byte-identical: extracted fragment of `schemas/config.json` plus wrapper keys.
- Content: the `permission_profiles`
  property of `schemas/config.json`, wrapped with a `$schema`, an `$id` and a `title`. The map
  value schema allows only `permissions` and `sandbox` (each an object), no other key. Its
  sandbox key allowlist exists only in prose, in the sibling's interface document, section
  "Permission profiles" (isolated runs: `sandbox.filesystem.allowRead`, `denyRead`, `allowWrite`,
  `denyWrite`, `sandbox.network.allowedDomains`, `deniedDomains` and
  `sandbox.autoAllowBashIfSandboxed: false`); `tests/test_plugin.py` repeats that list.
  Relaxations: none beyond the wrapper keys.

## session-audit redaction patterns

- Commit: 4749ba1 of session-audit, `src/session_audit/redact_patterns.toml`.
- File: `src/self_improve/secret_shapes.toml`, verbatim except that its header comment is prefixed with this tool's note (the pattern table itself is unchanged).
- Drift: `tests/test_secrets.py::test_shape_table_matches_the_pinned_hash` holds a SHA-256 of the canonical table. Refresh the hash only when you re-pin on purpose.

## session-audit

- Tag: v0.39.0 (the newest tag that ships these schemas). The fake `session-audit --version`
  prints 0.40.0. The tool's minimum version is 0.30.0 (v0.30.0, 2026-11-26, is the first release with `retro show --json` and `retro list` with `superseded`; v0.4.0 to v0.29.0 are stubs that exit 1).
- Files: `retro-list.json` (from `schemas/cli/retro-list.json`), `retro-show.json` (from
  `schemas/cli/retro-show.json`) and `session-audit-defs.json` (from `schemas/defs.json`).
- Relaxations ("tolerant copies"): a new `$id` under `self-improve/pinned/`, every
  `additionalProperties: false` becomes `true` so new fields are ignored, `$ref`s to
  `defs.json` are rewritten to `session-audit-defs.json`, and the descriptions say the copy is
  pinned and tolerant. Nothing else differs.
