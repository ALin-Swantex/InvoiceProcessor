from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Iterable, Protocol, TypeVar


# ---------------------------------------------------------------------------
# Shared SQLite store for admin-maintained business configuration:
# Companies, Suppliers, and the Approval Matrix.
#
# The specification requires these to be "easy for an authorised member of
# staff to maintain... without having to change the underlying [workflow]
# code", hence the admin CRUD API (app/routers/admin.py). This SQLite store is
# for tests and demo mode; production uses PostgreSQL (app/postgres_config.py).
# ---------------------------------------------------------------------------


class _Named(Protocol):
    name: str
    aliases: tuple[str, ...]


_NamedT = TypeVar("_NamedT", bound=_Named)


def match_named(profiles: Iterable[_NamedT], name: str) -> _NamedT | None:
    """The profile whose canonical name or any alias is ``name``,
    case-insensitively. Shared by the SQLite and PostgreSQL company and
    supplier stores."""
    key = name.strip().casefold()
    profiles = list(profiles)
    # Canonical names first, so an alias cannot shadow another profile's name.
    for profile in profiles:
        if profile.name.strip().casefold() == key:
            return profile
    for profile in profiles:
        if any(alias.strip().casefold() == key for alias in profile.aliases):
            return profile
    return None


def ensure_identifiers_available(
    profiles: Iterable[_Named],
    name: str,
    aliases: Iterable[str],
    *,
    excluding_name: str | None = None,
    label: str = "Supplier",
) -> None:
    """Refuse a name or alias that another profile (other than
    ``excluding_name``) already uses as its name or an alias, ignoring
    capitalisation. ``label`` names the kind of profile in the error."""
    if not name:
        raise ValueError(f"A {label.lower()} name is required.")
    excluded_key = excluding_name.strip().casefold() if excluding_name else None
    requested = {name.strip().casefold(), *(alias.strip().casefold() for alias in aliases)}
    for profile in profiles:
        if profile.name.strip().casefold() == excluded_key:
            continue
        existing = {
            profile.name.strip().casefold(),
            *(alias.strip().casefold() for alias in profile.aliases),
        }
        if requested & existing:
            raise ValueError(
                f"{label} names and aliases must be unique regardless of "
                "capitalisation."
            )

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    name TEXT PRIMARY KEY,
    sharepoint_root_folder TEXT,
    company_folder TEXT NOT NULL,
    po_matching_folder TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '',
    vat_number TEXT,
    address TEXT
);

CREATE TABLE IF NOT EXISTS suppliers (
    name TEXT PRIMARY KEY,
    aliases TEXT NOT NULL DEFAULT '',
    default_company TEXT,
    contact_email TEXT,
    invoice_number_pattern TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_suppliers_name_nocase
ON suppliers(name COLLATE NOCASE);

-- Names are unique ignoring case, as in PostgreSQL (tests run on SQLite).
CREATE UNIQUE INDEX IF NOT EXISTS idx_companies_name_nocase
ON companies(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS approval_matrix (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    supplier TEXT NOT NULL,
    approver1_name TEXT NOT NULL,
    approver1_email TEXT NOT NULL,
    approver2_name TEXT,
    approver2_email TEXT,
    UNIQUE(company, supplier)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_approval_matrix_pair_nocase
ON approval_matrix(company COLLATE NOCASE, supplier COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS supplier_terms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    supplier TEXT NOT NULL,
    supplier_account_number TEXT,
    default_payment_method TEXT,
    payment_terms_notice TEXT,
    bank_account TEXT,
    UNIQUE(company, supplier_account_number)
);

CREATE TABLE IF NOT EXISTS process_configuration (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def config_database_path() -> Path:
    return Path(os.environ.get("CONFIG_DB_PATH", "runtime_data/config.db"))


def connect(database_path: Path | None = None) -> sqlite3.Connection:
    path = database_path or config_database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA)
    company_columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(companies)").fetchall()
    }
    if "sharepoint_root_folder" not in company_columns:
        connection.execute(
            "ALTER TABLE companies ADD COLUMN sharepoint_root_folder TEXT"
        )
    supplier_columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(suppliers)").fetchall()
    }
    if "invoice_number_pattern" not in supplier_columns:
        connection.execute(
            "ALTER TABLE suppliers ADD COLUMN invoice_number_pattern TEXT"
        )
    connection.execute(
        """
        UPDATE companies
        SET sharepoint_root_folder = CASE
            WHEN company_folder LIKE '%/Nominal Invoices'
            THEN substr(company_folder, 1, length(company_folder) - length('/Nominal Invoices'))
            ELSE company_folder
        END
        WHERE sharepoint_root_folder IS NULL OR sharepoint_root_folder = ''
        """
    )
    connection.execute(
        """
        UPDATE companies
        SET company_folder = sharepoint_root_folder || '/Nominal Invoices',
            po_matching_folder = sharepoint_root_folder || '/PO Invoices/PO Match'
        WHERE sharepoint_root_folder IS NOT NULL
          AND sharepoint_root_folder != ''
        """
    )
    connection.commit()
    return connection


def get_setting(key: str, default: str | None = None, *, database_path: Path | None = None) -> str | None:
    """Read an admin-tunable setting (e.g. the AI confidence threshold) from
    the process_configuration table. Falls back to `default` if unset."""
    if database_path is None and _use_postgres_configuration():
        from app.postgres_config import PostgresProcessConfigurationStore

        return PostgresProcessConfigurationStore().get(key, default)
    with connect(database_path) as connection:
        row = connection.execute(
            "SELECT value FROM process_configuration WHERE key = ?", (key,)
        ).fetchone()
    return row["value"] if row is not None else default


def set_setting(key: str, value: str, *, database_path: Path | None = None) -> None:
    if database_path is None and _use_postgres_configuration():
        from app.postgres_config import PostgresProcessConfigurationStore

        PostgresProcessConfigurationStore().set(key, value)
        return
    with connect(database_path) as connection:
        connection.execute(
            """
            INSERT INTO process_configuration (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        connection.commit()


class SQLiteProcessConfigurationStore:
    def __init__(self, database_path: Path | None = None) -> None:
        self.database_path = database_path

    def get(self, key: str, default: str | None = None) -> str | None:
        return get_setting(key, default, database_path=self.database_path)

    def set(self, key: str, value: str) -> None:
        set_setting(key, value, database_path=self.database_path)


def configuration_backend(invoice_backend: str | None = None) -> str:
    explicit_backend = os.environ.get("CONFIG_STORE_BACKEND")
    if explicit_backend is not None:
        backend = explicit_backend.strip().lower()
    else:
        selected_invoice_backend = (
            invoice_backend
            if invoice_backend is not None
            else os.environ.get("INVOICE_STORE_BACKEND", "postgres")
        ).strip().lower()
        backend = "postgres" if selected_invoice_backend == "postgres" else "sqlite"
    if backend not in {"sqlite", "postgres"}:
        raise ValueError(
            f"Unknown CONFIG_STORE_BACKEND '{backend}'. "
            "Expected 'sqlite' or 'postgres'."
        )
    return backend


def _use_postgres_configuration() -> bool:
    return configuration_backend() == "postgres"
