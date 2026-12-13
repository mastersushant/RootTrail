"""T165: bundle reading and schema validation of the historical import (FR-033, research R6).

- the packaged schema is the contract (`contracts/historical-incident-import.v1.schema.json`);
- `bundle_reader` reads a zip or a directory and refuses bundles over the size or entry-count
  limits, path traversal, absolute paths and links;
- `import_validator` checks the manifest and every `incidents.jsonl` line with `jsonschema`;
  malformed, invalid and duplicate lines and lines outside the manifest are skipped with a reason
  that never quotes the record's content.
"""

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from roottrail_knowledge.importer import (
    SCHEMA_PATH,
    BundleError,
    BundleLimits,
    ImportValidator,
    ManifestError,
    SkipReason,
    read_bundle,
)

CONTRACT = (
    Path(__file__).resolve().parents[5]
    / "specs"
    / "001-investigate-mvp"
    / "contracts"
    / "historical-incident-import.v1.schema.json"
)

MANIFEST: dict[str, Any] = {
    "schemaVersion": "1.0",
    "exportedAt": "2026-11-30T10:00:00Z",
    "exportedBy": "sre-team",
    "sourceSystems": ["jira"],
    "services": ["demo"],
}


def incident(source_id: str = "INC-1", **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "sourceSystem": "jira",
        "sourceId": source_id,
        "service": "demo",
        "title": "Checkout errors after deploy",
        "startedAt": "2026-10-01T10:00:00Z",
        "resolvedAt": "2026-10-01T11:00:00Z",
        "rootCause": "Bad deploy of checkout v2.3 removed the DB pool limit",
        "rootCauseCategory": "DEPLOY",
    }
    record.update(overrides)
    return record


def jsonl(*records: Any) -> bytes:
    return "\n".join(r if isinstance(r, str) else json.dumps(r) for r in records).encode()


def zip_bytes(files: dict[str, bytes], *, root: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(root + name, data)
    return buf.getvalue()


def bundle_files(*records: Any, manifest: dict[str, Any] | None = None) -> dict[str, bytes]:
    return {
        "manifest.json": json.dumps(manifest or MANIFEST).encode(),
        "incidents.jsonl": jsonl(*records),
    }


# --- the schema --------------------------------------------------------------------------------


def test_packaged_schema_is_the_contract() -> None:
    assert json.loads(SCHEMA_PATH.read_text("utf-8")) == json.loads(CONTRACT.read_text("utf-8"))


# --- bundle reader -----------------------------------------------------------------------------


def test_reads_a_zip_with_attachments() -> None:
    files = bundle_files(incident())
    files["attachments/pm/inc-1.md"] = b"# Postmortem"
    bundle = read_bundle(zip_bytes(files))
    assert json.loads(bundle.manifest) == MANIFEST
    assert bundle.incidents == files["incidents.jsonl"]
    assert dict(bundle.attachments) == {"attachments/pm/inc-1.md": b"# Postmortem"}


def test_reads_a_zip_with_one_top_level_folder() -> None:
    bundle = read_bundle(zip_bytes(bundle_files(incident()), root="import-bundle/"))
    assert json.loads(bundle.manifest) == MANIFEST


def test_reads_a_directory(tmp_path: Path) -> None:
    (tmp_path / "attachments").mkdir()
    (tmp_path / "manifest.json").write_text(json.dumps(MANIFEST), "utf-8")
    (tmp_path / "incidents.jsonl").write_bytes(jsonl(incident()))
    (tmp_path / "attachments" / "a.md").write_text("pm", "utf-8")
    bundle = read_bundle(tmp_path)
    assert dict(bundle.attachments) == {"attachments/a.md": b"pm"}


def test_refuses_a_bundle_over_the_size_limit() -> None:
    data = zip_bytes(bundle_files(incident()))
    with pytest.raises(BundleError) as err:
        read_bundle(data, BundleLimits(max_bundle_bytes=len(data) - 1))
    assert err.value.reason == "BUNDLE_TOO_LARGE"


def test_refuses_too_many_entries() -> None:
    files = bundle_files(incident())
    for i in range(5):
        files[f"attachments/{i}.md"] = b"x"
    with pytest.raises(BundleError) as err:
        read_bundle(zip_bytes(files), BundleLimits(max_entries=4))
    assert err.value.reason == "TOO_MANY_ENTRIES"


def test_refuses_an_entry_that_inflates_beyond_the_limit() -> None:
    files = bundle_files(incident())
    files["attachments/bomb.md"] = b"0" * 200_000  # compresses to a few hundred bytes
    data = zip_bytes(files)
    assert len(data) < 10_000
    with pytest.raises(BundleError) as err:
        read_bundle(data, BundleLimits(max_entry_bytes=100_000))
    assert err.value.reason == "ENTRY_TOO_LARGE"


def test_refuses_too_much_uncompressed_content() -> None:
    files = bundle_files(incident())
    for i in range(4):
        files[f"attachments/{i}.md"] = b"0" * 50_000
    with pytest.raises(BundleError) as err:
        read_bundle(zip_bytes(files), BundleLimits(max_total_bytes=150_000))
    assert err.value.reason == "BUNDLE_TOO_LARGE"


@pytest.mark.parametrize(
    "name",
    ["../evil.md", "attachments/../../evil.md", "/etc/passwd", "C:/x.md"],
)
def test_refuses_unsafe_paths(name: str) -> None:
    files = bundle_files(incident())
    files[name] = b"x"
    with pytest.raises(BundleError) as err:
        read_bundle(zip_bytes(files))
    assert err.value.reason == "UNSAFE_PATH"


def test_refuses_a_symlink_entry() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in bundle_files(incident()).items():
            zf.writestr(name, data)
        link = zipfile.ZipInfo("attachments/link.md")
        link.external_attr = 0o120777 << 16  # S_IFLNK
        zf.writestr(link, "/etc/passwd")
    with pytest.raises(BundleError) as err:
        read_bundle(buf.getvalue())
    assert err.value.reason == "UNSAFE_PATH"


def test_refuses_unexpected_entries() -> None:
    files = bundle_files(incident())
    files["run.sh"] = b"rm -rf /"
    with pytest.raises(BundleError) as err:
        read_bundle(zip_bytes(files))
    assert err.value.reason == "UNEXPECTED_ENTRY"


def test_refuses_a_bundle_without_manifest_or_incidents() -> None:
    with pytest.raises(BundleError) as err:
        read_bundle(zip_bytes({"manifest.json": json.dumps(MANIFEST).encode()}))
    assert err.value.reason == "MISSING_INCIDENTS"
    with pytest.raises(BundleError) as err:
        read_bundle(zip_bytes({"incidents.jsonl": b""}))
    assert err.value.reason == "MISSING_MANIFEST"


def test_refuses_what_is_not_a_zip() -> None:
    with pytest.raises(BundleError) as err:
        read_bundle(b"not a zip")
    assert err.value.reason == "NOT_A_ZIP"


def test_refuses_a_symlink_in_a_directory(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text(json.dumps(MANIFEST), "utf-8")
    (tmp_path / "incidents.jsonl").write_bytes(jsonl(incident()))
    (tmp_path / "attachments").mkdir()
    target = tmp_path.parent / "outside.md"
    target.write_text("secret", "utf-8")
    try:
        (tmp_path / "attachments" / "link.md").symlink_to(target)
    except OSError:
        pytest.skip("symlinks need privileges on this platform")
    with pytest.raises(BundleError) as err:
        read_bundle(tmp_path)
    assert err.value.reason == "UNSAFE_PATH"


# --- manifest ----------------------------------------------------------------------------------


def test_valid_manifest() -> None:
    manifest = ImportValidator().manifest(json.dumps(MANIFEST).encode())
    assert manifest.schema_version == "1.0"
    assert manifest.services == ("demo",)
    assert manifest.source_systems == ("jira",)
    assert manifest.exported_by == "sre-team"


@pytest.mark.parametrize(
    "manifest",
    [
        {**MANIFEST, "schemaVersion": "2.0"},
        {**MANIFEST, "services": []},
        {**MANIFEST, "services": ["Not_A_Key"]},
        {**MANIFEST, "exportedAt": "yesterday"},
        {**MANIFEST, "extra": 1},
        {k: v for k, v in MANIFEST.items() if k != "exportedBy"},
    ],
)
def test_invalid_manifest(manifest: dict[str, Any]) -> None:
    with pytest.raises(ManifestError):
        ImportValidator().manifest(json.dumps(manifest).encode())


def test_manifest_that_is_not_json() -> None:
    with pytest.raises(ManifestError) as err:
        ImportValidator().manifest(b"{not json")
    assert err.value.reason == "MALFORMED_JSON"


# --- incidents ---------------------------------------------------------------------------------


def validate(*records: Any, manifest: dict[str, Any] | None = None, attachments: Any = None):
    validator = ImportValidator()
    m = validator.manifest(json.dumps(manifest or MANIFEST).encode())
    return validator.incidents(jsonl(*records), m, attachments or {})


def test_valid_records_are_parsed() -> None:
    result = validate(
        incident(
            severity="critical",
            alerts=[{"name": "HighErrorRate", "labels": {"namespace": "shop"}}],
            symptoms="5xx on checkout",
            contributingFactors=["no canary"],
            resolution="rolled back",
            postmortem={"markdown": "# PM"},
            links=[{"label": "ticket", "url": "https://jira.local/INC-1"}],
        ),
        incident("INC-2", evidenceSnapshot={"metrics": []}),
    )
    assert result.skipped == []
    first, second = result.records
    assert first.line == 1
    assert first.record.source_key == "jira:INC-1"
    assert first.record.alerts[0].name == "HighErrorRate"
    assert first.record.postmortem_markdown == "# PM"
    assert first.record.evidence_snapshot is None
    assert second.line == 2
    assert second.record.evidence_snapshot == {"metrics": []}


def test_blank_lines_are_ignored() -> None:
    result = validate(incident(), "", "   ", incident("INC-2"))
    assert [r.line for r in result.records] == [1, 4]
    assert result.total == 2


def test_malformed_lines_are_skipped_with_a_reason() -> None:
    result = validate(incident(), '{"sourceSystem": "jira", "sourceId": "INC-9", broken', "[1, 2]")
    assert [r.line for r in result.records] == [1]
    reasons = [(s.line, s.reason) for s in result.skipped]
    assert reasons == [(2, SkipReason.MALFORMED_JSON), (3, SkipReason.SCHEMA_INVALID)]
    assert result.total == 3


@pytest.mark.parametrize(
    "record",
    [
        incident(rootCause="short"),
        incident(rootCauseCategory="WEATHER"),
        incident(startedAt="not a date"),
        incident(title="x" * 301),
        incident(unknown="field"),
        incident(postmortem={"attachment": "attachments/../../etc/passwd.md"}),
        incident(postmortem={"attachment": "secrets.txt"}),
        incident(links=[{"url": "not a uri"}]),
        {k: v for k, v in incident().items() if k != "rootCause"},
    ],
)
def test_schema_violations_are_skipped(record: dict[str, Any]) -> None:
    result = validate(record)
    assert result.records == []
    assert [s.reason for s in result.skipped] == [SkipReason.SCHEMA_INVALID]


def test_skip_details_never_quote_content() -> None:
    secret = "hunter2-very-secret-value"  # noqa: S105 - test value, not a credential
    result = validate(incident(rootCause=secret[:5]), incident("INC-2", title=secret * 20))
    for skipped in result.skipped:
        assert secret[:5] not in (skipped.detail or "")
        assert "hunter" not in (skipped.detail or "")
    assert result.skipped[0].detail == "/rootCause: minLength"


def test_duplicates_are_skipped() -> None:
    result = validate(incident(), incident(), incident(title="changed but same key"))
    assert [r.line for r in result.records] == [1]
    assert [(s.line, s.reason, s.source_id) for s in result.skipped] == [
        (2, SkipReason.DUPLICATE, "INC-1"),
        (3, SkipReason.DUPLICATE, "INC-1"),
    ]


def test_services_and_source_systems_outside_the_manifest_are_skipped() -> None:
    result = validate(incident(service="other"), incident("INC-2", sourceSystem="servicenow"))
    assert [s.reason for s in result.skipped] == [
        SkipReason.SERVICE_NOT_IN_MANIFEST,
        SkipReason.SOURCE_SYSTEM_NOT_IN_MANIFEST,
    ]


def test_resolved_before_started_is_skipped() -> None:
    result = validate(incident(resolvedAt="2026-10-01T09:00:00Z"))
    assert [s.reason for s in result.skipped] == [SkipReason.INVALID_TIME_RANGE]


def test_postmortem_attachments_must_exist_and_be_text() -> None:
    ok = incident(postmortem={"attachment": "attachments/pm.md"})
    missing = incident("INC-2", postmortem={"attachment": "attachments/none.md"})
    binary = incident("INC-3", postmortem={"attachment": "attachments/bin.md"})
    result = validate(
        ok,
        missing,
        binary,
        attachments={"attachments/pm.md": b"# PM", "attachments/bin.md": b"\xff\xfe\x00"},
    )
    assert [r.record.postmortem_markdown for r in result.records] == ["# PM"]
    assert [s.reason for s in result.skipped] == [
        SkipReason.ATTACHMENT_MISSING,
        SkipReason.ATTACHMENT_NOT_TEXT,
    ]


def test_too_many_lines_are_refused() -> None:
    validator = ImportValidator(max_records=2)
    m = validator.manifest(json.dumps(MANIFEST).encode())
    with pytest.raises(BundleError) as err:
        validator.incidents(jsonl(incident(), incident("2"), incident("3")), m, {})
    assert err.value.reason == "TOO_MANY_RECORDS"


def test_incidents_that_are_not_utf8_are_refused() -> None:
    validator = ImportValidator()
    m = validator.manifest(json.dumps(MANIFEST).encode())
    with pytest.raises(BundleError) as err:
        validator.incidents(b"\xff\xfe", m, {})
    assert err.value.reason == "NOT_UTF8"
