"""A supplier whose default payment method is CON (contra) or direct debit is
routed to the shared CON&DD payment queue, marked off with a date and optional notes, and then follows the
usual close steps (bank reconciliation, then complete)."""

from pathlib import Path

import pytest

from app.company_folders import CompanyFolderStructure
from app.invoice_lifecycle import InvoiceLifecycleError
from tests.helpers import client_for, lifecycle_with_invoice


def _approved_con_invoice(tmp_path: Path, payment_method: str = "CON"):
    lifecycle, store, invoice_id = lifecycle_with_invoice(tmp_path)
    lifecycle.supplier_terms_store.upsert(
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        default_payment_method=payment_method,
    )
    store.update_fields(
        invoice_id,
        status="Approved",
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        irj_number="000002",
    )
    return lifecycle, store, invoice_id


def test_con_supplier_is_routed_to_the_con_queue(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _approved_con_invoice(tmp_path)

    routed = lifecycle.auto_route_for_payment(invoice_id)

    assert routed.status == "Approved for Payment - CON&DD"
    assert routed.payment_method == "CON"
    assert not routed.is_foreign_payment


@pytest.mark.parametrize("spelling", ["Direct Debit", "D/D", "DD", "direct-debit"])
def test_direct_debit_shares_the_con_queue_and_is_marked_off(
    tmp_path: Path, spelling: str
) -> None:
    lifecycle, store, invoice_id = _approved_con_invoice(tmp_path, spelling)

    routed = lifecycle.auto_route_for_payment(invoice_id)
    assert routed.status == "Approved for Payment - CON&DD"
    assert routed.payment_method == "Direct Debit"

    marked = lifecycle.mark_contra_off(
        invoice_id, contra_date="2026-12-08", notes="On the bank feed", recorded_by="Pat"
    )
    assert marked.status == "Paid / Awaiting Bank Reconciliation"
    assert marked.payment_method == "Direct Debit"
    assert "marked off by direct debit" in marked.hold_reason


def test_marking_off_a_con_invoice_follows_the_close_steps(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _approved_con_invoice(tmp_path)
    lifecycle.auto_route_for_payment(invoice_id)

    marked = lifecycle.mark_contra_off(
        invoice_id, contra_date="2026-12-08", notes="Set against Tesco sales ledger", recorded_by="Pat"
    )

    assert marked.status == "Paid / Awaiting Bank Reconciliation"
    assert marked.payment_date == "2026-12-08"
    assert marked.payment_method == "CON"
    assert marked.paid_by == "Pat"
    assert "Set against Tesco sales ledger" in marked.hold_reason

    reconciled = lifecycle.mark_reconciled(
        invoice_id, reconciliation_date="2026-12-09", notes=None, recorded_by="Pat"
    )
    assert reconciled.status == "Reconciled / Complete"


def test_con_mark_off_notes_are_optional_but_the_date_is_not(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _approved_con_invoice(tmp_path)
    lifecycle.auto_route_for_payment(invoice_id)

    with pytest.raises(InvoiceLifecycleError, match="date"):
        lifecycle.mark_contra_off(invoice_id, contra_date=" ", notes=None, recorded_by="Pat")

    marked = lifecycle.mark_contra_off(
        invoice_id, contra_date="2026-12-08", notes="  ", recorded_by="Pat"
    )
    assert marked.status == "Paid / Awaiting Bank Reconciliation"


def test_only_a_con_invoice_can_be_marked_off(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _approved_con_invoice(tmp_path)

    with pytest.raises(InvoiceLifecycleError, match="CON"):
        lifecycle.mark_contra_off(
            invoice_id, contra_date="2026-12-08", notes=None, recorded_by="Pat"
        )


def test_company_folders_include_approved_for_payment_con_and_dd() -> None:
    structure = CompanyFolderStructure.from_root("Invoices/SWAN")

    assert structure.approved_con == "Invoices/SWAN/Approved for payment/CON&DD"


def test_approvers_cannot_mark_off_through_the_api(tmp_path: Path) -> None:
    client = client_for(tmp_path)
    assert client.post(
        "/api/auth/login",
        json={"username": "jordan.blake", "password": "ChangeMe-App1!"},
    ).status_code == 200

    response = client.post(
        "/api/invoices/1/mark-contra",
        json={"contra_date": "2026-12-08", "notes": None},
    )

    assert response.status_code == 403
