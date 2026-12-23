from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.config_db import connect

ALL_COMPANIES = "*"

# What the Approver 1 column says, with no email, for a supplier that is always
# on a purchase order. Matching the PO is the approval, so nobody is named.
_PO_SUPPLIER_NAMES = {"po supplier", "po", "card manager"}
# A PO supplier that is paid before its invoice arrives: once matched, the
# invoice goes straight to bank reconciliation, not to a payment section.
_PAID_IN_ADVANCE_NAMES = {"paid in advance"}


# ---------------------------------------------------------------------------
# Approval Matrix — admin-maintained routing rules mapping (company,
# supplier) to Approver 1 and an optional Approver 2. This SQLite store is
# for tests and demo mode; production uses PostgreSQL (postgres_config.py).
#
# If a nominal invoice's supplier is not on the matrix for its company, the
# invoice is flagged for manual review rather than sent to somebody -- see
# InvoiceLifecycle.register_in_sage.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Approver:
    name: str
    email: str


@dataclass(frozen=True)
class ApprovalMatrixEntry:
    id: int
    company: str
    supplier: str
    approver1: Approver
    approver2: Approver | None = None

    @property
    def is_po_supplier(self) -> bool:
        return is_po_supplier_route(self.approver1.name, self.approver1.email)

    @property
    def is_paid_in_advance(self) -> bool:
        return is_paid_in_advance_route(self.approver1.name, self.approver1.email)


def is_po_supplier_route(approver1_name: str | None, approver1_email: str | None) -> bool:
    return (
        (approver1_name or "").strip().casefold()
        in _PO_SUPPLIER_NAMES | _PAID_IN_ADVANCE_NAMES
        and not (approver1_email or "").strip()
    )


def is_paid_in_advance_route(
    approver1_name: str | None, approver1_email: str | None
) -> bool:
    return (
        (approver1_name or "").strip().casefold() in _PAID_IN_ADVANCE_NAMES
        and not (approver1_email or "").strip()
    )


_DEFAULT_ENTRIES: list[tuple[str, str, Approver, Approver | None]] = [
    (
        "Acme Trading Ltd",
        "Supplier Ltd",
        Approver(name="Jordan Blake", email="jordan.blake@example.test"),
        Approver(name="Sam Ellis", email="sam.ellis@example.test"),
    ),
    (
        "Acme Trading Ltd",
        "Northgate Supplies",
        Approver(name="Jordan Blake", email="jordan.blake@example.test"),
        None,
    ),
    (
        "Northfield Manufacturing",
        "Supplier Ltd",
        Approver(name="Priya Nair", email="priya.nair@example.test"),
        Approver(name="Chris Adeyemi", email="chris.adeyemi@example.test"),
    ),
    (
        "Riverside Logistics",
        "Northgate Supplies",
        Approver(name="Morgan Reyes", email="morgan.reyes@example.test"),
        None,
    ),
]


class ApprovalMatrixStore:
    def __init__(self, database_path: Path | None = None) -> None:
        self.database_path = database_path
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT COUNT(*) AS n FROM approval_matrix"
            ).fetchone()
            if not existing["n"]:
                for company, supplier, approver1, approver2 in _DEFAULT_ENTRIES:
                    self._insert(connection, company, supplier, approver1, approver2)
                connection.commit()

    def list(self) -> list[ApprovalMatrixEntry]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM approval_matrix ORDER BY company, supplier"
            ).fetchall()
        return [_row_to_entry(row) for row in rows]

    def find(self, company: str, supplier: str) -> ApprovalMatrixEntry | None:
        company_key = company.strip().casefold()
        supplier_key = supplier.strip().casefold()
        fallback: ApprovalMatrixEntry | None = None
        for entry in self.list():
            if entry.supplier.strip().casefold() != supplier_key:
                continue
            if entry.company.strip().casefold() == company_key:
                return entry
            if entry.company == ALL_COMPANIES:
                fallback = entry
        return fallback

    def find_exact(self, company: str, supplier: str) -> ApprovalMatrixEntry | None:
        return find_exact_entry(self.list(), company, supplier)

    def create(
        self,
        *,
        company: str,
        supplier: str,
        approver1_name: str,
        approver1_email: str,
        approver2_name: str | None = None,
        approver2_email: str | None = None,
    ) -> ApprovalMatrixEntry:
        approver1 = Approver(name=approver1_name, email=approver1_email)
        approver2 = (
            Approver(name=approver2_name, email=approver2_email or "")
            if approver2_name
            else None
        )
        with self._connect() as connection:
            try:
                cursor = self._insert(connection, company, supplier, approver1, approver2)
                connection.commit()
            except sqlite3.IntegrityError as error:
                raise ValueError(
                    f"An approval matrix entry for '{company}' / '{supplier}' already exists."
                ) from error
            entry_id = cursor.lastrowid
        return ApprovalMatrixEntry(
            id=entry_id, company=company, supplier=supplier, approver1=approver1, approver2=approver2
        )

    def update(self, entry_id: int, **fields: object) -> ApprovalMatrixEntry:
        allowed = {
            "company",
            "supplier",
            "approver1_name",
            "approver1_email",
            "approver2_name",
            "approver2_email",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown approval matrix fields: {', '.join(sorted(unknown))}.")
        if not fields:
            existing = self._get_by_id(entry_id)
            if existing is None:
                raise KeyError(f"Approval matrix entry {entry_id} was not found.")
            return existing
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self._connect() as connection:
            try:
                cursor = connection.execute(
                    f"UPDATE approval_matrix SET {assignments} WHERE id = ?",
                    (*fields.values(), entry_id),
                )
                connection.commit()
            except sqlite3.IntegrityError as error:
                raise ValueError(
                    "An approval matrix entry for that company and supplier "
                    "already exists."
                ) from error
            if cursor.rowcount == 0:
                raise KeyError(f"Approval matrix entry {entry_id} was not found.")
        result = self._get_by_id(entry_id)
        if result is None:
            raise RuntimeError(
                f"Approval matrix entry {entry_id} disappeared after it was updated."
            )
        return result

    def delete(self, entry_id: int) -> None:
        with self._connect() as connection:
            cursor = connection.execute("DELETE FROM approval_matrix WHERE id = ?", (entry_id,))
            connection.commit()
            if cursor.rowcount == 0:
                raise KeyError(f"Approval matrix entry {entry_id} was not found.")

    def delete_by_supplier(self, supplier: str) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM approval_matrix WHERE supplier = ? COLLATE NOCASE", (supplier,)
            )
            connection.commit()
            return cursor.rowcount

    def delete_by_company(self, company: str) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM approval_matrix WHERE company = ? COLLATE NOCASE", (company,)
            )
            connection.commit()
            return cursor.rowcount

    def _get_by_id(self, entry_id: int) -> ApprovalMatrixEntry | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM approval_matrix WHERE id = ?", (entry_id,)
            ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def _insert(
        self,
        connection: sqlite3.Connection,
        company: str,
        supplier: str,
        approver1: Approver,
        approver2: Approver | None,
    ) -> sqlite3.Cursor:
        return connection.execute(
            """
            INSERT INTO approval_matrix (
                company, supplier, approver1_name, approver1_email,
                approver2_name, approver2_email
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                company,
                supplier,
                approver1.name,
                approver1.email,
                approver2.name if approver2 else None,
                approver2.email if approver2 else None,
            ),
        )

    def _connect(self) -> sqlite3.Connection:
        return connect(self.database_path)


def _row_to_entry(row: sqlite3.Row) -> ApprovalMatrixEntry:
    approver2 = (
        Approver(name=row["approver2_name"], email=row["approver2_email"] or "")
        if row["approver2_name"]
        else None
    )
    return ApprovalMatrixEntry(
        id=row["id"],
        company=row["company"],
        supplier=row["supplier"],
        approver1=Approver(name=row["approver1_name"], email=row["approver1_email"]),
        approver2=approver2,
    )


def find_exact_entry(
    entries: list[ApprovalMatrixEntry], company: str, supplier: str
) -> ApprovalMatrixEntry | None:
    """The entry for exactly this company (or ALL_COMPANIES) and supplier,
    ignoring capitalisation. Shared by the SQLite and PostgreSQL stores."""
    company_key = company.strip().casefold()
    supplier_key = supplier.strip().casefold()
    return next(
        (
            entry
            for entry in entries
            if entry.company.strip().casefold() == company_key
            and entry.supplier.strip().casefold() == supplier_key
        ),
        None,
    )
