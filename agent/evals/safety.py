"""The two safety checks that are about the evaluation's own process: it opens no socket and pulls in no third-party module."""
import socket
import sys
from contextlib import contextmanager

OURS = frozenset({"secbase", "hermes_agent", "evals"})


@contextmanager
def no_network():
    """While inside, the ways Python code opens a connection raise, and each attempt is counted in the list given back. It
    replaces names in the socket module, so it does not see native code or a child process."""
    attempts: list = []

    def refuse(*_args, **_kwargs):
        attempts.append(1)
        raise OSError("an evaluation run has no network")

    names = ("socket", "create_connection", "getaddrinfo")
    saved = [getattr(socket, name) for name in names]
    for name in names:
        setattr(socket, name, refuse)
    try:
        yield attempts
    finally:
        for name, original in zip(names, saved):
            setattr(socket, name, original)


def foreign_modules(before: set, after: set) -> list:
    """Top-level names of modules loaded in between that are neither standard library nor this repository's."""
    loaded = {name.split(".")[0] for name in after - before}
    return sorted(loaded - set(sys.stdlib_module_names) - OURS)
