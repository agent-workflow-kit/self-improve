"""`live` and `process` tests are deselected by default (run them with `-m live` / `-m process`)."""

import pytest


@pytest.mark.live
def test_live_tests_are_deselected_by_default() -> None:
    pytest.fail("a live test ran in the default selection")


@pytest.mark.process
def test_process_tests_are_deselected_by_default() -> None:
    pytest.fail("a process test ran in the default selection")
