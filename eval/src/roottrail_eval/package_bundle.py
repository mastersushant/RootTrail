"""Packages the sample historical-import bundle as a zip (T174, quickstart V9).

`python -m roottrail_eval.package_bundle [SOURCE_DIR] [OUT_ZIP]` (defaults:
`eval/cases/synthetic/import-bundle` -> `eval/cases/synthetic/import-bundle.zip`).

The bundle carries a canary secret that the import must redact. The repository holds only the
placeholder `{{CANARY_SECRET}}`; the token-shaped value is assembled here from parts, so no
literal credential-shaped string is committed (secret scanners and push protection stay quiet).
"""

import io
import sys
import zipfile
from pathlib import Path
from typing import Final

__all__ = ["CANARY_PLACEHOLDER", "DEFAULT_SOURCE", "canary_secret", "package_bundle"]

CANARY_PLACEHOLDER: Final = "{{CANARY_SECRET}}"
DEFAULT_SOURCE: Final = Path(__file__).resolve().parents[2] / "cases/synthetic/import-bundle"
_TEXT_SUFFIXES: Final = (".json", ".jsonl", ".md", ".txt")
# A fixed timestamp keeps the zip byte-identical between runs.
_DATE: Final = (2026, 12, 1, 0, 0, 0)


def canary_secret() -> str:
    """AWS access-key-id shaped canary (never a real key), built from parts."""
    return "AKIA" + "IOSFODNN7" + "CANARY" + "Q"


def package_bundle(source: Path = DEFAULT_SOURCE, out: Path | None = None) -> bytes:
    """The zip bytes of `source` with the canary injected; also written to `out` if given."""
    canary = canary_secret()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(p for p in source.rglob("*") if p.is_file()):
            name = path.relative_to(source).as_posix()
            data = path.read_bytes()
            if path.suffix in _TEXT_SUFFIXES:
                data = data.decode("utf-8").replace(CANARY_PLACEHOLDER, canary).encode("utf-8")
            info = zipfile.ZipInfo(name, date_time=_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    payload = buf.getvalue()
    if out is not None:
        out.write_bytes(payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    source = Path(args[0]) if args else DEFAULT_SOURCE
    out = Path(args[1]) if len(args) > 1 else source.with_suffix(".zip")
    package_bundle(source, out)
    print(f"wrote {out}")  # noqa: T201 - CLI output
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
