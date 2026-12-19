"""Child-side launcher for run_python. Runs as `python -I _launcher.py <code file> <cpu seconds>`.

It sets resource limits in the child, then runs the code. Doing this here, not in `preexec_fn`,
keeps the parent free of the thread-safety problems `preexec_fn` has. Standard library only.
"""

import resource
import runpy
import sys

FILE_SIZE_LIMIT = 10_000_000  # bytes a single write may grow a file to
OPEN_FILES_LIMIT = 256
ADDRESS_SPACE_LIMIT = 4 * 1024**3  # enforced on Linux, often ignored on macOS


def _limit(name: str, value: int) -> None:
    """Lower both the soft and hard limit, so the code cannot raise it back.

    An unprivileged process cannot raise a hard limit once it is lowered.
    """
    kind = getattr(resource, name, None)
    if kind is None:
        return
    try:
        _, hard = resource.getrlimit(kind)
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(kind, (value, value))
    except (ValueError, OSError):
        pass  # the OS refused this limit; the wall-clock timeout still applies


def main() -> None:
    code_file, cpu_seconds = sys.argv[1], int(sys.argv[2])
    _limit("RLIMIT_CPU", cpu_seconds)
    _limit("RLIMIT_FSIZE", FILE_SIZE_LIMIT)
    _limit("RLIMIT_NOFILE", OPEN_FILES_LIMIT)
    _limit("RLIMIT_AS", ADDRESS_SPACE_LIMIT)
    sys.argv = [code_file]
    runpy.run_path(code_file, run_name="__main__")


main()
