"""Reads a historical-import bundle from a zip or a directory (research R6, FR-033).

Layout: `manifest.json`, `incidents.jsonl` and optional `attachments/**`, either at the top level
or under one common top-level folder. The reader is the first line of defence against hostile
uploads: it refuses bundles over the size limits (compressed and uncompressed, per entry and in
total, read in bounded chunks, so a zip bomb never inflates past the limit), too many entries,
absolute or `..` paths, backslashes, drive letters, links and any entry outside the layout. Every
refusal is a `BundleError` with a reason code and no content.
"""

import io
import stat
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Final

__all__ = ["Bundle", "BundleError", "BundleLimits", "read_bundle"]

MANIFEST: Final = "manifest.json"
INCIDENTS: Final = "incidents.jsonl"
ATTACHMENTS: Final = "attachments/"
_CHUNK: Final = 64 * 1024
_MiB: Final = 1024 * 1024


class BundleError(Exception):
    """The bundle is refused as a whole; `reason` is a fixed code (never content)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class BundleLimits:
    max_bundle_bytes: int = 100 * _MiB
    """Size of the uploaded zip (or of all files of a directory)."""
    max_entries: int = 10_000
    max_entry_bytes: int = 50 * _MiB
    """Uncompressed size of one entry."""
    max_total_bytes: int = 500 * _MiB
    """Uncompressed size of all entries."""


@dataclass(frozen=True, slots=True)
class Bundle:
    manifest: bytes
    incidents: bytes
    attachments: Mapping[str, bytes] = field(default_factory=dict[str, bytes])


def read_bundle(source: bytes | Path, limits: BundleLimits | None = None) -> Bundle:
    """Read a zip (bytes) or a bundle directory."""
    limits = limits or BundleLimits()
    if isinstance(source, Path):
        return _assemble(_read_directory(source, limits))
    return _assemble(_read_zip(source, limits))


def _safe_name(name: str) -> str:
    if "\\" in name or name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        raise BundleError("UNSAFE_PATH")
    parts = PurePosixPath(name).parts
    if any(p in ("..", ".") for p in parts) or "\x00" in name:
        raise BundleError("UNSAFE_PATH")
    return name


def _read_zip(data: bytes, limits: BundleLimits) -> dict[str, bytes]:
    if len(data) > limits.max_bundle_bytes:
        raise BundleError("BUNDLE_TOO_LARGE")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, ValueError) as exc:
        raise BundleError("NOT_A_ZIP") from exc
    with archive:
        infos = archive.infolist()
        if len(infos) > limits.max_entries:
            raise BundleError("TOO_MANY_ENTRIES")
        files: dict[str, bytes] = {}
        total = 0
        for info in infos:
            name = _safe_name(info.filename)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise BundleError("UNSAFE_PATH")
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                raise BundleError("ENCRYPTED_ENTRY")
            content = _read_entry(archive, info, limits, total)
            total += len(content)
            if name in files:
                raise BundleError("DUPLICATE_ENTRY")
            files[name] = content
        return files


def _read_entry(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, limits: BundleLimits, total: int
) -> bytes:
    # The header sizes can lie: count what actually inflates.
    out = bytearray()
    try:
        with archive.open(info) as handle:
            while chunk := handle.read(_CHUNK):
                out += chunk
                if len(out) > limits.max_entry_bytes:
                    raise BundleError("ENTRY_TOO_LARGE")
                if total + len(out) > limits.max_total_bytes:
                    raise BundleError("BUNDLE_TOO_LARGE")
    except (zipfile.BadZipFile, OSError, NotImplementedError, EOFError) as exc:
        raise BundleError("CORRUPT_ZIP") from exc
    return bytes(out)


def _read_directory(root: Path, limits: BundleLimits) -> dict[str, bytes]:
    if not root.is_dir():
        raise BundleError("NOT_A_DIRECTORY")
    files: dict[str, bytes] = {}
    total = 0
    count = 0
    for path in sorted(root.rglob("*")):
        count += 1
        if count > limits.max_entries:
            raise BundleError("TOO_MANY_ENTRIES")
        if path.is_symlink():
            raise BundleError("UNSAFE_PATH")
        if path.is_dir():
            continue
        if not path.is_file():
            raise BundleError("UNSAFE_PATH")
        size = path.stat().st_size
        if size > limits.max_entry_bytes:
            raise BundleError("ENTRY_TOO_LARGE")
        total += size
        if total > min(limits.max_total_bytes, limits.max_bundle_bytes):
            raise BundleError("BUNDLE_TOO_LARGE")
        name = _safe_name(path.relative_to(root).as_posix())
        files[name] = path.read_bytes()
    return files


def _strip_root(files: dict[str, bytes]) -> dict[str, bytes]:
    if MANIFEST in files or INCIDENTS in files:
        return files
    roots = {name.split("/", 1)[0] for name in files}
    if len(roots) != 1 or not all("/" in name for name in files):
        return files
    prefix = next(iter(roots)) + "/"
    return {name[len(prefix) :]: data for name, data in files.items()}


def _assemble(files: dict[str, bytes]) -> Bundle:
    files = _strip_root(files)
    attachments: dict[str, bytes] = {}
    for name in files:
        if name in (MANIFEST, INCIDENTS):
            continue
        if not name.startswith(ATTACHMENTS) or name == ATTACHMENTS:
            raise BundleError("UNEXPECTED_ENTRY")
        attachments[name] = files[name]
    if MANIFEST not in files:
        raise BundleError("MISSING_MANIFEST")
    if INCIDENTS not in files:
        raise BundleError("MISSING_INCIDENTS")
    return Bundle(manifest=files[MANIFEST], incidents=files[INCIDENTS], attachments=attachments)
