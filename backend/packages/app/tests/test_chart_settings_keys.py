"""Every configuration key the Helm chart hands a process is one its Settings model accepts.

The T188 kind smoke test found `ROOTTRAIL__BENCHMARK__RELEASE_GATE__TOLERANCE` (an eval-only key)
in the shared `roottrail-config` ConfigMap: the app's `BenchmarkSettings` forbids extra keys, so
the api and worker crash-looped. This guard renders the chart (default, pilot and local values),
collects what each process receives (the `roottrail-config` ConfigMap through `envFrom` plus the
container's own env, without `secretKeyRef` values) and loads it into the process's Settings:

- `roottrail-api`, `roottrail-worker`: the app's `Settings`. A `ROOTTRAIL__<group>__...` key must
  also name a field of `Settings` (the root model ignores unknown groups, so a misspelt group
  would otherwise be dropped silently);
- `roottrail-eval`, `roottrail-release-gate`: `EvalSettings`.

It needs helm: `HELM` (a command, e.g. `docker run --rm -v $PWD:/w -w /w alpine/helm:3.17.0`) or
`helm` on PATH; otherwise it is skipped. CI runs it in the `helm` job.
"""

import os
import shlex
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from pydantic import BaseModel, ValidationError
from pydantic_settings import BaseSettings

from roottrail_app.config.settings import Settings
from roottrail_eval.cluster import EvalSettings

REPO = Path(__file__).resolve().parents[4]
CHART = "deploy/charts/roottrail"
DIGEST = "sha256:" + "0" * 64
DIGESTS = f"images.backend.digest={DIGEST},images.ui.digest={DIGEST},images.eval.digest={DIGEST}"
# Both jobs are off by default; render them so their env is checked too.
JOBS = (
    "--set",
    "evalJob.enabled=true",
    "--set",
    "releaseGate.enabled=true",
    "--set",
    "releaseGate.release=1.6.0",
)
VARIANTS: Mapping[str, tuple[str, ...]] = {
    "default": ("--set", DIGESTS, "--set", "database.backup.destinationPath=s3://ci/roottrail-db"),
    "pilot": ("-f", f"{CHART}/values-pilot.yaml", "--set", DIGESTS),
    "local": ("-f", f"{CHART}/values-local.yaml"),
}
CONFIG_MAP = "roottrail-config"
APP_WORKLOADS = ("roottrail-api", "roottrail-worker")
EVAL_WORKLOADS = ("roottrail-eval", "roottrail-release-gate")
PREFIX = "ROOTTRAIL__"

Doc = dict[str, Any]


def _helm() -> list[str]:
    command = os.environ.get("HELM")
    if command:
        return shlex.split(command)
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm is not available (set HELM or put helm on PATH)")
    return [helm]


def _render(variant: str) -> list[Doc]:
    cmd = [*_helm(), "template", "roottrail", CHART, "-n", "roottrail", *VARIANTS[variant], *JOBS]
    proc = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    return [cast("Doc", d) for d in yaml.safe_load_all(proc.stdout) if d]


def _containers(docs: list[Doc], name: str) -> list[Doc]:
    for doc in docs:
        if doc.get("metadata", {}).get("name") != name:
            continue
        if doc["kind"] in {"Deployment", "Job"}:
            return cast("list[Doc]", doc["spec"]["template"]["spec"]["containers"])
    pytest.fail(f"{name} not rendered")


def _process_env(docs: list[Doc], workload: str) -> dict[str, str]:
    """The environment `workload`'s main container starts with, `secretKeyRef` values left out."""
    [config] = [d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == CONFIG_MAP]
    data = cast("dict[str, str]", config.get("data") or {})
    container = _containers(docs, workload)[0]
    env: dict[str, str] = {}
    for source in container.get("envFrom", []):
        ref = source.get("configMapRef")
        if ref is not None:
            assert ref["name"] == CONFIG_MAP, ref
            env.update(data)
    for var in container.get("env", []):
        if "value" in var:
            env[var["name"]] = str(var["value"])
        elif "configMapKeyRef" in var.get("valueFrom", {}):
            env[var["name"]] = data[var["valueFrom"]["configMapKeyRef"]["key"]]
    return env


def _load(model: type[BaseSettings], env: Mapping[str, str]) -> None:
    saved = {k: v for k, v in os.environ.items() if k.startswith("ROOTTRAIL")}
    for key in saved:
        del os.environ[key]
    os.environ.update(env)
    try:
        model()
    finally:
        for key in env:
            os.environ.pop(key, None)
        os.environ.update(saved)


def _unknown_groups(env: Mapping[str, str], model: type[BaseModel]) -> Iterator[str]:
    for key in env:
        if key.startswith(PREFIX):
            group = key.removeprefix(PREFIX).split("__", 1)[0].lower()
            if group not in model.model_fields:
                yield key


def _check(variant: str) -> list[str]:
    docs = _render(variant)
    problems: list[str] = []
    for workloads, model in ((APP_WORKLOADS, Settings), (EVAL_WORKLOADS, EvalSettings)):
        for workload in workloads:
            env = _process_env(docs, workload)
            if model is Settings:
                problems += [
                    f"{workload}: no Settings group for {k}" for k in _unknown_groups(env, model)
                ]
            try:
                _load(model, env)
            except ValidationError as exc:
                problems += [
                    f"{workload}: {e['type']} at {'.'.join(map(str, e['loc']))}"
                    for e in exc.errors()
                ]
    return problems


@pytest.mark.parametrize("variant", list(VARIANTS))
def test_chart_config_keys_load_into_settings(variant: str) -> None:
    assert _check(variant) == []
