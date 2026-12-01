.PHONY: verify test lint fmt fmt-check typecheck mdlint live

verify: lint fmt-check typecheck test mdlint

test:
	uv run pytest

lint:
	uv run ruff check .

fmt:
	uv run ruff format .

fmt-check:
	uv run ruff format --check .

typecheck:
	uv run pyright

mdlint:
	uv run pymarkdown --config .pymarkdown.json scan -r --respect-gitignore .

# BILLED and HUMAN-ONLY (issues #30 and #42): runs the real claude-session, session-audit and a
# cheap model. Never part of `verify`, never run in CI or by an agent. Refuses to start unless
# the opt-in variable and a login variable are set by the person (see docs/live-suite.md).
live:
	@echo "make live: BILLED live suite, see docs/live-suite.md"
	uv run python -m tests.livegate
	uv run pytest -m live -s -rs tests/test_live_draft.py tests/test_live_suite.py tests/test_live_race.py tests/test_hook_payloads.py
