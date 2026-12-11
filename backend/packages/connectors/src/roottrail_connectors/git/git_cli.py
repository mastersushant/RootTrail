"""Strict, allow-listed git CLI subprocess wrapper (research R15, connector-spi.md C7).

Every invocation:

* is checked first by the injected ``ArgvGuard`` (``roottrail_safety.policy.GitArgvGuard``) and by
  this module's own argument check (no shell metacharacters, no NUL/newlines), so a refused argv
  never becomes a process;
* runs ``git`` with a fixed argv (never a shell), ``cwd`` set to the bare mirror, ``stdin`` closed,
  and a minimal environment: ``GIT_CONFIG_NOSYSTEM=1``, an empty global config, a private ``HOME``,
  ``GIT_TERMINAL_PROMPT=0``, a protocol allow-list (``GIT_ALLOW_PROTOCOL``), hooks and credential
  helpers disabled, no replace objects, no optional locks;
* is bounded by a timeout and an output cap; on seconds, cancellation or an exceeded cap the process
  is killed.

Credentials (an HTTP ``Authorization`` header for ``fetch``) are passed through
``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n`` environment variables, never on the
command line, and never appear in an exception or a log record.

``subprocess`` is imported only in ``roottrail_connectors.git`` (import-linter contract
``r21-2-subprocess``).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from roottrail_connectors.spi import ReadOnlyViolation, SourceTimeout, SourceUnavailable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from roottrail_connectors.spi import ArgvGuard

__all__ = [
    "DEFAULT_ALLOWED_PROTOCOLS",
    "SHELL_METACHARACTERS",
    "GitCli",
    "GitOutput",
]

DEFAULT_ALLOWED_PROTOCOLS: Final = ("https", "ssh")
"""``GIT_ALLOW_PROTOCOL`` unless a connection widens it (``file`` for the local demo stack)."""

SHELL_METACHARACTERS: Final = frozenset(";&|$`<>!\"'\\\n\r\x00")
"""Refused in every argv element. No shell ever runs, so this is defence in depth against an
argument that only makes sense to a shell (and against argv smuggled into logs or links)."""

_KNOWN_PROTOCOLS: Final = frozenset({"https", "ssh", "file", "http", "git"})
_STDERR_CAP: Final = 64 * 1024
_KILL_WAIT_SECONDS: Final = 2.0
_READ_CHUNK: Final = 64 * 1024

# Environment variables passed through from the worker's own environment (everything else is
# dropped, so a stray GIT_* or proxy variable in the pod cannot change git's behaviour).
_PASSTHROUGH_ENV: Final = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "GIT_SSL_CAINFO",
)


@dataclass(frozen=True, slots=True)
class GitOutput:
    """Captured result of one git invocation (stdout is capped; stderr is never surfaced)."""

    returncode: int
    stdout: bytes
    stderr: bytes = field(repr=False)
    truncated: bool


class GitCli:
    """Runs allow-listed git commands in one repository directory (the bare mirror)."""

    def __init__(
        self,
        repo_dir: Path,
        guard: ArgvGuard,
        *,
        allowed_protocols: Sequence[str] = DEFAULT_ALLOWED_PROTOCOLS,
        git_executable: str | None = None,
        ssh_command: str | None = None,
    ) -> None:
        protocols = tuple(dict.fromkeys(p.strip().lower() for p in allowed_protocols))
        if not protocols or any(p not in _KNOWN_PROTOCOLS for p in protocols):
            msg = "allowed_protocols must be a non-empty subset of https, ssh, file, http, git"
            raise ValueError(msg)
        executable = git_executable or shutil.which("git")
        if executable is None:
            msg = "the git executable was not found on PATH"
            raise ValueError(msg)
        self._repo_dir = repo_dir
        self._guard = guard
        self._protocols = protocols
        self._git = executable
        self._ssh_command = ssh_command
        self._home = repo_dir.parent / f".{repo_dir.name}-home"
        self._hooks = self._home / "no-hooks"
        self.invocations = 0
        """Processes started so far (the contract tests' ``wire_calls``)."""

    @property
    def repo_dir(self) -> Path:
        return self._repo_dir

    @property
    def allowed_protocols(self) -> tuple[str, ...]:
        return self._protocols

    def check(self, argv: Sequence[str]) -> None:
        """Raise ``ReadOnlyViolation`` unless ``argv`` may run (guard + argument check)."""
        self._guard.check(argv)
        for arg in argv:
            if not arg or any(ch in SHELL_METACHARACTERS for ch in arg):
                sub = next((a for a in argv if not a.startswith("-")), "?")
                raise ReadOnlyViolation(
                    "git: argument contains a shell metacharacter or is empty",
                    operation=f"git {sub}"[:60],
                )

    async def run(
        self,
        argv: Sequence[str],
        *,
        seconds: float,
        output_cap: int,
        secret_config: Mapping[str, str] | None = None,
    ) -> GitOutput:
        """Run ``git <argv>`` in the repository; ``argv`` excludes the ``git`` executable itself.

        ``secret_config`` entries become ``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n`` for this one
        process (e.g. ``http.extraHeader``); they are never logged or put in an exception.
        Raises ``ReadOnlyViolation`` (refused argv, nothing started) or ``SourceTimeout``.
        """
        args = list(argv)
        self.check(args)
        self._home.mkdir(parents=True, exist_ok=True)
        self._hooks.mkdir(parents=True, exist_ok=True)
        env = self.environment(seconds=seconds, secret_config=secret_config)
        self.invocations += 1
        try:
            process = await asyncio.create_subprocess_exec(
                self._git,
                *args,
                cwd=self._repo_dir,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=sys.platform != "win32",
            )
        except OSError:
            raise SourceUnavailable("git: the git process could not be started") from None
        try:
            async with asyncio.timeout(seconds):
                stdout, stderr, truncated = await _collect(process, output_cap)
                returncode = await process.wait()
        except TimeoutError:
            await _kill(process)
            raise SourceTimeout("git: command exceeded its timeout") from None
        except BaseException:
            await _kill(process)
            raise
        if truncated:
            await _kill(process)
            returncode = 0
        return GitOutput(returncode=returncode, stdout=stdout, stderr=stderr, truncated=truncated)

    def environment(
        self, *, seconds: float, secret_config: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """The complete process environment (exposed for tests; holds secrets when given)."""
        env = {key: os.environ[key] for key in _PASSTHROUGH_ENV if key in os.environ}
        low_speed_time = str(max(1, int(seconds) + 1))
        config: list[tuple[str, str]] = [
            ("core.hooksPath", self._hooks.as_posix()),
            ("core.fsmonitor", "false"),
            ("credential.helper", ""),
            ("protocol.allow", "never"),
            *((f"protocol.{p}.allow", "always") for p in self._protocols),
            ("http.lowSpeedLimit", "1000"),
            ("http.lowSpeedTime", low_speed_time),
            ("core.askPass", ""),
            ("gc.auto", "0"),
            ("maintenance.auto", "false"),
            ("fetch.writeCommitGraph", "false"),
        ]
        if secret_config:
            config.extend(secret_config.items())
        env.update(
            {
                "HOME": str(self._home),
                "USERPROFILE": str(self._home),
                "XDG_CONFIG_HOME": str(self._home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ALLOW_PROTOCOL": ":".join(self._protocols),
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_PAGER": "cat",
                "GIT_ASKPASS": "",
                "SSH_ASKPASS": "",
                "GIT_CONFIG_COUNT": str(len(config)),
            }
        )
        for index, (key, value) in enumerate(config):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        if self._ssh_command is not None:
            env["GIT_SSH_COMMAND"] = self._ssh_command
        return env


async def _collect(
    process: asyncio.subprocess.Process, output_cap: int
) -> tuple[bytes, bytes, bool]:
    """Read stdout up to ``output_cap`` bytes and stderr up to a fixed cap, concurrently."""
    assert process.stdout is not None  # noqa: S101 - PIPE was requested
    assert process.stderr is not None  # noqa: S101 - PIPE was requested

    async def read_capped(stream: asyncio.StreamReader, cap: int) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = await stream.read(_READ_CHUNK)
            if not chunk:
                return b"".join(chunks), False
            if size + len(chunk) > cap:
                chunks.append(chunk[: cap - size])
                return b"".join(chunks), True
            chunks.append(chunk)
            size += len(chunk)

    async def drain_stderr(stream: asyncio.StreamReader) -> bytes:
        data, cut = await read_capped(stream, _STDERR_CAP)
        if cut:
            while await stream.read(_READ_CHUNK):
                pass
        return data

    stderr_task = asyncio.ensure_future(drain_stderr(process.stderr))
    try:
        stdout, truncated = await read_capped(process.stdout, output_cap)
        if truncated:
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task
            return stdout, b"", True
        stderr = await stderr_task
    except BaseException:
        stderr_task.cancel()
        raise
    return stdout, stderr, False


async def _kill(process: asyncio.subprocess.Process) -> None:
    """Kill git and its helpers (``git-remote-https``, ``ssh``), which hold the pipes open.

    POSIX: git runs in its own session, so the whole process group is killed. Windows (developer
    machines only): ``taskkill /T`` ends the process tree.
    """
    if process.returncode is None:
        if sys.platform == "win32":
            await _taskkill_tree(process.pid)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    with contextlib.suppress(TimeoutError, ProcessLookupError):
        async with asyncio.timeout(_KILL_WAIT_SECONDS):
            await process.wait()


async def _taskkill_tree(pid: int) -> None:
    taskkill = shutil.which("taskkill")
    if taskkill is None:
        return
    with contextlib.suppress(OSError, TimeoutError):
        killer = await asyncio.create_subprocess_exec(
            taskkill,
            "/F",
            "/T",
            "/PID",
            str(pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with asyncio.timeout(_KILL_WAIT_SECONDS):
            await killer.wait()
