"""Git connector: recent changes from a read-only bare mirror through the strict git CLI wrapper.

``GIT_RECENT_CHANGES``: ``git log --numstat`` over the configured branches in the look-back window
(committer date), optionally limited to paths, with commit links to the hosting UI.

The mirror lives on an ephemeral volume (``GitConnection.mirror_dir``). It is created by writing a
minimal bare repository layout (no ``git init`` or ``git clone``: neither is on the allow-list) and
refreshed with ``git fetch`` from the configured remote at most every ``refresh_interval``.
dulwich was rejected (research R15/R25).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import posixpath
import re
import shlex
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit, urlunsplit

from pydantic import AnyUrl, SecretStr, ValidationError

from roottrail_connectors.git.git_cli import (
    DEFAULT_ALLOWED_PROTOCOLS,
    SHELL_METACHARACTERS,
    GitCli,
    GitOutput,
)
from roottrail_connectors.spi import (
    Capability,
    Commit,
    ConnectionRef,
    ConnectorError,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    GitRecentChangesQuery,
    HealthStatus,
    QueryInvalid,
    ResultStatus,
    ScopeViolation,
    SourceRejected,
    SourceUnavailable,
    check_query_scope,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from roottrail_connectors.spi import ArgvGuard

__all__ = [
    "GIT_RECORD_BYTE_CAP",
    "MAX_COMMITS",
    "GitConnection",
    "GitConnector",
]

GIT_RECORD_BYTE_CAP: Final = 2048
"""Default per-record cap on the serialised ``Commit`` size in bytes (C8)."""
MAX_COMMITS: Final = 1000
"""Hard cap on commits read per query (``--max-count``); more → ``PARTIAL``."""
LOG_OUTPUT_CAP: Final = 4 * 1024 * 1024
"""Hard cap on ``git log`` stdout in bytes; more → ``PARTIAL``."""
_SMALL_OUTPUT_CAP: Final = 64 * 1024

_RECORD_SEP: Final = "\x1e"
_FIELD_SEP: Final = "\x1f"
# %x1e/%x1f are expanded by git; the format itself holds no shell metacharacter.
_LOG_FORMAT: Final = "--format=%x1e%H%x1f%an%x1f%cI%x1f%s%x1f"
_CURSOR_PREFIX: Final = "git1."
_SCP_LIKE = re.compile(r"^(?P<user>[A-Za-z0-9._-]+)@(?P<host>[A-Za-z0-9.-]+):(?P<path>[^:]+)$")


@dataclass(frozen=True, slots=True)
class GitConnection:
    """One configured git connection (Helm ``roottrail.connectors.connections.<name>``).

    ``repo`` is the identifier ``GitScope.repo`` and ``GitRecentChangesQuery.repo`` name (by
    default the remote URL). Credentials: ``http_token`` (sent as an HTTP Basic ``Authorization``
    header through the environment, never in the URL or argv) or an ``ssh_command`` using a mounted
    read-only deploy key.
    """

    ref: ConnectionRef
    remote_url: str
    mirror_dir: Path
    repo: str | None = None
    allowed_protocols: tuple[str, ...] = DEFAULT_ALLOWED_PROTOCOLS
    commit_link_template: str | None = None
    """E.g. ``https://git.example/org/repo/-/commit/{sha}``."""
    web_url: str | None = None
    """Repository UI link (``ConnectorResult.source_link``); derived from the remote if unset."""
    http_username: str = "x-access-token"
    http_token: SecretStr | None = field(default=None, repr=False)
    ssh_command: str | None = None
    refresh_interval: timedelta = timedelta(seconds=60)
    record_byte_cap: int = GIT_RECORD_BYTE_CAP

    @property
    def repo_id(self) -> str:
        return self.repo or self.remote_url


def _normalise_repo(repo: str) -> str:
    return repo.strip().rstrip("/").removesuffix(".git")


def _remote_protocol(url: str) -> str:
    if _SCP_LIKE.fullmatch(url):
        return "ssh"
    scheme = urlsplit(url).scheme.lower()
    if not scheme or len(scheme) == 1:  # a bare path or a Windows drive letter
        msg = "the remote must be a URL (use file:// for a local repository)"
        raise ValueError(msg)
    return scheme


def _validate_remote(url: str, allowed: Sequence[str]) -> None:
    if any(ch in url for ch in '\n\r\x00"\\') or url.startswith("-"):
        msg = "the remote URL contains a forbidden character"
        raise ValueError(msg)
    protocol = _remote_protocol(url)
    if protocol not in allowed:
        msg = f"remote protocol {protocol!r} is not in the allowed protocols"
        raise ValueError(msg)
    parts = urlsplit(url)
    if protocol in {"https", "http"} and (parts.password or parts.username):
        msg = "credentials in the remote URL are refused; use the connection Secret"
        raise ValueError(msg)


def _default_link(url: str) -> str:
    scp = _SCP_LIKE.fullmatch(url)
    if scp:
        return f"ssh://{scp['user']}@{scp['host']}/{scp['path'].lstrip('/')}"
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    path = parts.path.removesuffix(".git") if parts.scheme in {"https", "http"} else parts.path
    return urlunsplit((parts.scheme, host, path, "", ""))


class GitConnector:
    """``Connector`` for ``git`` (``GIT_RECENT_CHANGES``)."""

    def __init__(
        self,
        connection: GitConnection,
        guard: ArgvGuard,
        *,
        clock: Callable[[], datetime] | None = None,
        git_executable: str | None = None,
    ) -> None:
        _validate_remote(connection.remote_url, connection.allowed_protocols)
        if connection.record_byte_cap < 512:
            msg = "record_byte_cap must be at least 512 bytes"
            raise ValueError(msg)
        self._connection = connection
        self._cli = GitCli(
            connection.mirror_dir,
            guard,
            allowed_protocols=connection.allowed_protocols,
            git_executable=git_executable,
            ssh_command=connection.ssh_command,
        )
        self._clock = clock or (lambda: datetime.now(UTC))
        self._refresh_lock = asyncio.Lock()
        self._last_refresh: datetime | None = None
        self._layout_written = False

    @property
    def type(self) -> str:
        return "git"

    @property
    def capabilities(self) -> frozenset[Capability]:
        return frozenset({Capability.GIT_RECENT_CHANGES})

    @property
    def cli(self) -> GitCli:
        """The guarded git wrapper (every call goes through the ``ArgvGuard``)."""
        return self._cli

    # -- Connector ------------------------------------------------------------------------------

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        if not isinstance(query, GitRecentChangesQuery):
            raise QueryInvalid(f"git: capability {query.capability.value} is not served")
        check_query_scope(query, ctx, self._clock())
        if _normalise_repo(query.repo) != _normalise_repo(self._connection.repo_id):
            raise ScopeViolation("query outside the service scope: repository not served here")
        _check_values(query)
        offset = self._decode_token(ctx.page_token, query)
        seconds = ctx.timeout.total_seconds()

        await self._refresh(seconds=seconds)
        branches = (query.branch,) if query.branch else self._scope_branches(query, ctx)
        refs = await self._existing_refs(branches, seconds=seconds)
        if query.branch and not refs:
            raise QueryInvalid("git: the requested branch does not exist in the repository")
        argv = self._log_argv(query, refs)
        executed = "git " + shlex.join(argv)
        if not refs:
            return self._result(query, executed, (), next_token=None, partial=False)

        output = await self._cli.run(argv, seconds=seconds, output_cap=LOG_OUTPUT_CAP)
        if output.returncode != 0:
            raise _classify_failure(output, fetch=False)
        commits, cut = self._parse_log(output, query)
        partial = cut or len(commits) >= MAX_COMMITS
        page = commits[offset : offset + ctx.max_results]
        more = offset + ctx.max_results < len(commits)
        next_token = self._encode_token(offset + ctx.max_results, query) if more else None
        return self._result(query, executed, tuple(page), next_token=next_token, partial=partial)

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        now = self._clock()
        if ref.name != self._connection.ref.name:
            return HealthStatus(healthy=False, detail="unknown connection", checked_at=now)
        try:
            await self._refresh(seconds=60.0, force=True)
        except ConnectorError as exc:
            return HealthStatus(healthy=False, detail=exc.message, checked_at=now)
        return HealthStatus(healthy=True, detail="mirror refreshed", checked_at=now)

    # -- mirror ---------------------------------------------------------------------------------

    def _write_layout(self) -> None:
        """A minimal bare repository (what ``git init --bare`` writes, minus hooks/templates)."""
        root = self._connection.mirror_dir
        for sub in ("objects/info", "objects/pack", "refs/heads", "refs/tags", "info"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        head = root / "HEAD"
        if not head.exists():
            head.write_text("ref: refs/heads/main\n", encoding="utf-8", newline="\n")
        url = self._connection.remote_url
        config = (
            "[core]\n"
            "\trepositoryformatversion = 0\n"
            "\tbare = true\n"
            "\tlogallrefupdates = false\n"
            '[remote "origin"]\n'
            f'\turl = "{url}"\n'
            "\tfetch = +refs/heads/*:refs/heads/*\n"
            "\ttagOpt = --no-tags\n"
        )
        (root / "config").write_text(config, encoding="utf-8", newline="\n")
        self._layout_written = True

    async def _refresh(self, *, seconds: float, force: bool = False) -> None:
        async with self._refresh_lock:
            now = self._clock()
            if (
                not force
                and self._last_refresh is not None
                and now - self._last_refresh < self._connection.refresh_interval
            ):
                return
            if not self._layout_written:
                try:
                    self._write_layout()
                except OSError as exc:
                    raise SourceUnavailable(
                        "git: the mirror cache is not writable"
                        f" ({type(exc).__name__}, errno {exc.errno})"
                    ) from None
            output = await self._cli.run(
                ["fetch", "--prune", "--no-tags", "--quiet", "origin"],
                seconds=seconds,
                output_cap=_SMALL_OUTPUT_CAP,
                secret_config=self._auth_config(),
            )
            if output.returncode != 0:
                raise _classify_failure(output, fetch=True)
            self._last_refresh = now

    def _auth_config(self) -> dict[str, str] | None:
        token = self._connection.http_token
        if token is None or not token.get_secret_value():
            return None
        raw = f"{self._connection.http_username}:{token.get_secret_value()}".encode()
        return {"http.extraHeader": "Authorization: Basic " + base64.b64encode(raw).decode()}

    async def _existing_refs(self, branches: Sequence[str], *, seconds: float) -> tuple[str, ...]:
        refs: list[str] = []
        for branch in dict.fromkeys(branches):
            ref = f"refs/heads/{branch}"
            output = await self._cli.run(
                ["rev-parse", "--verify", "--quiet", "--end-of-options", ref],
                seconds=seconds,
                output_cap=_SMALL_OUTPUT_CAP,
            )
            if output.returncode == 0:
                refs.append(ref)
        return tuple(refs)

    # -- query ----------------------------------------------------------------------------------

    @staticmethod
    def _scope_branches(query: GitRecentChangesQuery, ctx: ExecutionContext) -> tuple[str, ...]:
        repo = _normalise_repo(query.repo)
        for entry in ctx.scope.git:
            if _normalise_repo(entry.repo) == repo and entry.data_source == ctx.connection.name:
                return entry.branches
        return ()  # unreachable: check_query_scope found the entry

    @staticmethod
    def _log_argv(query: GitRecentChangesQuery, refs: Sequence[str]) -> list[str]:
        since = query.range.start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        until = query.range.end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [
            "--no-pager",
            "--literal-pathspecs",
            "log",
            "--no-color",
            "--no-decorate",
            "--no-ext-diff",
            "--no-textconv",
            "--numstat",
            _LOG_FORMAT,
            f"--since={since}",
            f"--until={until}",
            f"--max-count={MAX_COMMITS}",
            "--end-of-options",
            *refs,
            "--",
            *(posixpath.normpath(p) for p in query.paths),
        ]

    def _parse_log(
        self, output: GitOutput, query: GitRecentChangesQuery
    ) -> tuple[list[Commit], bool]:
        text = output.stdout.decode("utf-8", errors="replace")
        chunks = text.split(_RECORD_SEP)[1:]
        cut = output.truncated
        if cut and chunks:
            chunks = chunks[:-1]  # the last record may be incomplete
        commits: list[Commit] = []
        seen: set[str] = set()
        for chunk in chunks:
            commit = self._parse_commit(chunk, query)
            if commit is not None and commit.sha not in seen:
                seen.add(commit.sha)
                commits.append(commit)
        commits.sort(key=lambda c: c.committed_at, reverse=True)
        return commits, cut

    def _parse_commit(self, chunk: str, query: GitRecentChangesQuery) -> Commit | None:
        header, _, stats = chunk.partition("\n")
        fields = header.split(_FIELD_SEP)
        if len(fields) < 4:
            return None
        sha, author, date, title = fields[0].strip(), fields[1], fields[2], fields[3]
        try:
            committed_at = datetime.fromisoformat(date)
        except ValueError:
            return None
        if not query.range.start <= committed_at <= query.range.end:
            return None
        files = insertions = deletions = 0
        for line in stats.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            files += 1
            insertions += int(parts[0]) if parts[0].isdigit() else 0
            deletions += int(parts[1]) if parts[1].isdigit() else 0
        template = self._connection.commit_link_template
        try:
            commit = Commit(
                sha=sha,
                author=author,
                committed_at=committed_at,
                title=title,
                files_changed=files,
                insertions=insertions,
                deletions=deletions,
                link=template.replace("{sha}", sha) if template else None,
            )
        except ValidationError:
            return None
        return _cap_commit(commit, self._connection.record_byte_cap)

    def _result(
        self,
        query: GitRecentChangesQuery,
        executed: str,
        records: tuple[Commit, ...],
        *,
        next_token: str | None,
        partial: bool,
    ) -> ConnectorResult:
        if not records:
            status = ResultStatus.EMPTY
            next_token = None
        elif partial:
            status = ResultStatus.PARTIAL
        else:
            status = ResultStatus.OK
        link = self._connection.web_url or _default_link(self._connection.remote_url)
        metadata = {"repo": self._connection.repo_id, "connection": self._connection.ref.name}
        if partial:
            metadata["truncated_reason"] = "commit or output cap reached"
        return ConnectorResult(
            status=status,
            executed_query=executed,
            range=query.range,
            records=records,
            next_page_token=next_token,
            source_link=AnyUrl(link),
            metadata=metadata,
        )

    # -- pagination -----------------------------------------------------------------------------

    def _digest(self, query: GitRecentChangesQuery) -> str:
        material = f"{self._connection.ref.name}\n{query.model_dump_json()}".encode()
        return hashlib.sha256(material).hexdigest()[:16]

    def _encode_token(self, offset: int, query: GitRecentChangesQuery) -> str:
        payload = json.dumps({"o": offset, "d": self._digest(query)}, separators=(",", ":"))
        return _CURSOR_PREFIX + base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")

    def _decode_token(self, token: str | None, query: GitRecentChangesQuery) -> int:
        if token is None:
            return 0
        invalid = QueryInvalid("git: invalid page token")
        if not token.startswith(_CURSOR_PREFIX):
            raise invalid
        body = token.removeprefix(_CURSOR_PREFIX)
        try:
            raw: object = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except (ValueError, binascii.Error):
            raise invalid from None
        if not isinstance(raw, dict):
            raise invalid
        offset = raw.get("o")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        digest = raw.get("d")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(offset, int) or offset < 0 or digest != self._digest(query):
            raise invalid
        return offset


def _check_values(query: GitRecentChangesQuery) -> None:
    """User-supplied values never carry shell metacharacters (also refused again by ``GitCli``)."""
    values = [*query.paths, *([query.branch] if query.branch else [])]
    if any(ch in SHELL_METACHARACTERS for value in values for ch in value):
        raise QueryInvalid("git: a branch or path contains a forbidden character")


def _cap_commit(commit: Commit, cap: int) -> Commit:
    for _ in range(8):
        size = len(commit.model_dump_json().encode())
        if size <= cap:
            return commit
        overflow = size - cap + 16
        if len(commit.title) > 16:
            keep = max(0, len(commit.title.encode()) - overflow)
            title = commit.title.encode()[:keep].decode("utf-8", errors="ignore") + "..."
            commit = commit.model_copy(update={"title": title, "truncated": True})
        elif len(commit.author) > 16:
            keep = max(0, len(commit.author.encode()) - overflow)
            author = commit.author.encode()[:keep].decode("utf-8", errors="ignore") + "..."
            commit = commit.model_copy(update={"author": author, "truncated": True})
        else:
            commit = commit.model_copy(update={"link": None, "truncated": True})
    return commit


_REJECTED = (
    "authentication failed",
    "returned error: 401",
    "returned error: 403",
    "permission denied",
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "host key verification failed",
)
_NOT_FOUND = (
    "returned error: 404",
    "repository not found",
    "does not appear to be a git repository",
    "not found",
)
_BAD_QUERY = (
    "bad revision",
    "unknown revision",
    "ambiguous argument",
    "bad object",
    "invalid object name",
    "bad default revision",
)


# Fixed diagnostic codes for an otherwise unclassified failure (first match wins). Only the code
# reaches the error message and so the trace; stderr itself never does (C9).
_REASON_CODES: Final = (
    ("unsafe-repository", ("dubious ownership", "safe.directory")),
    ("network", ("could not resolve host", "connection refused", "failed to connect",
                 "couldn't connect", "connection timed out", "connection reset", "timed out")),
    ("tls", ("ssl", "certificate")),
    ("http-5xx", ("returned error: 5",)),
    ("not-a-repository", ("not a git repository",)),
    ("corrupt-mirror", ("bad config", "unknown repository format", "fatal: bad object",
                        "missing object", "corrupt")),
    ("lock-held", (".lock': file exists", "unable to create", "another git process")),
)  # fmt: skip


def _reason_code(stderr: str) -> str:
    for code, markers in _REASON_CODES:
        if any(marker in stderr for marker in markers):
            return code
    return "unclassified" if stderr.strip() else "no-stderr"


def _classify_failure(output: GitOutput, *, fetch: bool) -> ConnectorError:
    """Map a failed git process to an SPI error; stderr never reaches the message (C9).

    The message carries the exit code and a fixed reason code (``_REASON_CODES``) so a
    ``SourceUnavailable`` in the trace is diagnosable without exposing git's output.
    """
    stderr = output.stderr.decode("utf-8", errors="replace").lower()
    if any(marker in stderr for marker in _REJECTED):
        return SourceRejected("git: the remote refused the credentials or access")
    if "not allowed" in stderr and "transport" in stderr:
        return SourceRejected("git: the remote protocol is not allowed")
    detail = f"exit {output.returncode}, reason {_reason_code(stderr)}"
    if fetch:
        if any(marker in stderr for marker in _NOT_FOUND):
            return QueryInvalid("git: the remote repository was not found")
        return SourceUnavailable(f"git: fetch from the remote failed ({detail})")
    if any(marker in stderr for marker in _BAD_QUERY):
        return QueryInvalid("git: the repository rejected the revision or path")
    return SourceUnavailable(f"git: command failed ({detail})")
