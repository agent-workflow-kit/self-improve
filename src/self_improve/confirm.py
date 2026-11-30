"""The human confirmation of ``accept`` and ``undo`` (docs/interface.md, Review view).

The review, a one-line summary and the prompt are written to the controlling terminal and the
answer is read from it, through ``gateway.open_foreground_tty`` and nowhere else: never standard
input, a pipe or the environment, so ``yes | self-improve accept`` and a wrapper that feeds
answers cannot confirm. Without a terminal, or when this process is not the foreground job, the
exit is 13 ``needs_human``. The only confirmation is the line ``y`` (lowercase, then the line
end the terminal driver delivers); anything else, an end of file included, is ``declined``.

Everything written is ASCII: the review view escapes every untrusted string (``render``), and a
text that is not ASCII is a programming error, never written.
"""

from __future__ import annotations

from . import gateway
from .errors import CliError

ANSWER = "y\n"
"""The only line that confirms."""
MAX_ANSWER = 16
"""Characters read; a longer line cannot equal ``ANSWER`` and is declined."""
PROMPT = "Apply this change? Type y and press Enter to confirm, anything else declines: "
PROMPT_SENSITIVE = (
    "This target is SENSITIVE and you passed --allow-sensitive. Confirm only if you read the "
    "full diff above. Type y and press Enter to confirm, anything else declines: "
)


def _needs_human(plan_sha256: str) -> CliError:
    return CliError("needs_human.needs_human", plan_sha256=plan_sha256)


def ask(review: str, summary_line: str, *, plan_sha256: str, sensitive: bool) -> None:
    """Show ``review``, ``summary_line`` and the prompt on the terminal and require ``y``.

    Returns only on a confirmation. Raises exit 13 ``needs_human`` (no terminal, not the
    foreground job, or the terminal failed while writing or reading) and exit 20 ``declined``;
    both carry ``details.plan_sha256``. Nothing is held while waiting (the caller holds no lease).
    """
    text = review + summary_line + "\n" + (PROMPT_SENSITIVE if sensitive else PROMPT)
    if not text.isascii():
        raise ValueError("the confirmation text must be ASCII")
    try:
        tty = gateway.open_foreground_tty()
    except gateway.GatewayError:
        raise _needs_human(plan_sha256) from None
    with tty:
        try:
            tty.write(text)
            tty.flush()
            tty.discard_input()
            answer = tty.readline(MAX_ANSWER)
        except UnicodeError:
            raise CliError("refused.declined", plan_sha256=plan_sha256) from None
        except (OSError, ValueError):
            raise _needs_human(plan_sha256) from None
    if answer != ANSWER:
        raise CliError("refused.declined", plan_sha256=plan_sha256)
