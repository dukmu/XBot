"""Expand the arguments of a user-invoked skill."""

import re

_ARGUMENT = re.compile(r"\$ARGUMENTS\b|\$[0-9]+")


def expand_arguments(body: str, arguments: str) -> str:
    words = arguments.split()

    def substitute(match: re.Match[str]) -> str:
        token = match[0][1:]
        if token in {"ARGUMENTS", "0"}:
            return arguments
        index = int(token)
        return words[index - 1] if 1 <= index <= len(words) else match[0]

    return _ARGUMENT.sub(substitute, body)
