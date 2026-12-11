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

On a Windows event loop without subprocess support (``SelectorEventLoop``, which psycopg's async
driver requires and the worker uses there), the same argv and environment run through
``subprocess.Popen`` with the pipes read by worker threads, under the same bounds.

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
import subprocess
import sys
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING, Final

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
        threaded: bool | None = None,
    ) -> None:
        """``threaded``: run git with ``subprocess.Popen`` and worker threads instead of the event
        loop's subprocess support. ``None`` (default) decides per call: threads only on a Windows
        event loop without subprocess support (the ``SelectorEventLoop`` psycopg requires, which
        the worker and api run on Windows).
        """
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
        self._threaded = threaded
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
        Raises ``ReadOnlyViolation`` (refused argv, nothing started), ``SourceTimeout``, or
        ``SourceUnavailable`` when no process could be started (with a safe code: error type and
        errno, never a path or an argument).
        """
        args = list(argv)
        self.check(args)
        try:
            self._home.mkdir(parents=True, exist_ok=True)
            self._hooks.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SourceUnavailable(
                f"git: the mirror cache is not writable ({_os_error_code(exc)})"
            ) from None
        env = self.environment(seconds=seconds, secret_config=secret_config)
        command = [self._git, *args]
        self.invocations += 1
        threaded = self._threaded if self._threaded is not None else not _loop_runs_subprocesses()
        if threaded:
            return await _run_threaded(command, self._repo_dir, env, seconds, output_cap)
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=self._repo_dir,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=sys.platform != "win32",
            )
        except OSError as exc:
            raise SourceUnavailable(
                f"git: the git process could not be started ({_os_error_code(exc)})"
            ) from None
        except NotImplementedError:
            raise SourceUnavailable(
                "git: the git process could not be started"
                " (NotImplementedError: the event loop cannot run subprocesses)"
            ) from None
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
        await _kill_tree(process.pid)
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    with contextlib.suppress(TimeoutError, ProcessLookupError):
        async with asyncio.timeout(_KILL_WAIT_SECONDS):
            await process.wait()


async def _kill_tree(pid: int) -> None:
    if sys.platform == "win32":
        # A blocking ``subprocess.run`` in a worker thread: works on every event loop, including
        # the SelectorEventLoop that cannot start subprocesses itself.
        await asyncio.to_thread(_taskkill_tree_blocking, pid)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)


def _taskkill_tree_blocking(pid: int) -> None:
    taskkill = shutil.which("taskkill")
    if taskkill is None:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(  # noqa: S603 - fixed argv, no shell
            [taskkill, "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_KILL_WAIT_SECONDS,
            check=False,
        )


# --- event loops without subprocess support (Windows SelectorEventLoop) -------------------------


def _loop_runs_subprocesses() -> bool:
    """``False`` on a Windows event loop other than the Proactor loop.

    The worker and api run on ``asyncio.SelectorEventLoop`` on Windows (psycopg's async driver
    requires it), and that loop raises ``NotImplementedError`` from ``create_subprocess_exec``.
    """
    if sys.platform == "win32":
        return isinstance(asyncio.get_running_loop(), asyncio.ProactorEventLoop)
    return True


def _os_error_code(exc: OSError) -> str:
    """A safe diagnostic code for an ``OSError``: type and errno only, never the path."""
    return f"{type(exc).__name__}, errno {exc.errno}"


def _start_popen(
    command: Sequence[str], cwd: Path, env: Mapping[str, str]
) -> subprocess.Popen[bytes]:
    """Start git (process creation only; it does not wait, so it may run on the event loop)."""
    try:
        return subprocess.Popen(  # noqa: S603 - fixed argv checked by GitCli.check, no shell
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=sys.platform != "win32",
        )
    except OSError as exc:
        raise SourceUnavailable(
            f"git: the git process could not be started ({_os_error_code(exc)})"
        ) from None


async def _run_threaded(
    command: Sequence[str], cwd: Path, env: Mapping[str, str], seconds: float, output_cap: int
) -> GitOutput:
    """``GitCli.run`` on ``subprocess.Popen``: pipes read by worker threads, same bounds."""
    process = _start_popen(command, cwd, env)
    stdout_pipe, stderr_pipe = process.stdout, process.stderr
    assert stdout_pipe is not None  # noqa: S101 - PIPE was requested
    assert stderr_pipe is not None  # noqa: S101 - PIPE was requested
    loop = asyncio.get_running_loop()
    stdout_job = loop.run_in_executor(None, _read_capped_blocking, stdout_pipe, output_cap)
    stderr_job = loop.run_in_executor(None, _drain_stderr_blocking, stderr_pipe)
    try:
        try:
            async with asyncio.timeout(seconds):
                stdout, truncated = await asyncio.shield(stdout_job)
                if truncated:
                    await _kill_popen(process)
                    return GitOutput(returncode=0, stdout=stdout, stderr=b"", truncated=True)
                stderr = await asyncio.shield(stderr_job)
                returncode = await asyncio.to_thread(process.wait)
        except TimeoutError:
            await _kill_popen(process)
            raise SourceTimeout("git: command exceeded its timeout") from None
        except BaseException:
            await _kill_popen(process)
            raise
    finally:
        # The readers end at EOF once git (and its helpers) exited; close the pipes only then
        # (closing a pipe another thread is blocked reading would block on its buffer lock).
        _, pending = await asyncio.wait({stdout_job, stderr_job}, timeout=_KILL_WAIT_SECONDS)
        if not pending:
            stdout_pipe.close()
            stderr_pipe.close()
    return GitOutput(returncode=returncode, stdout=stdout, stderr=stderr, truncated=False)


async def _kill_popen(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        await _kill_tree(process.pid)
        with contextlib.suppress(OSError):
            process.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        await asyncio.to_thread(process.wait, _KILL_WAIT_SECONDS)


def _read_capped_blocking(stream: IO[bytes], cap: int) -> tuple[bytes, bool]:
    """Read a pipe (unbuffered, whatever is available) up to ``cap`` bytes or EOF."""
    fd = stream.fileno()
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = os.read(fd, _READ_CHUNK)
        if not chunk:
            return b"".join(chunks), False
        if size + len(chunk) > cap:
            chunks.append(chunk[: cap - size])
            return b"".join(chunks), True
        chunks.append(chunk)
        size += len(chunk)


def _drain_stderr_blocking(stream: IO[bytes]) -> bytes:
    data, cut = _read_capped_blocking(stream, _STDERR_CAP)
    if cut:
        fd = stream.fileno()
        while os.read(fd, _READ_CHUNK):
            pass
    return data
