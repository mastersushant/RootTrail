"""The git connector on every event loop the app runs on, with a ``file:///`` remote.

Regression: on Windows the worker runs on ``asyncio.SelectorEventLoop`` (psycopg's async driver
requires it), whose ``create_subprocess_exec`` raises ``NotImplementedError``; the first live RCA
recorded ``git.recent_changes: source unavailable (NotImplementedError)``. ``GitCli`` now falls
back to ``subprocess.Popen`` plus worker threads there. These tests run the connector on the
selector loop (that fallback on Windows, the loop's own subprocess support on Linux) and force the
threaded runner on every platform, and pin the safe failure reasons in error messages.
"""

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from roottrail_connectors.git import GitCli, GitConnection, GitConnector
from roottrail_connectors.git import git_cli as git_cli_module
from roottrail_connectors.spi import (
    ConnectionRef,
    ConnectorResult,
    ExecutionContext,
    GitRecentChangesQuery,
    GitScope,
    QueryInvalid,
    ResultStatus,
    ServiceScope,
    SourceTimeout,
    SourceUnavailable,
    TimeRange,
)
from roottrail_safety.policy import GitArgvGuard

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git CLI not installed")

NOW = datetime.now(UTC).replace(microsecond=0)
WINDOW = TimeRange(start=NOW - timedelta(hours=2), end=NOW)
CONNECTION = "demo-repo"

_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Dev One",
    "GIT_AUTHOR_EMAIL": "dev@example.invalid",
    "GIT_COMMITTER_NAME": "Dev One",
    "GIT_COMMITTER_EMAIL": "dev@example.invalid",
}

TITLES = ["deploy(podinfo): enable the new path", "revert(podinfo): roll back", "docs only"]


def _git(cwd: Path, *args: str, when: datetime | None = None) -> None:
    env = {**os.environ, **_GIT_ENV}
    if when is not None:
        stamp = when.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        env |= {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


@pytest.fixture(scope="module")
def source_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """``main`` with two commits under ``deploy/`` and one outside it, all in the window."""
    root = tmp_path_factory.mktemp("demo-repo")
    _git(root, "init", "-q", "-b", "main")
    for index, (path, title) in enumerate(
        [("deploy/app.yaml", TITLES[0]), ("deploy/app.yaml", TITLES[1]), ("README.md", TITLES[2])]
    ):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(f"change {index}\n", encoding="utf-8")
        _git(root, "add", "--", path)
        _git(
            root,
            "commit",
            "-q",
            "--no-gpg-sign",
            "-m",
            title,
            when=NOW - timedelta(minutes=30 - index),
        )
    return root


def _file_url(path: Path) -> str:
    """The form the local stack uses: ``'file:///' + path`` with forward slashes.

    ``file:///C:/Users/...`` on Windows, ``file:///tmp/...`` on Linux.
    """
    return "file:///" + path.resolve().as_posix().lstrip("/")


def _connector(remote: str, mirror: Path) -> GitConnector:
    return GitConnector(
        GitConnection(
            ref=ConnectionRef(name=CONNECTION, connector_type="git"),
            remote_url=remote,
            mirror_dir=mirror,
            allowed_protocols=("file",),
            refresh_interval=timedelta(0),
        ),
        GitArgvGuard(),
    )


def _context(repo: str, *, timeout: timedelta = timedelta(seconds=30)) -> ExecutionContext:
    return ExecutionContext(
        investigation_id=uuid.uuid4(),
        scope=ServiceScope(
            service_key="podinfo",
            git=(
                GitScope(data_source=CONNECTION, repo=repo, branches=("main",), paths=("deploy",)),
            ),
        ),
        connection=ConnectionRef(name=CONNECTION, connector_type="git"),
        timeout=timeout,
        max_results=100,
    )


def _run_on(loop_kind: str, coro: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    factory = {"selector": asyncio.SelectorEventLoop, "default": None}[loop_kind]
    return asyncio.run(coro(), loop_factory=factory)


async def _recent_changes(remote: str, mirror: Path) -> ConnectorResult:
    connector = _connector(remote, mirror)
    query = GitRecentChangesQuery(repo=remote, paths=("deploy",), range=WINDOW)
    return await connector.execute(query, _context(remote))


def _titles(result: ConnectorResult) -> list[str]:
    return [r.title for r in result.records if r.kind == "commit"]


@pytest.fixture
def force_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``GitCli`` take the threaded runner on any platform and loop."""
    monkeypatch.setattr(git_cli_module, "_loop_runs_subprocesses", lambda: False)


@pytest.mark.parametrize("loop_kind", ["selector", "default"])
def test_recent_changes_from_a_file_url_on_each_event_loop(
    loop_kind: str, source_repo: Path, tmp_path: Path
) -> None:
    remote = _file_url(source_repo)
    if sys.platform == "win32":
        assert remote.startswith("file:///")
        assert remote[9] == ":"  # file:///C:/...
    result = _run_on(loop_kind, lambda: _recent_changes(remote, tmp_path / "mirror"))
    assert result.status is ResultStatus.OK
    assert _titles(result) == [TITLES[1], TITLES[0]]


def test_recent_changes_through_the_threaded_runner(
    force_threads: None, source_repo: Path, tmp_path: Path
) -> None:
    remote = _file_url(source_repo)
    result = _run_on("default", lambda: _recent_changes(remote, tmp_path / "mirror"))
    assert _titles(result) == [TITLES[1], TITLES[0]]


def test_threaded_runner_caps_output(
    force_threads: None, source_repo: Path, tmp_path: Path
) -> None:
    async def scenario() -> git_cli_module.GitOutput:
        connector = _connector(_file_url(source_repo), tmp_path / "mirror")
        await connector.health_check(ConnectionRef(name=CONNECTION, connector_type="git"))
        return await connector.cli.run(
            ["log", "--no-color", "--end-of-options", "refs/heads/main"], seconds=30, output_cap=64
        )

    output = _run_on("default", scenario)
    assert output.truncated
    assert len(output.stdout) == 64


@pytest.fixture
def silent_server() -> Iterator[int]:
    """A TCP port that accepts connections and never answers (a hung git host)."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                accepted.append(server.accept()[0])
            except OSError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    thread.join(5)
    for conn in accepted:
        conn.close()
    server.close()


@pytest.mark.parametrize("loop_kind", ["selector", "default"])
def test_a_hung_fetch_is_killed_on_each_event_loop(
    loop_kind: str, silent_server: int, tmp_path: Path
) -> None:
    remote = f"http://127.0.0.1:{silent_server}/demo.git"

    async def scenario() -> None:
        connector = GitConnector(
            GitConnection(
                ref=ConnectionRef(name=CONNECTION, connector_type="git"),
                remote_url=remote,
                mirror_dir=tmp_path / "mirror",
                allowed_protocols=("http",),
            ),
            GitArgvGuard(),
        )
        query = GitRecentChangesQuery(repo=remote, paths=("deploy",), range=WINDOW)
        await connector.execute(query, _context(remote, timeout=timedelta(seconds=2)))

    started = datetime.now(UTC)
    with pytest.raises(SourceTimeout):
        _run_on(loop_kind, scenario)
    assert datetime.now(UTC) - started < timedelta(seconds=15)


# --- safe, diagnosable failure messages --------------------------------------------------------


@pytest.mark.parametrize("loop_kind", ["selector", "default"])
def test_a_missing_git_executable_names_the_error_type(loop_kind: str, tmp_path: Path) -> None:
    missing = str(tmp_path / "no-such-git.exe")
    cli = GitCli(tmp_path / "mirror", GitArgvGuard(), git_executable=missing)

    async def scenario() -> None:
        await cli.run(["rev-parse", "--verify", "--quiet", "--end-of-options", "refs/heads/main"],
                      seconds=5, output_cap=1024)  # fmt: skip

    with pytest.raises(SourceUnavailable) as caught:
        _run_on(loop_kind, scenario)
    assert "FileNotFoundError" in caught.value.message
    assert "errno 2" in caught.value.message
    assert "no-such-git" not in caught.value.message  # never the path


def test_an_unreachable_remote_reports_a_network_reason(tmp_path: Path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    remote = f"http://127.0.0.1:{port}/demo.git"

    async def scenario() -> None:
        connector = GitConnector(
            GitConnection(
                ref=ConnectionRef(name=CONNECTION, connector_type="git"),
                remote_url=remote,
                mirror_dir=tmp_path / "mirror",
                allowed_protocols=("http",),
            ),
            GitArgvGuard(),
        )
        query = GitRecentChangesQuery(repo=remote, paths=("deploy",), range=WINDOW)
        await connector.execute(query, _context(remote))

    with pytest.raises(SourceUnavailable) as caught:
        _run_on("default", scenario)
    assert caught.value.message.startswith("git: fetch from the remote failed (exit ")
    assert caught.value.message.endswith(", reason network)")
    assert str(port) not in caught.value.message


def test_a_missing_file_remote_is_query_invalid(tmp_path: Path) -> None:
    remote = _file_url(tmp_path / "does-not-exist")
    with pytest.raises(QueryInvalid):
        _run_on("default", lambda: _recent_changes(remote, tmp_path / "mirror"))
