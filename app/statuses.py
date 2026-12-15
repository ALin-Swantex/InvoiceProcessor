"""Every invoice status, in workflow order.

The values are stored in the database and shown in the UI (app/static/js/core.js
uses the same strings), so one only ever changes with a migration.
"""

from __future__ import annotations


class Status:
    AWAITING_EXTRACTION = "Awaiting AI Extraction"
    NEEDS_REVIEW = "Needs Review"
    # Held while confirm_and_route works on an invoice, so a second confirm
    # cannot allocate another IRJ number.
    PROCESSING_CONFIRMATION = "Processing Confirmation"
    # Held while any other stage moves an invoice on (see
    # InvoiceLifecycle._claimed), so two actions cannot both run.
    PROCESSING_UPDATE = "Processing Update"

    # PO invoices wait here once registered (Dynamics or Card Manager) until
    # Purchase Ledger matches them against the PO; matching is their approval.
    AWAITING_PO_MATCHING = "Awaiting PO Matching"
    PO_QUERY = "PO Query / Matching Issue"
    # Nominal invoices are registered in Sage; PO invoices in Dynamics or
    # Card Manager, depending on the company.
    AWAITING_SAGE_REGISTRATION = "Awaiting Sage Registration"
    AWAITING_DYNAMICS_REGISTRATION = "Awaiting Dynamics Registration"
    AWAITING_CARD_MANAGER_REGISTRATION = "Awaiting Card Manager Registration"

    AWAITING_APPROVAL_1 = "Awaiting Approval 1"
    AWAITING_APPROVAL_2 = "Awaiting Approval 2"
    WORKFLOW_ISSUE = "Workflow Issue / On Hold"

    APPROVED = "Approved"
    PAYMENT_ROUTING_ISSUE = "Payment Routing Issue / On Hold"
    APPROVED_BACS = "Approved for Payment - BACS"
    APPROVED_BANKLINE = "Approved for Payment - Bankline"
    APPROVED_FOREIGN_POA = "Approved for Payment - Foreign POA"
    # Settled by contra against the supplier's customer account (CON) or
    # collected by direct debit (DD); payment_method says which.
    APPROVED_CON = "Approved for Payment - CON&DD"
    # Older records only; current code routes foreign payments to
    # APPROVED_FOREIGN_POA.
    FOREIGN_AWAITING_ALLOCATION = "Foreign Payment / Awaiting Allocation"

    PAID = "Paid / Awaiting Bank Reconciliation"
    RECONCILED = "Reconciled / Complete"

    REJECTED = "Rejected"
    CANCELLED_DUPLICATE = "Cancelled - Duplicate"
    STATEMENT_FILED = "Statement Filed"
    # Set aside at extraction: the model was sure the PDF is not an invoice
    # (a delivery note, a report).
    NOT_AN_INVOICE = "Not an Invoice"
    # Filed at extraction: the model was sure the PDF is a customs declaration.
    CUSTOMS_DECLARATION = "Customs Declaration"


def awaiting_approval(level: int) -> str:
    return Status.AWAITING_APPROVAL_1 if level == 1 else Status.AWAITING_APPROVAL_2


def processing_approval(level: int) -> str:
    """Held while an approval decision is being saved (like
    PROCESSING_CONFIRMATION)."""
    return f"Processing Approval {level}"


# An invoice is in one of these only while an action works on it; one left there
# was interrupted (see InvoiceLifecycle.release_stuck_claims).
PROCESSING_STATUSES = (
    Status.PROCESSING_CONFIRMATION,
    Status.PROCESSING_UPDATE,
    processing_approval(1),
    processing_approval(2),
)


REGISTRATION_STATUSES = (
    Status.AWAITING_SAGE_REGISTRATION,
    Status.AWAITING_DYNAMICS_REGISTRATION,
    Status.AWAITING_CARD_MANAGER_REGISTRATION,
)


TERMINAL_STATUSES = (
    Status.RECONCILED,
    Status.STATEMENT_FILED,
    Status.REJECTED,
    Status.CANCELLED_DUPLICATE,
    Status.NOT_AN_INVOICE,
    Status.CUSTOMS_DECLARATION,
)
