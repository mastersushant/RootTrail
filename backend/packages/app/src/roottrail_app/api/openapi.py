"""The generated OpenAPI document of `roottrail-api`, kept equal to contracts/openapi.yaml (T053a).

`install_openapi` replaces `app.openapi` so that the generated document describes what the API
really does:

- FastAPI's automatic `422` responses and their `HTTPValidationError` schemas are removed, because
  request-validation errors are answered with `400` problem details (`api/problems.py`);
- the `Problem` schema is provided for the `application/problem+json` responses declared with
  `problem_responses`;
- the document is OpenAPI 3.1.0 like the contract.

Health and `/mcp` routes are registered with `include_in_schema=False` (plan P17).
"""

from collections.abc import Mapping
from typing import Any, Final, cast

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

from roottrail_app.api.problems import PROBLEM_MEDIA_TYPE, Problem

_PROBLEM_REF: Final = "#/components/schemas/Problem"
_VALIDATION_SCHEMAS: Final = ("HTTPValidationError", "ValidationError")


def problem_responses(
    statuses: Mapping[int, str | None],
) -> dict[int | str, dict[str, Any]]:
    """`responses=` entries answering `application/problem+json` with the `Problem` schema."""
    return {
        int(status): {
            "description": description or "RFC 9457 problem details",
            "content": {PROBLEM_MEDIA_TYPE: {"schema": {"$ref": _PROBLEM_REF}}},
        }
        for status, description in statuses.items()
    }


def _problem_schema() -> dict[str, Any]:
    schema = Problem.model_json_schema()
    properties: dict[str, Any] = schema["properties"]
    # Members as in the contract: plain types, no titles or defaults (descriptive noise).
    simplified = {
        name: {"type": "integer" if name == "status" else "string"} for name in properties
    }
    return {"type": "object", "properties": simplified}


def build_openapi(app: FastAPI) -> dict[str, Any]:
    document = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version="3.1.0",
        description=app.description,
        routes=app.routes,
    )
    for path_item in document.get("paths", {}).values():
        for operation in cast("dict[str, Any]", path_item).values():
            if isinstance(operation, dict):
                responses = cast("dict[str, Any]", operation).get("responses", {})
                automatic = cast("dict[str, Any]", responses).get("422")
                # Only FastAPI's own 422 (HTTPValidationError); a declared problem 422 stays.
                if automatic is not None and "HTTPValidationError" in str(automatic):
                    cast("dict[str, Any]", responses).pop("422")
    components: dict[str, Any] = document.setdefault("components", {})
    schemas: dict[str, Any] = components.setdefault("schemas", {})
    for name in _VALIDATION_SCHEMAS:
        schemas.pop(name, None)
    schemas["Problem"] = _problem_schema()
    return document


def install_openapi(app: FastAPI) -> None:
    cache: dict[str, Any] = {}

    def openapi() -> dict[str, Any]:
        if "document" not in cache:
            cache["document"] = build_openapi(app)
        document: dict[str, Any] = cache["document"]
        return document

    app.openapi = openapi
