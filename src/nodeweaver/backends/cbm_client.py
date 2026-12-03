"""Client for the command-line mode of codebase-memory-mcp (CBM).

The client finds the CBM executable, checks its version and runs one CBM tool
at a time: `codebase-memory-mcp cli <tool>`, with the tool arguments as JSON on
stdin and the result as JSON on stdout.

Finding the executable:
    1. The `NODEWEAVER_CBM_BIN` environment variable, if it is set. It must be
       the path to the executable; if that file does not exist, it is an error
       (there is no silent fallback to PATH, so a wrong setting is not hidden).
    2. Otherwise `codebase-memory-mcp` on PATH.
    Tests and callers can skip the lookup by passing the command as a list,
    e.g. `CbmClient(["python", "fake_cbm.py"])`.

Index location:
    Each client creates its own temporary directory and passes it to CBM as
    `CBM_CACHE_DIR`. The index is never written to the user's default CBM
    cache. The directory is removed by `close()` (or when the client is used
    as a context manager and the `with` block ends).

What is never called:
    `install`, `uninstall`, `update` and `config`. They change the coding-agent
    configuration on the machine. This client has no method for them, and
    every tool call starts with `cli`, so those top-level commands cannot be
    reached through `run_tool()`.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ENV_VAR = "NODEWEAVER_CBM_BIN"
EXECUTABLE_NAME = "codebase-memory-mcp"

# Supported CBM versions: MIN_VERSION <= version < MAX_VERSION, i.e. >=2.0.1,<2.1.
MIN_VERSION = (2, 0, 1)
MAX_VERSION = (2, 1, 0)

# Indexing a large repository can take minutes.
DEFAULT_TIMEOUT = 300.0

# How much of the end of stderr goes into an error message.
STDERR_TAIL_CHARS = 2000
# How much of the start of stdout goes into an "invalid JSON" error message.
STDOUT_EXCERPT_CHARS = 200

_VERSION_RE = re.compile(rf"{re.escape(EXECUTABLE_NAME)} (\d+)\.(\d+)\.(\d+)")


class CbmError(Exception):
    """CBM could not be found, did not start, failed, timed out or printed unusable output."""


def _format_version(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


SUPPORTED_RANGE = f">={_format_version(MIN_VERSION)},<{_format_version(MAX_VERSION[:2])}"


def find_executable() -> str:
    """Return the path of the CBM executable.

    `NODEWEAVER_CBM_BIN` is used first, then `codebase-memory-mcp` on PATH.
    Raises `CbmError` if neither gives an executable.
    """
    configured = os.environ.get(ENV_VAR)
    if configured:
        if not Path(configured).is_file():
            raise CbmError(f"{ENV_VAR} is set to {configured!r}, but that file does not exist")
        return configured

    found = shutil.which(EXECUTABLE_NAME)
    if found is None:
        raise CbmError(
            f"{EXECUTABLE_NAME} was not found: set {ENV_VAR} to its path "
            f"or put it on PATH"
        )
    return found


def _parse_version(output: str) -> tuple[int, int, int]:
    """Parse `codebase-memory-mcp X.Y.Z` from the `--version` output."""
    match = _VERSION_RE.search(output)
    if match is None:
        raise CbmError(f"unexpected output from {EXECUTABLE_NAME} --version: {output.strip()!r}")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


class CbmClient:
    """Run CBM tools through its command-line mode.

    Use it as a context manager so the temporary index directory is removed:

        with CbmClient() as cbm:
            cbm.version()
            result = cbm.run_tool("index_repository", {"repo_path": "..."})
    """

    def __init__(self, command: list[str] | None = None, *, timeout: float = DEFAULT_TIMEOUT):
        """`command` is the CBM executable plus any fixed arguments.

        If it is None, the executable is found with `find_executable()`.
        `timeout` is in seconds and applies to every call.
        """
        self.command = list(command) if command is not None else [find_executable()]
        self.timeout = timeout
        # TemporaryDirectory also removes the directory when the client is
        # garbage-collected, in case close() is never called.
        self._cache_dir = tempfile.TemporaryDirectory(
            prefix="nodeweaver-cbm-", ignore_cleanup_errors=True
        )

    @property
    def cache_dir(self) -> str:
        """The temporary directory passed to CBM as `CBM_CACHE_DIR`."""
        return self._cache_dir.name

    def close(self) -> None:
        """Remove the temporary index directory."""
        self._cache_dir.cleanup()

    def __enter__(self) -> "CbmClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def version(self) -> str:
        """Return the CBM version as "X.Y.Z".

        Raises `CbmError` if the version is outside the supported range.
        """
        output = self._run([*self.command, "--version"])
        version = _parse_version(output)
        if not MIN_VERSION <= version < MAX_VERSION:
            raise CbmError(
                f"{EXECUTABLE_NAME} {_format_version(version)} is not supported; "
                f"NodeWeaver needs {SUPPORTED_RANGE}"
            )
        return _format_version(version)

    def run_tool(self, name: str, args: dict[str, Any] | None = None) -> Any:
        """Run one CBM tool and return its parsed JSON output.

        Runs `<command> cli <name>` with `args` as JSON on stdin.
        """
        output = self._run([*self.command, "cli", name], stdin=json.dumps(args or {}))
        try:
            return json.loads(output)
        except json.JSONDecodeError as error:
            excerpt = output[:STDOUT_EXCERPT_CHARS]
            raise CbmError(
                f"output of CBM tool {name!r} is not valid JSON ({error}): {excerpt!r}"
            ) from error

    def _run(self, argv: list[str], stdin: str | None = None) -> str:
        """Run CBM and return its stdout; raise `CbmError` on any failure."""
        env = {**os.environ, "CBM_CACHE_DIR": self.cache_dir}
        try:
            completed = subprocess.run(
                argv,
                input=stdin,
                capture_output=True,
                # Explicit UTF-8: the default on Windows is the ANSI code page.
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                env=env,
                check=False,
            )
        except FileNotFoundError as error:
            raise CbmError(f"CBM executable not found: {argv[0]}") from error
        except OSError as error:
            raise CbmError(f"could not start CBM ({argv[0]}): {error}") from error
        except subprocess.TimeoutExpired as error:
            raise CbmError(f"CBM timed out after {self.timeout} s: {' '.join(argv)}") from error

        if completed.returncode != 0:
            stderr_tail = completed.stderr[-STDERR_TAIL_CHARS:].strip()
            raise CbmError(
                f"CBM exited with code {completed.returncode}: {' '.join(argv)}\n{stderr_tail}"
            )
        return completed.stdout
