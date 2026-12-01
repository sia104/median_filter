"""Interactive confirmation for decisions that only a human may make.

A human decision is recorded only after a fresh random challenge is typed back
on the process's controlling terminal (``/dev/tty``). Standard input, arguments
and environment variables are never accepted as confirmation, so an agent
cannot record a human decision by assertion. A process without a controlling
terminal (the normal case for agent tool calls) is refused.

Enforcement level: procedural. An agent that deliberately allocates its own
pseudo-terminal can still answer the challenge; preventing that is the job of
the sandbox (delivery step 3) and detecting it is the job of ``asf audit``.
"""

from __future__ import annotations

import os
import secrets

TTY_PATH = "/dev/tty"
PROVENANCE = "interactive-tty-challenge"
MAX_ANSWER_BYTES = 256


class HumanConfirmationError(RuntimeError):
    """A human decision could not be confirmed interactively."""


def confirm_human(summary: str) -> dict[str, str]:
    """Show ``summary`` on the terminal and require the challenge to be typed."""
    challenge = secrets.token_hex(3)
    try:
        descriptor = os.open(TTY_PATH, os.O_RDWR | os.O_NOCTTY)
    except OSError as error:
        raise HumanConfirmationError(
            "human decisions require an interactive terminal; run this command "
            "yourself in a terminal (agents cannot record human decisions)"
        ) from error
    try:
        prompt = f"{summary}\nType {challenge} to confirm, anything else to cancel: "
        os.write(descriptor, prompt.encode("utf-8", "replace"))
        received = bytearray()
        while len(received) < MAX_ANSWER_BYTES:
            chunk = os.read(descriptor, 1)
            if not chunk or chunk in (b"\n", b"\r"):
                break
            received.extend(chunk)
    except OSError as error:
        raise HumanConfirmationError("the terminal could not be read") from error
    finally:
        os.close(descriptor)
    answer = received.decode("utf-8", "replace").strip()
    if answer != challenge:
        raise HumanConfirmationError(
            "human confirmation did not match; nothing recorded"
        )
    return {"actor": "human", "provenance": PROVENANCE}
