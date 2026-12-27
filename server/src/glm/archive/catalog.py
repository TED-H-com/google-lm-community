"""Which tables and columns an archive carries, in which order, and why.

Rules (documented for feature authors in docs/api/archive.md):

- Every table the notebook schema owns is data, discovered from the data dictionary, except
  tables the database maintains itself (see ``glm.store.archive.dictionary``), the migration
  journal (recorded in the manifest instead) and tables whose comment contains
  ``glm:archive=exclude`` (bookkeeping such as the restore mark).
- ``glm:archive=credential`` in a table comment marks the whole table as credential material;
  in a column comment it marks that column (which must be nullable). ``--without-credentials``
  leaves such rows out (and nulls such columns); a table with a foreign key to a table left out
  is left out too, so no dangling reference survives.
- ``glm:archive=seed`` in a table comment, a ``SINGLETON`` column, or an enforced numeric
  primary key constrained to one literal identifies a possible configuration table. Restore
  admission ignores only initialization rows recorded when they were created and still unchanged.
- ``glm:archive=clear`` in a column comment, or a nullable column named like a lease
  (``LOCKED_BY``, ``LEASE_UNTIL`` ...), describes a moment and is set to NULL after a restore.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from glm.archive.errors import UnsupportedColumn
from glm.store.archive import JOURNAL_TABLES, TableDef

EXCLUDE = "glm:archive=exclude"
CREDENTIAL = "glm:archive=credential"
SEED = "glm:archive=seed"
CLEAR = "glm:archive=clear"
LEASE_NAMES = frozenset(
    {"LOCKED_BY", "LOCKED_UNTIL", "LEASE_UNTIL", "LEASE_OWNER", "LEASED_BY", "LEASED_UNTIL"}
)
# Core tables that a freshly prepared notebook already has rows in.
HOUSEKEEPING = frozenset({"JOBS", "SCHEDULES", "AUDIT_LOG", "EMBEDDING_SETS"})


def marked(comment: str | None, marker: str) -> bool:
    return marker in (comment or "").lower()


def kind_of(data_type: str) -> str | None:
    """Map an Oracle data type (as USER_TAB_COLUMNS spells it) to an archive value kind."""
    if data_type in ("VARCHAR2", "NVARCHAR2", "CHAR", "NCHAR"):
        return "text"
    if data_type in ("NUMBER", "FLOAT"):
        return "number"
    if data_type in ("BINARY_FLOAT", "BINARY_DOUBLE"):
        return "double"
    if data_type == "DATE":
        return "date"
    if re.fullmatch(r"TIMESTAMP(\(\d\))?", data_type):
        return "timestamp"
    if re.fullmatch(r"TIMESTAMP(\(\d\))? WITH TIME ZONE", data_type):
        return "timestamp_tz"
    if re.fullmatch(r"TIMESTAMP(\(\d\))? WITH LOCAL TIME ZONE", data_type):
        return "timestamp_ltz"
    if data_type in ("CLOB", "NCLOB"):
        return "clob"
    return {
        "BLOB": "blob",
        "RAW": "raw",
        "JSON": "json",
        "VECTOR": "vector",
        "BOOLEAN": "boolean",
    }.get(data_type)


@dataclass
class PlanColumn:
    name: str
    data_type: str
    kind: str
    nullable: bool
    credential: bool = False
    clear: bool = False
    identity: str | None = None

    def manifest(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "name": self.name,
            "type": self.data_type,
            "kind": self.kind,
            "nullable": self.nullable,
        }
        if self.credential:
            item["credential"] = True
        if self.identity:
            item["identity"] = self.identity
        return item


@dataclass
class PlanTable:
    name: str
    columns: list[PlanColumn]
    role: str = "data"  # data | vectors
    credential: bool = False
    seed: bool = False
    omitted: str | None = None
    parents: list[tuple[str, str]] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)

    @property
    def redacted(self) -> set[str]:
        return {c.name for c in self.columns if c.credential}

    def manifest(self, without_credentials: bool) -> dict[str, Any]:
        item: dict[str, Any] = {
            "name": self.name,
            "role": self.role,
            "columns": [c.manifest() for c in self.columns],
            "parents": sorted({p for _, p in self.parents}),
        }
        if self.credential:
            item["credential"] = True
        if self.omitted:
            item["omitted"] = self.omitted
        if without_credentials and self.redacted and not self.omitted:
            item["redacted_columns"] = sorted(self.redacted)
        return item


def plan(
    tables: dict[str, TableDef], *, vector_tables: set[str], without_credentials: bool
) -> list[PlanTable]:
    """Archived tables in an order loading can follow (parents before children)."""
    planned: dict[str, PlanTable] = {}
    for table in tables.values():
        if table.name in JOURNAL_TABLES or marked(table.comment, EXCLUDE):
            continue
        if table.name.startswith("CHUNK_VEC_") and table.name not in vector_tables:
            # A vector table no embedding set referenced at the snapshot (being created/dropped).
            continue
        columns = []
        for column in table.columns:
            kind = kind_of(column.data_type)
            if kind is None:
                raise UnsupportedColumn(
                    f"Column {table.name}.{column.name} has type {column.data_type}, which "
                    "archives cannot carry. Nothing was written. Change the column to a "
                    "supported type or mark the table with 'glm:archive=exclude'."
                )
            credential = marked(column.comment, CREDENTIAL)
            if credential and not column.nullable:
                raise UnsupportedColumn(
                    f"Credential column {table.name}.{column.name} must be nullable (or mark "
                    "the whole table as credential material instead)."
                )
            columns.append(
                PlanColumn(
                    name=column.name,
                    data_type=column.data_type,
                    kind=kind,
                    nullable=column.nullable,
                    credential=credential,
                    clear=column.nullable
                    and (marked(column.comment, CLEAR) or column.name in LEASE_NAMES),
                    identity=column.identity,
                )
            )
        planned[table.name] = PlanTable(
            name=table.name,
            columns=columns,
            role="vectors" if table.name in vector_tables else "data",
            credential=marked(table.comment, CREDENTIAL),
            seed=table.has_singleton
            or marked(table.comment, SEED)
            or table.name in HOUSEKEEPING
            or table.name in vector_tables,
            parents=[(c, p) for c, p in table.parents],
        )
    for table in planned.values():
        table.parents = [(c, p) for c, p in table.parents if p in planned]
    if without_credentials:
        for table in planned.values():
            if table.credential:
                table.omitted = "credential material"
        changed = True
        while changed:
            changed = False
            for table in planned.values():
                if table.omitted:
                    continue
                parent = next((p for _, p in table.parents if planned[p].omitted), None)
                if parent:
                    table.omitted = f"refers to {parent}, which is left out"
                    changed = True
    return _ordered(planned)


def deferred_constraints(order: list[str], tables: dict[str, TableDef]) -> list[tuple[str, str]]:
    """(table, constraint) pairs a load in ``order`` must disable: FKs to a later or the same table.

    Computed from the *target's* dictionary, because system-generated constraint names differ
    between databases.
    """
    position = {name: i for i, name in enumerate(order)}
    result = []
    for name in order:
        table = tables.get(name)
        if table is None:
            continue
        for constraint, parent in table.parents:
            if parent in position and position[parent] >= position[name]:
                result.append((name, constraint))
    return result


def _ordered(planned: dict[str, PlanTable]) -> list[PlanTable]:
    """Kahn's algorithm by name; constraints inside cycles (and self-references) are deferred."""
    remaining = dict(planned)
    result: list[PlanTable] = []
    while remaining:
        ready = sorted(
            name
            for name, table in remaining.items()
            if all(p == name or p not in remaining for _, p in table.parents)
        )
        if not ready:
            # A cycle: load the alphabetically first table with its pending FKs deferred.
            name = min(remaining)
            table = remaining[name]
            table.deferred += [c for c, p in table.parents if p in remaining and p != name]
            ready = [name]
        for name in ready:
            table = remaining.pop(name)
            table.deferred += [c for c, p in table.parents if p == name]
            result.append(table)
    return result
