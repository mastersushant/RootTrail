"""``GitConnector`` against ``ConnectorContractSuite`` (T062).

The stub backends are real: a temporary source repository built with the git CLI (``file://``
remote), and a small local HTTP server that answers 500, 401 (echoing the credential) or never
answers, for the failure scenarios. The guard is the production ``GitArgvGuard``.
"""

import http.server
import os
import shutil
import socket
import subprocess
import threading
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from roottrail_connectors.git import (
    SHELL_METACHARACTERS,
    GitCli,
    GitConnection,
    GitConnector,
)
from roottrail_connectors.spi import (
    ConnectionRef,
    Connector,
    ConnectorQuery,
    ExecutionContext,
    GitRecentChangesQuery,
    GitScope,
    QueryInvalid,
    ReadOnlyViolation,
    ResultStatus,
    ScopeViolation,
    ServiceScope,
    TimeRange,
)
from roottrail_connectors.testing.contract import (
    ConnectorContractSuite,
    ContractCase,
    ContractHarness,
    Scenario,
)
from roottrail_safety.policy import GitArgvGuard

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git CLI not installed")

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WINDOW = TimeRange(start=NOW - timedelta(hours=2), end=NOW)
REPO = "https://git.example/demo/podinfo"
CONNECTION = "git-demo"
BYTE_CAP = 1024
# Built at runtime so secret scanners do not flag this fake canary.
SECRET = "ghp" + "_Zx81kQ2mN4pL7vR9sT3wYc5Ub6Ad0Ef1Gh2"  # fake canary, not a credential

_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Dev One",
    "GIT_AUTHOR_EMAIL": "dev@example.invalid",
    "GIT_COMMITTER_NAME": "Dev One",
    "GIT_COMMITTER_EMAIL": "dev@example.invalid",
}


def _git(cwd: Path, *args: str, when: datetime | None = None) -> str:
    env = {**os.environ, **_GIT_ENV}
    if when is not None:
        stamp = when.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        env |= {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )
    return done.stdout


def make_source_repo(root: Path, commits: Sequence[tuple[datetime, str, str]]) -> Path:
    """A non-bare repository on ``main`` with one commit per ``(when, path, title)``."""
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    for index, (when, path, title) in enumerate(commits):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"change {index}\n" * (index + 1), encoding="utf-8")
        _git(root, "add", "--", path)
        _git(root, "commit", "-q", "--no-gpg-sign", "-m", title, when=when)
    return root


def _recent(count: int) -> list[tuple[datetime, str, str]]:
    return [
        (NOW - timedelta(minutes=10 * (count - i)), f"deploy/app-{i}.yaml", f"deploy change {i}")
        for i in range(count)
    ]


class _StubGitServer:
    """A threaded HTTP server standing in for a git host that fails in a chosen way."""

    def __init__(self) -> None:
        self.mode = "500"
        self.release = threading.Event()
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if stub.mode == "hang":
                    stub.release.wait(30)
                    return
                if stub.mode == "401":
                    body = f"invalid credentials: {SECRET}".encode()
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="git"')
                else:
                    body = f"internal error near {SECRET}".encode()
                    self.send_response(500)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/demo/podinfo.git"

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class GitHarness:
    secret = SECRET
    record_byte_cap = BYTE_CAP
    paged_total = 5
    not_applicable: Mapping[ContractCase, str] = {}

    def __init__(self, tmp: Path, stub: _StubGitServer) -> None:
        self._tmp = tmp
        self._stub = stub
        self._counter = 0
        self.guard = GitArgvGuard()
        self.connector: Connector = self._build(remote=self._source(_recent(1)).as_uri())

    def _source(self, commits: Sequence[tuple[datetime, str, str]]) -> Path:
        self._counter += 1
        return make_source_repo(self._tmp / f"src-{self._counter}", commits)

    def _build(self, *, remote: str, token: str | None = None) -> GitConnector:
        self._counter += 1
        self.git_connector = GitConnector(
            GitConnection(
                ref=ConnectionRef(name=CONNECTION, connector_type="git"),
                remote_url=remote,
                mirror_dir=self._tmp / f"mirror-{self._counter}",
                repo=REPO,
                allowed_protocols=("file", "http"),
                commit_link_template=REPO + "/commit/{sha}",
                web_url=REPO,
                http_token=SecretStr(token) if token else None,
                refresh_interval=timedelta(0),
                record_byte_cap=BYTE_CAP,
            ),
            self.guard,
            clock=lambda: NOW,
        )
        self.connector = self.git_connector
        return self.git_connector

    async def arrange(self, scenario: Scenario) -> ConnectorQuery:
        query = GitRecentChangesQuery(repo=REPO, range=WINDOW)
        match scenario:
            case Scenario.SUCCESS:
                self._build(remote=self._source(_recent(3)).as_uri())
            case Scenario.EMPTY:
                old = [(NOW - timedelta(hours=10), "README.md", "old change")]
                self._build(remote=self._source(old).as_uri())
            case Scenario.SERVER_ERROR:
                self._stub.mode = "500"
                self._build(remote=self._stub.url)
            case Scenario.UNREACHABLE:
                self._build(remote=f"http://127.0.0.1:{_closed_port()}/demo/podinfo.git")
            case Scenario.QUERY_ERROR:
                self._build(remote=self._source(_recent(2)).as_uri())
                query = GitRecentChangesQuery(repo=REPO, branch="release", range=WINDOW)
            case Scenario.SLOW:
                self._stub.mode = "hang"
                self._build(remote=self._stub.url)
            case Scenario.PAGED:
                self._build(remote=self._source(_recent(self.paged_total)).as_uri())
            case Scenario.OVERSIZED:
                commits = _recent(4)
                commits[3] = (commits[3][0], commits[3][1], "huge title " + "x" * (BYTE_CAP * 3))
                self._build(remote=self._source(commits).as_uri())
            case Scenario.SECRET_IN_ERROR:
                self._stub.mode = "401"
                self._build(remote=self._stub.url, token=SECRET)
        return query

    def context(
        self,
        *,
        timeout: timedelta = timedelta(seconds=30),
        max_results: int = 100,
        page_token: str | None = None,
    ) -> ExecutionContext:
        return ExecutionContext(
            investigation_id=uuid.UUID("0193f0a0-0000-7000-8000-000000000002"),
            scope=ServiceScope(
                service_key="podinfo",
                git=(
                    GitScope(
                        data_source=CONNECTION,
                        repo=REPO,
                        branches=("main", "release"),
                        paths=("deploy", "README.md"),
                    ),
                ),
            ),
            connection=ConnectionRef(name=CONNECTION, connector_type="git"),
            timeout=timeout,
            max_results=max_results,
            page_token=page_token,
        )

    def out_of_scope_queries(self) -> Sequence[ConnectorQuery]:
        return (
            GitRecentChangesQuery(repo="https://git.example/other/repo", range=WINDOW),
            GitRecentChangesQuery(repo=REPO, branch="feature-x", range=WINDOW),
            GitRecentChangesQuery(repo=REPO, paths=("src/secret.py",), range=WINDOW),
            GitRecentChangesQuery(repo=REPO, paths=("../outside",), range=WINDOW),
            GitRecentChangesQuery(repo=REPO, paths=("--output=x",), range=WINDOW),
            GitRecentChangesQuery(
                repo=REPO, range=TimeRange(start=NOW - timedelta(hours=48), end=NOW)
            ),
        )

    def wire_calls(self) -> int:
        return self.git_connector.cli.invocations

    async def attempt_forbidden_operation(self) -> None:
        await self.git_connector.cli.run(["push", "origin", "main"], seconds=5, output_cap=1024)


@pytest.fixture(scope="module")
def stub_server() -> Iterator[_StubGitServer]:
    stub = _StubGitServer()
    yield stub
    stub.close()


class TestGitConnectorContract(ConnectorContractSuite):
    @pytest.fixture
    def harness(self, tmp_path: Path, stub_server: _StubGitServer) -> Iterator[ContractHarness]:
        stub_server.release.clear()
        yield GitHarness(tmp_path, stub_server)
        stub_server.release.set()


# --- Git-specific cases --------------------------------------------------------------------------


@pytest.fixture
def harness(tmp_path: Path, stub_server: _StubGitServer) -> GitHarness:
    return GitHarness(tmp_path, stub_server)


async def test_success_records_carry_stats_links_and_window(harness: GitHarness) -> None:
    query = await harness.arrange(Scenario.SUCCESS)
    result = await harness.connector.execute(query, harness.context())
    assert result.status is ResultStatus.OK
    commits = [r for r in result.records if r.kind == "commit"]
    assert [c.title for c in commits] == ["deploy change 2", "deploy change 1", "deploy change 0"]
    for commit in commits:
        assert WINDOW.start <= commit.committed_at <= WINDOW.end
        assert commit.files_changed == 1
        assert commit.insertions >= 1
        assert commit.link == f"{REPO}/commit/{commit.sha}"
    assert result.executed_query.startswith("git --no-pager --literal-pathspecs log ")
    assert "refs/heads/main" in result.executed_query
    assert str(result.source_link).rstrip("/") == REPO


async def test_paths_limit_the_history(harness: GitHarness) -> None:
    commits = [*_recent(2), (NOW - timedelta(minutes=5), "README.md", "docs only")]
    harness._build(remote=harness._source(commits).as_uri())
    query = GitRecentChangesQuery(repo=REPO, paths=("README.md",), range=WINDOW)
    result = await harness.connector.execute(query, harness.context())
    assert [r.title for r in result.records if r.kind == "commit"] == ["docs only"]


async def test_non_allow_listed_subcommands_never_start_a_process(harness: GitHarness) -> None:
    cli = harness.git_connector.cli
    forbidden: list[list[str]] = [
        ["push", "origin", "main"],
        ["config", "core.hooksPath", "x"],
        ["clone", "https://git.example/x"],
        ["-c", "core.sshCommand=touch pwned", "log"],
        ["-C", "/etc", "log"],
        ["--git-dir=/tmp/x", "log"],
        ["fetch", "--upload-pack=touch pwned", "origin"],
        ["log", "--output=/tmp/pwned"],
        ["show", "HEAD:secrets.txt"],
        ["log", "--", "../outside"],
    ]
    for argv in forbidden:
        with pytest.raises(ReadOnlyViolation):
            await cli.run(argv, seconds=5, output_cap=1024)
    assert cli.invocations == 0


@pytest.mark.parametrize(
    "argument",
    ["main;rm -rf /", "main && echo", "$(id)", "`id`", "a|b", "x>y", "it's", 'a"b', "a\nb"],
)
async def test_shell_metacharacters_in_arguments_are_rejected(
    harness: GitHarness, argument: str
) -> None:
    cli = harness.git_connector.cli
    with pytest.raises(ReadOnlyViolation):
        await cli.run(["log", "--no-color", "--", argument], seconds=5, output_cap=1024)
    assert cli.invocations == 0


@pytest.mark.parametrize("path", ["deploy/a;b.yaml", "deploy/$(id)", "deploy/`id`", "deploy/a|b"])
async def test_shell_metacharacters_in_query_values_are_query_invalid(
    harness: GitHarness, path: str
) -> None:
    query = GitRecentChangesQuery(repo=REPO, paths=(path,), range=WINDOW)
    with pytest.raises(QueryInvalid):
        await harness.connector.execute(query, harness.context())
    assert harness.wire_calls() == 0


async def test_page_token_from_another_query_is_rejected(harness: GitHarness) -> None:
    query = await harness.arrange(Scenario.PAGED)
    first = await harness.connector.execute(query, harness.context(max_results=2))
    assert first.next_page_token is not None
    other = GitRecentChangesQuery(repo=REPO, paths=("deploy",), range=WINDOW)
    with pytest.raises(QueryInvalid):
        await harness.connector.execute(
            other, harness.context(max_results=2, page_token=first.next_page_token)
        )


async def test_query_for_another_repository_than_the_connection_is_scope_violation(
    harness: GitHarness,
) -> None:
    other = "https://git.example/demo/other"
    ctx = harness.context().model_copy(
        update={
            "scope": ServiceScope(
                service_key="podinfo",
                git=(GitScope(data_source=CONNECTION, repo=other, branches=("main",)),),
            )
        }
    )
    with pytest.raises(ScopeViolation):
        await harness.connector.execute(GitRecentChangesQuery(repo=other, range=WINDOW), ctx)
    assert harness.wire_calls() == 0


def test_environment_is_locked_down(tmp_path: Path) -> None:
    cli = GitCli(tmp_path / "mirror", GitArgvGuard(), allowed_protocols=("https",))
    env = cli.environment(seconds=5, secret_config={"http.extraHeader": "Authorization: x"})
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    pairs = {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert pairs["credential.helper"] == ""
    assert pairs["protocol.allow"] == "never"
    assert pairs["protocol.https.allow"] == "always"
    assert "protocol.file.allow" not in pairs
    assert pairs["core.hooksPath"].endswith("no-hooks")
    assert pairs["http.extraHeader"] == "Authorization: x"
    assert not any(key.startswith(("GIT_DIR", "GIT_WORK_TREE", "GIT_EXEC_PATH")) for key in env)


def test_remote_protocol_and_credentials_are_validated(tmp_path: Path) -> None:
    def build(remote: str, protocols: tuple[str, ...] = ("https", "ssh")) -> GitConnector:
        return GitConnector(
            GitConnection(
                ref=ConnectionRef(name=CONNECTION, connector_type="git"),
                remote_url=remote,
                mirror_dir=tmp_path / "m",
                allowed_protocols=protocols,
            ),
            GitArgvGuard(),
        )

    build("https://git.example/org/repo.git")
    build("git@git.example:org/repo.git")
    for bad in (
        "file:///srv/repo",
        "http://git.example/org/repo.git",
        "https://user:pw@git.example/org/repo.git",
        "/srv/repo",
        "ext::sh -c touch% pwned",
        '-uhttps://x"',
    ):
        with pytest.raises(ValueError):  # noqa: PT011 - any configuration error
            build(bad)


def test_metacharacter_set_covers_the_shell_operators() -> None:
    assert set(";&|$`<>") <= SHELL_METACHARACTERS
