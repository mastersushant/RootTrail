"""T015b: the backend runtime image holds no test fixtures, eval harness or dev dependencies, runs
as a non-root UID and starts with a read-only root filesystem.

Marker `image`: deselected by default; CI runs `uv run pytest -m image` right after building the
image. The image under test is `ROOTTRAIL_BACKEND_IMAGE` (default `roottrail-backend:local`).
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest

IMAGE = os.environ.get("ROOTTRAIL_BACKEND_IMAGE", "roottrail-backend:local")
VENV_PYTHON = "/app/.venv/bin/python"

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


def _container(image: str, *command: str, publish: bool = False) -> Iterator[str]:
    ports = ["--publish", "127.0.0.1::8080"] if publish else []
    container_id = _docker(
        "run", "--detach", "--read-only", "--cap-drop", "ALL",
        "--env", "ROOTTRAIL_PROFILE=test", "--env", "ROOTTRAIL__API__HOST=0.0.0.0",
        *ports, image, *command,
    ).stdout.strip()  # fmt: skip
    try:
        yield container_id
    finally:
        _docker("rm", "--force", container_id, check=False)


@pytest.fixture
def api_container(image: str) -> Iterator[str]:
    yield from _container(image, "roottrail-api", publish=True)


@pytest.fixture
def worker_container(image: str) -> Iterator[str]:
    yield from _container(image, "roottrail-worker")


def _running(container_id: str) -> bool:
    state = _docker("inspect", "--format", "{{.State.Running}}", container_id).stdout.strip()
    return state == "true"


@pytest.mark.image
def test_api_starts_with_read_only_root_filesystem(api_container: str) -> None:
    port = _docker("port", api_container, "8080/tcp").stdout.strip().splitlines()[0]
    url = f"http://{port}/"
    deadline = time.monotonic() + 30
    status: int | None = None
    while time.monotonic() < deadline and status is None:
        assert _running(api_container), _docker("logs", api_container).stderr
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code  # any HTTP answer proves the server started
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            time.sleep(0.5)
    assert status is not None, _docker("logs", api_container).stderr


@pytest.mark.image
def test_worker_starts_with_read_only_root_filesystem(worker_container: str) -> None:
    time.sleep(5)
    logs = _docker("logs", worker_container)
    assert _running(worker_container), logs.stdout + logs.stderr
