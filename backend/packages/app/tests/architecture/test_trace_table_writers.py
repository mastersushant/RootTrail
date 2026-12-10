"""T053 / research R21 contract 4: only `roottrail_safety.trace` writes the trace tables.

Import-linter sees imports, not SQL. This test parses the source of every runtime package
(`backend/packages/*/src`, without the `*.testing` sub-packages, which are excluded from the
wheels) and fails on any statement outside `roottrail_safety.trace` that inserts into, updates,
deletes from, truncates, or drops/detaches partitions of `trace_step`, `evidence_item` or
`audit_event`. There is no exception, not even for `roottrail_app.jobs` (retention goes through
`roottrail_safety.trace.TraceRetentionPurger`).

Detected forms:

- raw SQL in string literals, f-strings and `+`-concatenations (`text(...)`, `exec_driver_sql`,
  psycopg): `INSERT INTO`, `UPDATE`, `DELETE FROM`, `TRUNCATE`, `MERGE INTO`, `COPY ... FROM`,
  `DROP TABLE` and `ALTER TABLE ... DETACH/DROP PARTITION` on the tables or their partitions
  (`trace_step_*`, schema-qualified or quoted);
- SQLAlchemy Core: `insert(t)`/`update(t)`/`delete(t)` imported from `sqlalchemy` (any dialect,
  any alias, `sa.insert(t)`) and `t.insert()`/`t.update()`/`t.delete()`, where `t` is a `Table`
  named after one of the tables in the same module, or an identifier that names one
  (`trace_step`, `TRACE_STEP_TABLE`, `tables.audit_event`, `AuditEvent`).
"""

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

PACKAGES_ROOT = Path(__file__).resolve().parents[3]
ALLOWED_PACKAGE = ("roottrail_safety", "trace")
TRACE_TABLES = ("trace_step", "evidence_item", "audit_event")

_TABLE = r'(?:"?\w+"?\s*\.\s*)?"?(?:trace_step|evidence_item|audit_event)\w*"?'
WRITE_SQL = re.compile(
    rf"""
    \b(?:
        INSERT\s+INTO\s+{_TABLE}
      | UPDATE\s+(?:ONLY\s+)?{_TABLE}\s+SET\b
      | DELETE\s+FROM\s+(?:ONLY\s+)?{_TABLE}
      | TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?(?:{_TABLE}\s*,\s*)*{_TABLE}
      | MERGE\s+INTO\s+{_TABLE}
      | COPY\s+{_TABLE}(?:\s*\([^)]*\))?\s+FROM\b
      | DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:{_TABLE}\s*,\s*)*{_TABLE}
      | ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_TABLE}\s+(?:DETACH|DROP)\s+PARTITION
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)
WRITE_FUNCTIONS = frozenset({"insert", "update", "delete"})
_TABLE_KEYS = tuple(name.replace("_", "") for name in TRACE_TABLES)


@dataclass(frozen=True, slots=True)
class Violation:
    path: str
    line: int
    what: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.what}"


def names_trace_table(identifier: str) -> bool:
    key = identifier.lower().replace("_", "")
    return any(table in key for table in _TABLE_KEYS)


def _identifier(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):  # metadata.tables["roottrail.trace_step"]
        index = node.slice
        if isinstance(index, ast.Constant) and isinstance(index.value, str):
            return index.value
    return None


def _string_value(node: ast.expr) -> str | None:
    """The literal text of a string expression; interpolations become `{}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "{}"
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _string_value(node.left), _string_value(node.right)
        if left is not None and right is not None:
            return left + right
    return None


class _Scanner(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.violations: list[Violation] = []
        self.sqlalchemy_names: set[str] = set()  # module aliases bound from `sqlalchemy...`
        self.write_functions: set[str] = set()  # insert/update/delete imported from sqlalchemy
        self.trace_table_names: set[str] = set()  # names bound to Table("trace_step", ...)
        self._strings_seen: set[int] = set()

    def _flag(self, node: ast.AST, what: str) -> None:
        self.violations.append(Violation(self.path, getattr(node, "lineno", 0), what))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name.split(".")[0] == "sqlalchemy":
                self.sqlalchemy_names.add(alias.asname or alias.name.split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if (node.module or "").split(".")[0] != "sqlalchemy":
            return
        for alias in node.names:
            bound = alias.asname or alias.name
            if alias.name in WRITE_FUNCTIONS:
                self.write_functions.add(bound)
            else:
                self.sqlalchemy_names.add(
                    bound
                )  # e.g. `from sqlalchemy.dialects import postgresql`

    def visit_Assign(self, node: ast.Assign) -> None:
        value = node.value
        if (
            isinstance(value, ast.Call)
            and _identifier(value.func) == "Table"
            and value.args
            and isinstance(value.args[0], ast.Constant)
            and isinstance(value.args[0].value, str)
            and value.args[0].value.split(".")[-1] in TRACE_TABLES
        ):
            for target in node.targets:
                name = _identifier(target)
                if name is not None:
                    self.trace_table_names.add(name)
        self.generic_visit(node)

    def _is_trace_table(self, node: ast.expr) -> bool:
        """`t`, `tables.audit_event`, `AuditEvent.__table__`: any name along the chain counts."""
        while True:
            name = _identifier(node)
            if name is not None and (name in self.trace_table_names or names_trace_table(name)):
                return True
            if isinstance(node, ast.Attribute | ast.Subscript):
                node = node.value
                continue
            return False

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        # insert(t) / sa.insert(t) / postgresql.insert(t)
        is_write_function = (isinstance(func, ast.Name) and func.id in self.write_functions) or (
            isinstance(func, ast.Attribute)
            and func.attr in WRITE_FUNCTIONS
            and isinstance(func.value, ast.Name)
            and func.value.id in self.sqlalchemy_names
        )
        if is_write_function and node.args and self._is_trace_table(node.args[0]):
            self._flag(node, f"SQLAlchemy {ast.unparse(node)}")
        # t.insert() / t.update() / t.delete()  (dict.update(x) etc. take arguments)
        if (
            isinstance(func, ast.Attribute)
            and func.attr in WRITE_FUNCTIONS
            and not node.args
            and self._is_trace_table(func.value)
        ):
            self._flag(node, f"SQLAlchemy {ast.unparse(node)}")
        self.generic_visit(node)

    def _check_string(self, node: ast.expr) -> bool:
        text = _string_value(node)
        if text is None:
            return False
        if WRITE_SQL.search(" ".join(text.split())):
            self._flag(node, f"SQL {' '.join(text.split())[:120]!r}")
        return True

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if self._check_string(node):
            return  # the operands were part of this string
        self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        self._check_string(node)
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                self.visit(part.value)

    def visit_Constant(self, node: ast.Constant) -> None:
        self._check_string(node)


def scan_source(source: str, path: str = "<string>") -> list[Violation]:
    scanner = _Scanner(path)
    scanner.visit(ast.parse(source, filename=path))
    return scanner.violations


def _module_parts(src_root: Path, file: Path) -> tuple[str, ...]:
    return file.relative_to(src_root).with_suffix("").parts


def runtime_sources() -> Iterator[tuple[Path, tuple[str, ...]]]:
    for src_root in sorted(PACKAGES_ROOT.glob("*/src")):
        for file in sorted(src_root.rglob("*.py")):
            parts = _module_parts(src_root, file)
            if "testing" in parts or "__pycache__" in file.parts:
                continue
            yield file, parts


def _is_allowed(parts: tuple[str, ...]) -> bool:
    return parts[: len(ALLOWED_PACKAGE)] == ALLOWED_PACKAGE


def test_only_safety_trace_writes_the_trace_tables() -> None:
    files = list(runtime_sources())
    assert any(parts[0] == "roottrail_app" for _, parts in files), "no runtime sources found"
    violations = [
        str(violation)
        for file, parts in files
        if not _is_allowed(parts)
        for violation in scan_source(
            file.read_text(encoding="utf-8"), file.relative_to(PACKAGES_ROOT).as_posix()
        )
    ]
    assert violations == [], (
        "only roottrail_safety.trace may write trace_step/evidence_item/audit_event "
        "(research R21 contract 4); use the safety trace/audit stores:\n" + "\n".join(violations)
    )


def test_the_scanner_sees_the_writes_inside_safety_trace() -> None:
    """Guards against a blind scanner: the stores in `roottrail_safety.trace` do write."""
    trace_files = [file for file, parts in runtime_sources() if _is_allowed(parts)]
    found = [
        violation
        for file in trace_files
        for violation in scan_source(file.read_text(encoding="utf-8"), file.name)
    ]
    if not any(file.name.endswith("_store.py") for file in trace_files):
        return  # the trace stores have not landed yet
    assert found, "no trace-table write detected in roottrail_safety.trace; the scanner is blind"


WRITES = [
    'text("INSERT INTO roottrail.trace_step (a) VALUES (:a)")',
    'f"INSERT INTO roottrail.audit_event ({COLUMNS}) VALUES (:a)"',
    '"UPDATE evidence_item " + "SET x = 1"',
    '"""\n  delete   from\n roottrail."audit_event" where id = :id"""',
    '"TRUNCATE roottrail.trace_step"',
    '"DROP TABLE IF EXISTS roottrail.trace_step_2026_01"',
    '"ALTER TABLE roottrail.trace_step DETACH PARTITION roottrail.trace_step_2026_01"',
    '"MERGE INTO evidence_item USING x ON true WHEN MATCHED THEN DO NOTHING"',
    "from sqlalchemy import insert\ninsert(trace_step_table).values(a=1)",
    "from sqlalchemy.dialects.postgresql import insert as pg_insert\npg_insert(tables.audit_event)",
    "import sqlalchemy as sa\nsa.delete(EVIDENCE_ITEM)",
    "from sqlalchemy import Table\nsteps = Table('trace_step', md)\nsteps.update()",
    "AuditEvent.__table__.delete()",
]
READS_AND_OTHER_WRITES = [
    'text("SELECT seq FROM roottrail.trace_step WHERE investigation_id = :id")',
    '"INSERT INTO roottrail.worker_call (id) VALUES (:id)"',
    '"UPDATE roottrail.investigation SET status = :s"',
    "counts.update(audit_events)",
    "from sqlalchemy import select\nselect(trace_step_table)",
    "from sqlalchemy import update\nupdate(investigation_table)",
    '"roottrail.trace_step.seq"',
    '"the audit_event update is described elsewhere"',
]


def test_scanner_flags_writes() -> None:
    for sample in WRITES:
        assert scan_source(sample), sample


def test_scanner_ignores_reads_and_other_tables() -> None:
    for sample in READS_AND_OTHER_WRITES:
        assert scan_source(sample) == [], sample
