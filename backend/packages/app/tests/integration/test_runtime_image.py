"""T015b: the backend runtime image holds no test fixtures, eval harness or dev dependencies, runs
as a non-root UID and starts with a read-only root filesystem.

Marker `image`: deselected by default; CI runs `uv run pytest -m image` right after building the
image. The image under test is `ROOTTRAIL_BACKEND_IMAGE` (default `roottrail-backend:local`).
The api and worker start against a migrated PostgreSQL Testcontainer (both refuse to start without
a database at schema head), read-only, with all capabilities dropped, as the image's non-root user.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from http import HTTPStatus

import pytest
from sqlalchemy.engine import URL

from roottrail_app.testing.postgres import DATABASE, DbRole, RoottrailPostgres

IMAGE = os.environ.get("ROOTTRAIL_BACKEND_IMAGE", "roottrail-backend:local")
VENV_PYTHON = "/app/.venv/bin/python"
DOCKER_HOST_ALIAS = "host.docker.internal"
HMAC_KEY_PATH = "/var/run/secrets/roottrail/redaction-hmac/key"
HARDENING = ("--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges")

ABSENT_MODULES = (
    "roottrail_connectors.testing",
    "roottrail_delivery.testing",
    "roottrail_app.testing",
    "roottrail_eval",
    "pytest",
    "hypothesis",
    "testcontainers",
    "respx",
    "pytest_httpserver",
    "ruff",
    "pyright",
    "importlinter",
)
ABSENT_DISTRIBUTIONS = (
    "roottrail-eval",
    "pytest",
    "pytest-asyncio",
    "hypothesis",
    "testcontainers",
    "respx",
    "pytest-httpserver",
    "ruff",
    "pyright",
    "import-linter",
)

PROBE = """
import importlib.metadata, importlib.util, json, os, sys
modules, distributions = json.loads(sys.argv[1]), json.loads(sys.argv[2])
def present(name):
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False
def installed(name):
    try:
        importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        return False
    return True
print(json.dumps({
    "uid": os.getuid(),
    "modules": [m for m in modules if present(m)],
    "distributions": [d for d in distributions if installed(d)],
    "app": present("roottrail_app"),
}))
"""


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check, timeout=120
    )


@pytest.fixture(scope="module")
def image() -> str:
    result = _docker("image", "inspect", IMAGE, check=False)
    assert result.returncode == 0, f"image {IMAGE} not found; build backend/Dockerfile first"
    return IMAGE


@pytest.mark.image
def test_image_contains_no_test_eval_or_dev_packages(image: str) -> None:
    result = _docker(
        "run", "--rm", "--read-only", "--entrypoint", VENV_PYTHON, image,
        "-c", PROBE, json.dumps(ABSENT_MODULES), json.dumps(ABSENT_DISTRIBUTIONS),
    )  # fmt: skip
    probe = json.loads(result.stdout)
    assert probe["app"], "roottrail_app is missing from the image"
    assert probe["modules"] == []
    assert probe["distributions"] == []
    assert probe["uid"] != 0


@pytest.mark.image
def test_image_user_is_non_root(image: str) -> None:
    user = _docker("image", "inspect", "--format", "{{.Config.User}}", image).stdout.strip()
    assert user, "image has no USER"
    assert user.split(":")[0] not in {"0", "root"}


@pytest.fixture(scope="module")
def runtime_options(
    postgres: RoottrailPostgres, tmp_path_factory: pytest.TempPathFactory
) -> list[str]:
    """`docker run` options the api and worker need (research R14a): database and HMAC key file.

    The containers reach the Testcontainers database through its published port on the Docker
    host: `host.docker.internal`, mapped to the host gateway so it also resolves on Linux.
    """
    db_url = URL.create(
        "postgresql+psycopg",
        username=DbRole.APP.value,
        password=DbRole.APP.password,
        host=DOCKER_HOST_ALIAS,
        port=postgres.endpoint.port,
        database=DATABASE,
    ).render_as_string(hide_password=False)
    key_file = tmp_path_factory.mktemp("redaction-hmac") / "key"
    key_file.write_text(os.urandom(32).hex(), encoding="ascii")
    key_file.chmod(0o644)  # readable by the image's non-root UID
    return [
        "--add-host", f"{DOCKER_HOST_ALIAS}:host-gateway",
        "--env", "ROOTTRAIL_PROFILE=test",
        "--env", f"ROOTTRAIL__DB__URL={db_url}",
        "--volume", f"{key_file}:{HMAC_KEY_PATH}:ro",
    ]  # fmt: skip


def _container(image: str, options: list[str], command: str) -> Iterator[str]:
    container_id = _docker("run", "--detach", *HARDENING, *options, image, command).stdout.strip()
    try:
        yield container_id
    finally:
        _docker("rm", "--force", container_id, check=False)


@pytest.fixture
def api_container(image: str, runtime_options: list[str]) -> Iterator[str]:
    yield from _container(
        image,
        [*runtime_options, "--env", "ROOTTRAIL__API__HOST=0.0.0.0", "--publish", "127.0.0.1::8080"],
        "roottrail-api",
    )


@pytest.fixture
def worker_container(image: str, runtime_options: list[str]) -> Iterator[str]:
    options = [
        *runtime_options,
        "--env", "ROOTTRAIL__OBSERVABILITY__WORKER_HTTP_HOST=0.0.0.0",
        "--publish", "127.0.0.1::9464",
    ]  # fmt: skip
    yield from _container(image, options, "roottrail-worker")


def _running(container_id: str) -> bool:
    state = _docker("inspect", "--format", "{{.State.Running}}", container_id).stdout.strip()
    return state == "true"


def _logs(container_id: str) -> str:
    logs = _docker("logs", container_id, check=False)
    return logs.stdout + logs.stderr


def _assert_ready_and_running(container_id: str, container_port: str) -> None:
    """`/health/ready` answers 200 within 60 s, and the container is still running after."""
    port = _docker("port", container_id, container_port).stdout.strip().splitlines()[0]
    url = f"http://{port}/health/ready"
    deadline = time.monotonic() + 60
    status: int | None = None
    while time.monotonic() < deadline and status != HTTPStatus.OK:
        assert _running(container_id), _logs(container_id)
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
            time.sleep(0.5)
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            time.sleep(0.5)
    assert status == HTTPStatus.OK, f"/health/ready answered {status}\n{_logs(container_id)}"
    time.sleep(2)
    assert _running(container_id), _logs(container_id)


@pytest.mark.image
def test_api_starts_with_read_only_root_filesystem(api_container: str) -> None:
    _assert_ready_and_running(api_container, "8080/tcp")


@pytest.mark.image
def test_worker_starts_with_read_only_root_filesystem(worker_container: str) -> None:
    _assert_ready_and_running(worker_container, "9464/tcp")


@pytest.mark.image
def test_api_refuses_to_start_without_database_url(image: str) -> None:
    result = _docker(
        "run", "--rm", *HARDENING,
        "--env", "ROOTTRAIL_PROFILE=test", "--env", "ROOTTRAIL__API__HOST=0.0.0.0",
        image, "roottrail-api",
        check=False,
    )  # fmt: skip
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "ROOTTRAIL__DB__URL is not set" in output
