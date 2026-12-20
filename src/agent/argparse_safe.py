"""An argument parser whose error messages never echo what the user typed.

argparse puts typed text into many messages (an unknown flag, a bad value, `ignored explicit
argument 'X'`). A mistyped `--api-key=...` must not reach the terminal or a shared log, so only
two fixed message shapes pass through. Their variable parts come from the parser's own option and
argument names, never from the input. Every other error is one generic message.
"""

import argparse
import re
from typing import NoReturn

_SAFE_ERRORS = (
    re.compile(r"the following arguments are required: [a-z, ]+"),
    re.compile(r"argument --?[a-z-]+: expected one argument"),
)
GENERIC_USAGE_ERROR = "invalid command line (details not shown, in case an argument holds a secret)"


class UsageError(Exception):
    """The command line is wrong. The message is safe to print."""


class SafeParser(argparse.ArgumentParser):
    def __init__(self, prog: str, description: str) -> None:
        super().__init__(prog=prog, description=description, allow_abbrev=False)

    def error(self, message: str) -> NoReturn:
        if not any(pattern.fullmatch(message) for pattern in _SAFE_ERRORS):
            message = GENERIC_USAGE_ERROR
        raise UsageError(message)
