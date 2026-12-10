"""T050: every error is `application/problem+json`; validation errors are 400, input not echoed."""

from collections.abc import AsyncIterator
from typing import Annotated

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Query

from roottrail_app.api.problems import ProblemError, install_problem_handlers

SECRET_INPUT = "sk-live-0123456789abcdef"  # noqa: S105 - canary, not a credential


def build_app() -> FastAPI:
    app = FastAPI()
    install_problem_handlers(app)

    @app.get("/typed")
    async def typed(limit: Annotated[int, Query(ge=1, le=10)]) -> dict[str, int]:
        return {"limit": limit}

    @app.get("/problem")
    async def problem() -> None:
        raise ProblemError(409, "Already graded.", problem_type="grade-conflict", title="Conflict")

    @app.get("/http")
    async def http() -> None:
        raise HTTPException(status_code=404)

    @app.get("/boom")
    async def boom() -> None:
        msg = f"database said: {SECRET_INPUT}"
        raise RuntimeError(msg)

    return app


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=build_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://t") as client:
        yield client


async def test_validation_error_is_400_problem_without_input(client: httpx.AsyncClient) -> None:
    response = await client.get("/typed", params={"limit": SECRET_INPUT})
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["status"] == 400
    assert body["type"] == "urn:roottrail:problem:request-validation"
    assert body["instance"] == "/typed"
    assert body["errors"] == [{"loc": ["query", "limit"], "type": "int_parsing"}]
    assert SECRET_INPUT not in response.text


async def test_problem_error(client: httpx.AsyncClient) -> None:
    response = await client.get("/problem")
    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "urn:roottrail:problem:grade-conflict",
        "title": "Conflict",
        "status": 409,
        "detail": "Already graded.",
        "instance": "/problem",
    }


async def test_http_exception_and_unknown_route(client: httpx.AsyncClient) -> None:
    for path in ("/http", "/does-not-exist?code=abc"):
        response = await client.get(path)
        assert response.status_code == 404
        assert response.headers["content-type"] == "application/problem+json"
        body = response.json()
        assert body["type"] == "about:blank"
        assert body["title"] == "Not Found"
        assert "code=abc" not in response.text  # no query string echoed


async def test_unexpected_error_is_generic_500(client: httpx.AsyncClient) -> None:
    response = await client.get("/boom")
    assert response.status_code == 500
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
        "instance": "/boom",
    }
    assert SECRET_INPUT not in response.text
