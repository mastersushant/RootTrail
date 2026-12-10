"""T053a: the generated OpenAPI of `roottrail-api` matches contracts/openapi.yaml (contract first).

Scope: the `/api/v1` and `/auth` paths of `app.openapi()` and the components they use (health and
`/mcp` are `include_in_schema=False`, plan P17). Compared per operation: parameters (name, location,
required, schema), request body (required, media types, schema), responses (status codes, media
types, schemas) and the effective security requirement; plus the security schemes those operations
use. Documentation text (summary, description, title, examples, operationId, tags) is not compared.

Schemas are compared after resolving `$ref`s and normalising equivalent spellings: `type: [X,
"null"]` and Pydantic's `anyOf: [X, {type: null}]` are the same; the null branch of an optional
parameter is dropped. `required` lists follow compatibility rules: a response must guarantee at
least the contract's required properties, a request may require at most the contract's.

Operations of the contract that later tasks implement are listed in `PENDING` with their task;
the test fails when an operation is neither implemented nor pending, when a generated operation is
not in the contract, and when a pending operation is already implemented (remove it from the list).
"""

import json
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Final, cast

import pytest
import yaml

from roottrail_app.api_main import create_app

CONTRACT: Final = Path(__file__).resolve().parents[5] / (
    "specs/001-investigate-mvp/contracts/openapi.yaml"
)
IN_SCOPE_PREFIXES: Final = ("/api/v1/", "/auth/")
METHODS: Final = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
DOC_KEYS: Final = frozenset({"title", "description", "examples", "example", "$comment", "summary"})

# Contract operations implemented by later tasks (tasks.md). Remove an entry when its route lands.
PENDING: Final[Mapping[tuple[str, str], str]] = {
    ("post", "/api/v1/intake/alertmanager"): "T078",
    ("post", "/api/v1/intake/grafana"): "T078",
    ("get", "/api/v1/investigations"): "T125",
    ("get", "/api/v1/investigations/{id}"): "T125",
    ("get", "/api/v1/investigations/{id}/trace"): "T125",
    ("get", "/api/v1/investigations/{id}/evidence/{label}"): "T125",
    ("get", "/api/v1/investigations/{id}/grades"): "T139",
    ("post", "/api/v1/investigations/{id}/grades"): "T139",
    ("post", "/api/v1/investigations/{id}/acknowledge"): "T115",
    ("post", "/api/v1/investigations/{id}/delivery/retry"): "T093",
    ("get", "/api/v1/alerts"): "T107",
    ("get", "/api/v1/queue"): "T161",
    ("get", "/api/v1/kpis"): "T144",
    ("get", "/api/v1/services"): "T074",
    ("post", "/api/v1/services"): "T074",
    ("get", "/api/v1/services/{key}"): "T074",
    ("put", "/api/v1/services/{key}"): "T074",
    ("put", "/api/v1/services/{key}/posting-mode"): "T150",
    ("get", "/api/v1/services/{key}/assist-gate"): "T150a",
    ("post", "/api/v1/services/{key}/assist-gate/waiver-approvals"): "T150b",
    ("get", "/api/v1/kill-switch"): "T105",
    ("put", "/api/v1/kill-switch/global"): "T105",
    ("put", "/api/v1/services/{key}/kill-switch"): "T105",
    ("get", "/api/v1/audit-events"): "T116",
    ("post", "/api/v1/admin/imports"): "T164",
    ("get", "/api/v1/admin/imports/{id}"): "T164",
    ("get", "/api/v1/admin/memory-batches"): "T175c",
    ("get", "/api/v1/admin/memory-batches/{id}"): "T175c",
    ("post", "/api/v1/admin/memory-batches/{id}/waiver-approvals"): "T175c",
    ("get", "/api/v1/admin/benchmark-runs"): "T175d",
    ("post", "/api/v1/admin/benchmark-runs/{id}/waiver-approvals"): "T175d",
    ("post", "/api/v1/integrations/mattermost/actions"): "T114",
    ("post", "/api/v1/integrations/mattermost/dialogs"): "T140",
}

Doc = Mapping[str, Any]
Operation = tuple[str, str]


def _plain(value: Any) -> Any:
    """JSON round trip, so enums, tuples and YAML specifics compare as plain JSON values."""

    def default(obj: object) -> object:
        if isinstance(obj, Enum):
            return obj.value
        raise TypeError(type(obj).__name__)

    return json.loads(json.dumps(value, default=default))


@pytest.fixture(scope="module")
def contract() -> Doc:
    return _plain(yaml.safe_load(CONTRACT.read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def generated() -> Doc:
    return _plain(create_app().openapi())


class Normaliser:
    """Resolves `$ref`s within one document and canonicalises schemas."""

    def __init__(self, document: Doc) -> None:
        self._document = document

    def deref(self, node: Any) -> Any:
        seen: set[str] = set()
        while isinstance(node, dict) and "$ref" in node:
            ref = cast("str", node["$ref"])
            if ref in seen:
                msg = f"cyclic $ref {ref}"
                raise ValueError(msg)
            seen.add(ref)
            target: Any = self._document
            for part in ref.removeprefix("#/").split("/"):
                target = target[part]
            node = target
        return node

    def schema(self, node: Any, *, depth: int = 0) -> Any:
        if depth > 50:
            msg = "schema nesting too deep (recursive schema?)"
            raise ValueError(msg)
        node = self.deref(node)
        if isinstance(node, list):
            return [self.schema(item, depth=depth + 1) for item in cast("list[Any]", node)]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for key, value in cast("dict[str, Any]", node).items():
            if key in DOC_KEYS:
                continue
            if key == "properties":
                out[key] = {
                    name: self.schema(prop, depth=depth + 1)
                    for name, prop in cast("dict[str, Any]", value).items()
                }
            elif key == "required":
                out[key] = sorted(cast("list[str]", value))
            else:
                out[key] = self.schema(value, depth=depth + 1)
        return canonical_nullable(out)


def canonical_nullable(schema: dict[str, Any]) -> dict[str, Any]:
    """`type: [X, "null"]` → `anyOf: [{type: X, ...}, {type: null}]`; single branches unwrapped."""
    types = schema.get("type")
    if isinstance(types, list):
        type_list = cast("list[str]", types)
        rest = {k: v for k, v in schema.items() if k != "type"}
        non_null = [t for t in type_list if t != "null"]
        branches: list[dict[str, Any]] = [{"type": t, **rest} for t in non_null]
        if "null" in type_list:
            branches.append({"type": "null"})
        schema = branches[0] if len(branches) == 1 else {"anyOf": branches}
    if "anyOf" in schema:
        branches = cast("list[dict[str, Any]]", schema["anyOf"])
        unique = {json.dumps(b, sort_keys=True): b for b in branches}
        ordered = [unique[k] for k in sorted(unique)]
        others = {k: v for k, v in schema.items() if k != "anyOf"}
        if len(ordered) == 1:
            return {**others, **ordered[0]}
        schema = {**others, "anyOf": ordered}
    return schema


def drop_null(schema: Any) -> Any:
    """The non-null part of an optional value's schema."""
    if isinstance(schema, dict) and "anyOf" in schema:
        branches = [b for b in cast("list[Any]", schema["anyOf"]) if b != {"type": "null"}]
        others = {k: v for k, v in cast("dict[str, Any]", schema).items() if k != "anyOf"}
        return {**others, **branches[0]} if len(branches) == 1 else {**others, "anyOf": branches}
    return schema


def operations(document: Doc) -> dict[Operation, Doc]:
    found: dict[Operation, Doc] = {}
    for path, item in cast("dict[str, Any]", document.get("paths", {})).items():
        if not path.startswith(IN_SCOPE_PREFIXES):
            continue
        for method, operation in cast("dict[str, Any]", item).items():
            if method in METHODS:
                found[(method, path)] = operation
    return found


def normalise_operation(document: Doc, operation: Doc) -> dict[str, Any]:
    norm = Normaliser(document)
    parameters: dict[str, Any] = {}
    for raw in cast("list[Any]", operation.get("parameters", [])):
        param = cast("dict[str, Any]", norm.deref(raw))
        required = bool(param.get("required", False))
        schema = norm.schema(param.get("schema", {}))
        parameters[f"{param['in']}:{param['name']}"] = {
            "required": required,
            "schema": schema if required else drop_null(schema),
        }
    body: dict[str, Any] | None = None
    if "requestBody" in operation:
        raw_body = cast("dict[str, Any]", norm.deref(operation["requestBody"]))
        body = {
            "required": bool(raw_body.get("required", False)),
            "content": {
                media: norm.schema(cast("dict[str, Any]", spec).get("schema", {}))
                for media, spec in cast("dict[str, Any]", raw_body.get("content", {})).items()
            },
        }
    responses: dict[str, Any] = {}
    for status, raw_response in cast("dict[str, Any]", operation.get("responses", {})).items():
        response = cast("dict[str, Any]", norm.deref(raw_response))
        responses[str(status)] = {
            media: norm.schema(cast("dict[str, Any]", spec).get("schema", {}))
            for media, spec in cast("dict[str, Any]", response.get("content", {})).items()
        }
    security = operation.get("security", document.get("security", []))
    return {
        "parameters": parameters,
        "requestBody": body,
        "responses": responses,
        "security": sorted(sorted(cast("dict[str, Any]", requirement)) for requirement in security),
    }


def diff(expected: Any, actual: Any, where: str, *, direction: str, out: list[str]) -> None:
    """Collect readable differences; `direction` is `request` or `response` for `required`."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        exp = cast("dict[str, Any]", expected)
        act = cast("dict[str, Any]", actual)
        for key in sorted(exp.keys() | act.keys()):
            here = f"{where}.{key}"
            if key == "required" and isinstance(exp.get(key, []), list):
                _diff_required(exp, act, here, direction=direction, out=out)
            elif key not in act:
                out.append(f"{here}: missing in the generated API (contract: {exp[key]!r})")
            elif key not in exp:
                out.append(f"{here}: not in the contract (generated: {act[key]!r})")
            else:
                sub = direction
                if key == "requestBody":
                    sub = "request"
                elif key == "responses":
                    sub = "response"
                diff(exp[key], act[key], here, direction=sub, out=out)
        return
    if isinstance(expected, list) and isinstance(actual, list):
        exp_list, act_list = cast("list[Any]", expected), cast("list[Any]", actual)
        if len(exp_list) != len(act_list):
            out.append(f"{where}: contract {exp_list!r} != generated {act_list!r}")
            return
        for index, (e, a) in enumerate(zip(exp_list, act_list, strict=True)):
            diff(e, a, f"{where}[{index}]", direction=direction, out=out)
        return
    if expected != actual:
        out.append(f"{where}: contract {expected!r} != generated {actual!r}")


def _diff_required(
    exp: dict[str, Any], act: dict[str, Any], where: str, *, direction: str, out: list[str]
) -> None:
    contract_required = set(cast("list[str]", exp.get("required", [])))
    generated_required = set(cast("list[str]", act.get("required", [])))
    if direction == "response":
        missing = contract_required - generated_required
        if missing:
            out.append(f"{where}: response does not guarantee {sorted(missing)}")
    else:
        extra = generated_required - contract_required
        if extra:
            out.append(f"{where}: request requires {sorted(extra)} beyond the contract")


def test_every_generated_operation_is_in_the_contract(contract: Doc, generated: Doc) -> None:
    extra = sorted(operations(generated).keys() - operations(contract).keys())
    assert not extra, f"operations not in contracts/openapi.yaml: {extra}"


def test_contract_operations_are_implemented_or_pending(contract: Doc, generated: Doc) -> None:
    implemented = operations(generated).keys()
    missing = sorted(
        op for op in operations(contract) if op not in implemented and op not in PENDING
    )
    assert not missing, f"contract operations neither implemented nor pending: {missing}"
    stale = sorted(op for op in PENDING if op in implemented)
    assert not stale, f"implemented now, remove from PENDING: {stale}"
    unknown = sorted(op for op in PENDING if op not in operations(contract))
    assert not unknown, f"PENDING lists operations the contract does not have: {unknown}"


def test_implemented_operations_match_the_contract(contract: Doc, generated: Doc) -> None:
    expected_ops, generated_ops = operations(contract), operations(generated)
    problems: list[str] = []
    for op in sorted(expected_ops.keys() & generated_ops.keys()):
        diff(
            normalise_operation(contract, expected_ops[op]),
            normalise_operation(generated, generated_ops[op]),
            f"{op[0].upper()} {op[1]}",
            direction="response",
            out=problems,
        )
    assert generated_ops.keys() & expected_ops.keys(), "no implemented contract operation"
    assert not problems, "OpenAPI drift:\n  " + "\n  ".join(problems)


def test_security_schemes_match(contract: Doc, generated: Doc) -> None:
    used: set[str] = set()
    for operation in operations(generated).values():
        for requirement in operation.get("security", []):
            used.update(cast("dict[str, Any]", requirement))
    fields = ("type", "in", "name", "scheme", "bearerFormat")
    contract_schemes = contract["components"]["securitySchemes"]
    generated_schemes = generated.get("components", {}).get("securitySchemes", {})
    problems: list[str] = []
    for name in sorted(used):
        if name not in contract_schemes:
            problems.append(f"security scheme {name!r} is not in the contract")
            continue
        expected = {k: v for k, v in contract_schemes[name].items() if k in fields}
        actual = {k: v for k, v in generated_schemes.get(name, {}).items() if k in fields}
        if expected != actual:
            problems.append(f"security scheme {name!r}: contract {expected} != generated {actual}")
    assert not problems, "\n".join(problems)


def test_health_and_mcp_routes_are_not_documented(generated: Doc) -> None:
    paths = cast("dict[str, Any]", generated.get("paths", {}))
    assert not [p for p in paths if p.startswith(("/health", "/mcp", "/metrics"))]


def test_differ_reports_a_changed_schema(contract: Doc) -> None:
    """Self-check: a drifted response property type is reported readably."""
    op = operations(contract)[("get", "/api/v1/me")]
    drifted = json.loads(json.dumps(op))
    props = drifted["responses"]["200"]["content"]["application/json"]["schema"]["properties"]
    props["subject"] = {"type": "integer"}
    problems: list[str] = []
    diff(
        normalise_operation(contract, op),
        normalise_operation(contract, drifted),
        "GET /api/v1/me",
        direction="response",
        out=problems,
    )
    assert problems == [
        "GET /api/v1/me.responses.200.application/json.properties.subject.type: "
        "contract 'string' != generated 'integer'"
    ]
