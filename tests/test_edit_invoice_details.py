"""Purchase Ledger can correct an invoice's details while it waits in Sage
Registration or PO Matching. A changed PO number or company re-routes it by
the confirmation rule; any other correction keeps it where it is."""

from pathlib import Path

import pytest

from app.invoice_lifecycle import InvoiceLifecycleError
from tests.test_api import client_for
from tests.test_workflow_safety import _confirm, _lifecycle


def _edit(lifecycle, invoice_id: int, **overrides: object):
    invoice = lifecycle.invoice_store.get(invoice_id)
    fields: dict[str, object] = {
        "company": invoice.company,
        "supplier": invoice.supplier,
        "supplier_invoice_number": invoice.supplier_invoice_number,
        "purchase_order_number": invoice.po_number,
        "invoice_date": invoice.invoice_date,
        "invoice_value": invoice.invoice_value,
        "currency": invoice.currency,
    }
    fields.update(overrides)
    return lifecycle.edit_invoice_details(invoice_id, recorded_by="Pat", **fields)


def test_adding_a_po_moves_a_nominal_invoice_to_po_matching(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    routed = _confirm(lifecycle, invoice_id)
    assert routed.status == "Awaiting Sage Registration"

    record = _edit(lifecycle, invoice_id, purchase_order_number="PO-77")

    assert record.status == "Awaiting PO Matching"
    assert record.po_number == "PO-77"
    assert record.invoice_type == "po"
    assert record.irj_number == routed.irj_number


def test_removing_the_po_moves_the_invoice_to_sage_registration(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    routed = _confirm(lifecycle, invoice_id, purchase_order_number="PO-77")
    assert routed.status == "Awaiting PO Matching"

    record = _edit(lifecycle, invoice_id, purchase_order_number="  ")

    assert record.status == "Awaiting Sage Registration"
    assert record.po_number is None
    assert record.invoice_type == "nominal"
    assert record.irj_number == routed.irj_number


def test_other_corrections_keep_a_matched_po_invoice_in_sage_registration(
    tmp_path: Path,
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    routed = _confirm(lifecycle, invoice_id, purchase_order_number="PO-77")
    lifecycle.record_po_match(invoice_id, matched=True, notes=None)
    assert store.get(invoice_id).status == "Awaiting Sage Registration"

    record = _edit(
        lifecycle, invoice_id, invoice_value=120.5, supplier_invoice_number="INV-2"
    )

    assert record.status == "Awaiting Sage Registration"
    assert record.invoice_value == 120.5
    assert record.supplier_invoice_number == "INV-2"
    assert record.po_number == "PO-77"
    assert record.irj_number == routed.irj_number
    events = lifecycle.activity_feed.list_since(0, 100)
    assert events[-1].event_type == "invoice_details_edited"
    assert "Pat" in events[-1].message and "120.5" in events[-1].message


def test_an_edit_that_makes_a_duplicate_is_refused(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    _confirm(lifecycle, invoice_id)
    other = store.add_from_outlook(
        message={"id": "message-2"},
        attachment={"id": "attachment-2", "name": "other.pdf"},
        stored_path=tmp_path / "invoice.pdf",
    )
    _confirm(lifecycle, other.id, supplier_invoice_number="INV-9")

    with pytest.raises(InvoiceLifecycleError, match="duplicate"):
        _edit(lifecycle, invoice_id, supplier_invoice_number="INV-9")

    assert store.get(invoice_id).supplier_invoice_number == "INV-1"
    assert store.get(invoice_id).status == "Awaiting Sage Registration"


def test_details_cannot_be_edited_outside_registration_and_po_matching(
    tmp_path: Path,
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    _confirm(lifecycle, invoice_id)
    store.update_fields(invoice_id, status="Awaiting Approval 1")

    with pytest.raises(InvoiceLifecycleError, match="Sage Registration or PO Matching"):
        _edit(lifecycle, invoice_id, invoice_value=5.0)


def test_purchasing_cannot_edit_details_through_the_api(tmp_path: Path) -> None:
    client = client_for(tmp_path)
    assert client.post(
        "/api/auth/login",
        json={"username": "purchasing.team", "password": "ChangeMe-Pur1!"},
    ).status_code == 200

    response = client.post(
        "/api/invoices/1/edit-details",
        json={"company": "Acme Trading Ltd", "supplier": "Supplier Ltd"},
    )

    assert response.status_code == 403
