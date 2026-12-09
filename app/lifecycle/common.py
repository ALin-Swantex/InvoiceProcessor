"""Errors, constants and small helpers shared by the lifecycle stages."""

from __future__ import annotations

from datetime import datetime
import os
import sqlite3
from zoneinfo import ZoneInfo

from app.activity_feed import ROLE_APPROVER_1, ROLE_APPROVER_2
from app.statuses import Status


class InvoiceLifecycleError(ValueError):
    """Raised for business-rule violations (invalid state transitions,
    unknown company, etc.). Callers should map this to HTTP 422/409."""


def _is_unique_violation(error: BaseException) -> bool:
    """True for a unique-constraint failure from SQLite or PostgreSQL (psycopg)."""
    if isinstance(error, sqlite3.IntegrityError):
        return True
    return type(error).__name__ == "UniqueViolation"


AUTO_CONFIRM_ACTOR = "AI auto-confirm"
DUPLICATE_CHECK_ACTOR = "Automatic duplicate check"

# The company SharePoint folder (a CompanyFolderStructure attribute) for each
# status. _folder_for_status handles the rest: Awaiting AI Extraction (the
# Incoming folder), PO queries (the central On Hold - Queries folder) and the
# registration statuses (PO Match for a PO invoice, Nominal Invoices for Sage);
# statuses with no folder at all keep the PDF where it is.
STATUS_FOLDERS = {
    Status.AWAITING_PO_MATCHING: "po_match",
    Status.AWAITING_APPROVAL_1: "nominal_approver_1",
    Status.AWAITING_APPROVAL_2: "nominal_approver_2",
    Status.WORKFLOW_ISSUE: "nominal_on_hold",
    Status.APPROVED: "approved_for_payment",
    Status.PAYMENT_ROUTING_ISSUE: "approved_for_payment",
    Status.APPROVED_BACS: "approved_bacs",
    Status.APPROVED_BANKLINE: "approved_bankline",
    Status.APPROVED_FOREIGN_POA: "approved_foreign_poa",
    Status.APPROVED_CON: "approved_con",
    Status.PAID: "paid",
    Status.RECONCILED: "reconciled",
}


# Where a company registers its PO invoices (nominal invoices always go to
# Sage). Admin can change it per company; this is the starting setting.
PO_REGISTRATION_STATUSES = {
    "dynamics": Status.AWAITING_DYNAMICS_REGISTRATION,
    "card_manager": Status.AWAITING_CARD_MANAGER_REGISTRATION,
}
_CARD_MANAGER_COMPANIES = {"ling", "gbcc", "pk", "gifted"}
REGISTRATION_SYSTEM_NAMES = {
    Status.AWAITING_SAGE_REGISTRATION: "Sage",
    Status.AWAITING_DYNAMICS_REGISTRATION: "Dynamics",
    Status.AWAITING_CARD_MANAGER_REGISTRATION: "Card Manager",
}


# Companies that copy IRJ numbers from paper records unless Admin says otherwise.
_MANUAL_IRJ_COMPANIES = {"swan", "cel"}


def irj_mode_setting_key(company: str) -> str:
    return f"irj_mode:{company.strip().casefold()}"


def default_irj_mode(company: str) -> str:
    return (
        "manual"
        if company.strip().casefold() in _MANUAL_IRJ_COMPANIES
        else "automatic"
    )


def po_registration_setting_key(company: str) -> str:
    return f"po_registration:{company.strip().casefold()}"


def default_po_registration(company: str) -> str:
    return (
        "card_manager"
        if company.strip().casefold() in _CARD_MANAGER_COMPANIES
        else "dynamics"
    )


class InvoiceExtractionUnavailableError(InvoiceLifecycleError):
    pass


def purchase_ledger_email() -> str:
    return os.environ.get(
        "PURCHASE_LEDGER_NOTIFICATION_EMAIL", "purchase-ledger@example.test"
    )


def approver_role(level: int) -> str:
    return ROLE_APPROVER_1 if level == 1 else ROLE_APPROVER_2


def approval_timers(requested_at: str | None) -> dict[str, object]:
    """The approval reminder fields: reset for a new wait that started at
    ``requested_at``, or cleared (None) when the invoice leaves approval."""
    return {
        "approval_requested_at": requested_at,
        "approval_reminder_sent_at": None,
        "approval_hold_started_at": None,
        "approval_hold_reminder_sent_at": None,
    }


def _append_history_entry(
    existing: str | None,
    label: str,
    detail: str,
) -> str:
    timestamp = datetime.now(ZoneInfo("Europe/London")).strftime(
        "%d/%m/%Y %H:%M %Z"
    )
    entry = f"[{timestamp}] {label}: {detail.strip()}"
    return f"{existing.rstrip()}\n\n{entry}" if existing else entry
