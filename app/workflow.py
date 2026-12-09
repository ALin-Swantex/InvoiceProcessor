from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app.statuses import Status


SAFE_REFERENCE = re.compile(r"[^A-Za-z0-9._-]+")
IRJ_NUMBER = re.compile(r"^[0-9]{6}$")
OUTLOOK_STAGING_PREFIX = re.compile(
    r"^outlook-[0-9a-f]{8,64}-(?P<filename>.+)$",
    re.IGNORECASE,
)


class RoutingValidationError(ValueError):
    pass


@dataclass(frozen=True)
class ConfirmedInvoice:
    invoice_id: str
    company: str
    company_folder: str
    original_filename: str
    irj_number: str | None
    defer_irj: bool = False
    purchase_order_number: str | None = None
    po_matching_folder: str | None = None
    purchase_ledger_recipient: str | None = None
    # Where a PO invoice is registered (the company's PO registration system).
    po_registration_status: str = Status.AWAITING_DYNAMICS_REGISTRATION


@dataclass(frozen=True)
class RoutingDecision:
    route: str
    status: str
    destination_folder: str
    destination_filename: str
    notification_recipient: str | None
    notification_reason: str | None


def route_confirmed_invoice(invoice: ConfirmedInvoice) -> RoutingDecision:
    _validate_common_fields(invoice)
    purchase_order_number = (invoice.purchase_order_number or "").strip()

    if purchase_order_number:
        if not (invoice.po_matching_folder or "").strip():
            raise RoutingValidationError(
                "A PO matching folder is required for a Purchase Order invoice."
            )
        if not (invoice.purchase_ledger_recipient or "").strip():
            raise RoutingValidationError(
                "A Purchase Ledger notification recipient is required for a "
                "Purchase Order invoice."
            )
        return RoutingDecision(
            route="purchase_order",
            status=invoice.po_registration_status,
            destination_folder=str(invoice.po_matching_folder),
            destination_filename=(
                clean_invoice_filename(invoice.original_filename)
                if invoice.defer_irj
                else prefixed_invoice_filename(
                    str(invoice.irj_number), invoice.original_filename
                )
            ),
            notification_recipient=str(invoice.purchase_ledger_recipient),
            notification_reason=(
                f"Invoice {invoice.invoice_id} requires matching against "
                f"Purchase Order {purchase_order_number} and goods-received information."
            ),
        )

    return RoutingDecision(
        route="nominal",
        status=Status.AWAITING_SAGE_REGISTRATION,
        destination_folder=invoice.company_folder,
        destination_filename=(
            clean_invoice_filename(invoice.original_filename)
            if invoice.defer_irj
            else prefixed_invoice_filename(
                str(invoice.irj_number), invoice.original_filename
            )
        ),
        notification_recipient=None,
        notification_reason=None,
    )


def _validate_common_fields(invoice: ConfirmedInvoice) -> None:
    required = {
        "invoice ID": invoice.invoice_id,
        "company": invoice.company,
        "company folder": invoice.company_folder,
        "original filename": invoice.original_filename,
    }
    missing = [name for name, value in required.items() if not value.strip()]
    if missing:
        raise RoutingValidationError(
            f"Missing required confirmed invoice data: {', '.join(missing)}."
        )
    if Path(invoice.original_filename).suffix.lower() != ".pdf":
        raise RoutingValidationError("The confirmed invoice must be a PDF.")
    if not invoice.defer_irj and (
        not invoice.irj_number
        or not IRJ_NUMBER.fullmatch(invoice.irj_number.strip())
    ):
        raise RoutingValidationError(
            "The IRJ number must contain exactly six digits."
        )


def prefixed_invoice_filename(irj_number: str, original_filename: str) -> str:
    safe_irj = SAFE_REFERENCE.sub("-", irj_number.strip()).strip("-._")
    if not safe_irj:
        raise RoutingValidationError("The IRJ number is not valid for a filename.")

    filename = Path(original_filename).name
    prefix = f"{safe_irj}_"
    if filename.casefold().startswith(prefix.casefold()):
        filename = filename[len(prefix):]
    return f"{prefix}{clean_invoice_filename(filename)}"


def clean_invoice_filename(original_filename: str) -> str:
    """Remove internal Outlook staging keys from a user-facing PDF name."""
    filename = Path(original_filename).name
    while match := OUTLOOK_STAGING_PREFIX.match(filename):
        filename = match.group("filename")
    return filename
