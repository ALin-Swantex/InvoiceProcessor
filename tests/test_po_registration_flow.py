"""PO invoices are registered in Dynamics or Card Manager (set per company),
then matched against their PO by Purchase Ledger, which is their approval:
matched, they are paid by their supplier's payment method, with no approvers.
A query is emailed to the person named and holds the invoice until it is
matched or rejected. Purchase Ledger can also reject at registration.
Nominal invoices keep their route through Sage and their approvers, and a
rejection there always needs a reason, emailed to the approvers."""

from pathlib import Path

import pytest

from app.invoice_lifecycle import InvoiceLifecycleError
from app.lifecycle.common import default_po_registration
from tests.helpers import lifecycle_with_invoice, login, make_client

JORDAN = "jordan.blake@example.test"
SAM = "sam.ellis@example.test"

PO_FIELDS = {
    "company": "Acme Trading Ltd",
    "supplier": "Supplier Ltd",
    "supplier_invoice_number": "INV-1",
    "purchase_order_number": "PO-100",
    "invoice_date": "2026-12-01",
    "invoice_value": 250.0,
    "currency": "GBP",
}


def _lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, system: str):
    """A lifecycle where Acme registers PO invoices in `system`, recording
    PDF moves and sent emails."""
    lifecycle, store, invoice_id = lifecycle_with_invoice(tmp_path)
    lifecycle.configuration_getter = lambda key, default=None: (
        system if key == "po_registration:acme trading ltd" else default
    )
    moves: list[str] = []
    monkeypatch.setattr(
        lifecycle, "_move_pdf_in_sharepoint", lambda invoice, folder, name: moves.append(folder)
    )
    emails: list[dict[str, str]] = []
    monkeypatch.setattr(
        "app.lifecycle.notifications.send_email_notification",
        lambda **email: emails.append(email) or True,
    )
    return lifecycle, store, invoice_id, moves, emails


def _registered(lifecycle, invoice_id: int, **overrides: object):
    lifecycle.confirm_and_route(invoice_id, **{**PO_FIELDS, **overrides})
    return lifecycle.register_in_sage(invoice_id, recorded_by="Pat")


def test_companies_start_with_the_agreed_po_registration_system() -> None:
    for company in ("LING", "GBCC", "PK", "GIFTED"):
        assert default_po_registration(company) == "card_manager"
    for company in ("SWAN", "CEL"):
        assert default_po_registration(company) == "dynamics"


@pytest.mark.parametrize(
    ("system", "status"),
    [
        ("dynamics", "Awaiting Dynamics Registration"),
        ("card_manager", "Awaiting Card Manager Registration"),
    ],
)
def test_a_po_invoice_goes_to_its_company_registration_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str, status: str
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system=system
    )

    routed = lifecycle.confirm_and_route(invoice_id, **PO_FIELDS)

    assert routed.status == status
    assert routed.invoice_type == "po"
    assert moves == ["Invoices/Acme Trading Ltd/PO Invoices/PO Match"]
    assert emails == []  # Purchase Ledger registers it; no PO matching email yet


def test_a_nominal_invoice_still_goes_to_sage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system="card_manager"
    )

    routed = lifecycle.confirm_and_route(
        invoice_id, **{**PO_FIELDS, "purchase_order_number": None}
    )

    assert routed.status == "Awaiting Sage Registration"
    assert routed.invoice_type == "nominal"


def test_a_registered_po_invoice_waits_in_po_matching_without_approvers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system="dynamics"
    )

    record = _registered(lifecycle, invoice_id)

    assert record.status == "Awaiting PO Matching"
    assert record.sage_registered_by == "Pat"
    assert record.approver1_email is None and record.approver2_email is None
    # Filed in PO Match at confirmation, then again there under its IRJ number.
    assert moves == ["Invoices/Acme Trading Ltd/PO Invoices/PO Match"] * 2
    assert emails == []


def _failing_payment_filing(lifecycle, monkeypatch: pytest.MonkeyPatch) -> None:
    """SharePoint refuses the move into a payment folder (Approved for payment/BACS)."""

    def move(invoice, folder: str, name: str) -> None:
        if "Approved for payment/" in folder:
            raise InvoiceLifecycleError(
                "SharePoint filing failed: timeout"
            )

    monkeypatch.setattr(lifecycle, "_move_pdf_in_sharepoint", move)


def test_a_po_match_whose_payment_filing_fails_waits_in_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The match is saved before the PDF is filed in its payment folder, so a
    # failed filing must not report the match as failed: the invoice waits in
    # Approved, where Purchase Ledger can retry the routing.
    lifecycle, _, invoice_id, _, _ = _lifecycle(tmp_path, monkeypatch, system="dynamics")
    lifecycle.supplier_terms_store.upsert(
        company="Acme Trading Ltd", supplier="Supplier Ltd", default_payment_method="BACS"
    )
    _registered(lifecycle, invoice_id)
    _failing_payment_filing(lifecycle, monkeypatch)

    matched = lifecycle.record_po_match(
        invoice_id, matched=True, notes=None, recorded_by="Pat"
    )

    assert matched.status == "Approved"
    monkeypatch.setattr(lifecycle, "_move_pdf_in_sharepoint", lambda invoice, folder, name: None)
    assert lifecycle.auto_route_for_payment(invoice_id).status == "Approved for Payment - BACS"


def test_a_final_approval_whose_payment_filing_fails_waits_in_approved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, _, invoice_id, _, _ = _lifecycle(tmp_path, monkeypatch, system="dynamics")
    lifecycle.supplier_terms_store.upsert(
        company="Acme Trading Ltd", supplier="Supplier Ltd", default_payment_method="BACS"
    )
    _registered(lifecycle, invoice_id, purchase_order_number=None)
    lifecycle.decide_approval(
        invoice_id, level=1, decision="approved", comments=None, recorded_by="Jordan"
    )
    _failing_payment_filing(lifecycle, monkeypatch)

    approved = lifecycle.decide_approval(
        invoice_id, level=2, decision="approved", comments=None, recorded_by="Sam"
    )

    assert approved.status == "Approved"
    assert approved.approver2_decision == "approved"


@pytest.mark.parametrize("system", ["dynamics", "card_manager"])
def test_po_matched_is_the_approval_and_it_is_paid_by_its_supplier_payment_method(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system=system
    )
    lifecycle.supplier_terms_store.upsert(
        company="Acme Trading Ltd", supplier="Supplier Ltd", default_payment_method="BACS"
    )
    _registered(lifecycle, invoice_id)

    matched = lifecycle.record_po_match(
        invoice_id, matched=True, notes=None, recorded_by="Pat"
    )

    assert matched.status == "Approved for Payment - BACS"
    assert matched.payment_method == "BACS"
    assert matched.approver1_decision is None
    assert moves[-1] == "Invoices/Acme Trading Ltd/Approved for payment/BACS"
    assert not [email for email in emails if email["recipient"] in (JORDAN, SAM)]


def test_a_po_query_is_emailed_to_the_person_named_and_held_until_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system="dynamics"
    )
    lifecycle.supplier_terms_store.upsert(
        company="Acme Trading Ltd", supplier="Supplier Ltd", default_payment_method="BACS"
    )
    _registered(lifecycle, invoice_id)
    query = "100 items received but the invoice charges for 120"

    with pytest.raises(InvoiceLifecycleError, match="email address"):
        lifecycle.record_po_match(
            invoice_id, matched=False, notes=query, purchasing_contact="Bal", recorded_by="Pat"
        )
    with pytest.raises(InvoiceLifecycleError, match="Describe the query"):
        lifecycle.record_po_match(
            invoice_id, matched=False, notes=" ", purchasing_contact="bal@example.test", recorded_by="Pat"
        )
    assert store.get(invoice_id).status == "Awaiting PO Matching"

    queried = lifecycle.record_po_match(
        invoice_id,
        matched=False,
        notes=query,
        query_category="quantity mismatch",
        purchasing_contact="bal@example.test",
        recorded_by="Pat",
    )

    assert queried.status == "PO Query / Matching Issue"
    assert queried.po_query_contact == "bal@example.test"
    assert moves[-1] == "On Hold - Queries"
    [sent] = emails
    assert sent["recipient"] == "bal@example.test"
    assert "PO-100" in sent["subject"] and "Supplier Ltd" in sent["subject"]
    for detail in (query, "quantity mismatch", "Pat", "GBP 250.00", "reply to this email"):
        assert detail in sent["body"]

    # Each query is its own email, to the same person or someone else.
    lifecycle.record_po_match(
        invoice_id, matched=False, notes="Any update?", purchasing_contact="bal@example.test", recorded_by="Pat"
    )
    assert [email["recipient"] for email in emails] == ["bal@example.test"] * 2
    assert moves.count("On Hold - Queries") == 1  # already on hold

    matched = lifecycle.record_po_match(
        invoice_id, matched=True, notes="Bal confirmed 120 were delivered", recorded_by="Pat"
    )

    assert matched.status == "Approved for Payment - BACS"
    assert matched.po_query_contact is None
    assert query in matched.po_query_notes
    assert "Bal confirmed 120 were delivered" in matched.po_query_notes


def test_a_po_invoice_can_be_rejected_in_po_matching_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system="dynamics"
    )
    _registered(lifecycle, invoice_id)

    with pytest.raises(InvoiceLifecycleError, match="reason"):
        lifecycle.reject_invoice(invoice_id, reason="", recorded_by="Pat")
    rejected = lifecycle.reject_invoice(
        invoice_id, reason="Charged for goods we never ordered", recorded_by="Pat"
    )

    assert rejected.status == "Rejected"
    assert moves[-1] == "Invoices/Rejected Invoices"


def test_a_po_invoice_held_for_an_approval_route_goes_to_po_matching_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system="dynamics"
    )
    registered = _registered(lifecycle, invoice_id)
    # Held in Needs Review by the earlier flow, which looked for its approvers.
    store.update_fields(invoice_id, status="Needs Review", review_reason="No approval route.")

    retried = lifecycle.register_in_sage(
        invoice_id, irj_number=str(registered.irj_number), recorded_by="Pat"
    )

    assert retried.status == "Awaiting PO Matching"
    assert retried.review_reason is None
    assert moves[-1] == "Invoices/Acme Trading Ltd/PO Invoices/PO Match"


def test_rejecting_a_nominal_invoice_also_needs_a_reason_and_emails_its_approvers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system="dynamics"
    )
    _registered(lifecycle, invoice_id, purchase_order_number=None)

    with pytest.raises(InvoiceLifecycleError, match="reason"):
        lifecycle.decide_approval(
            invoice_id, level=1, decision="rejected", comments=None, recorded_by="Jordan"
        )
    sent_before = len(emails)

    rejected = lifecycle.decide_approval(
        invoice_id, level=1, decision="rejected", comments="Not our order", recorded_by="Jordan"
    )

    assert rejected.status == "Rejected"
    approver_emails = [
        email for email in emails[sent_before:]
        if email["recipient"] in ("jordan.blake@example.test", "sam.ellis@example.test")
    ]
    assert sorted(email["recipient"] for email in approver_emails) == [
        "jordan.blake@example.test",
        "sam.ellis@example.test",
    ]
    for email in approver_emails:
        assert "rejected at approval by Jordan" in email["body"]
        assert "Not our order." in email["body"]
        assert "PO" not in email["body"]


@pytest.mark.parametrize(
    ("system", "po_number", "status"),
    [
        ("dynamics", "PO-100", "Awaiting Dynamics Registration"),
        ("card_manager", "PO-100", "Awaiting Card Manager Registration"),
        ("dynamics", None, "Awaiting Sage Registration"),
    ],
)
def test_purchase_ledger_can_reject_an_invoice_waiting_for_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    system: str,
    po_number: str | None,
    status: str,
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system=system
    )
    routed = lifecycle.confirm_and_route(
        invoice_id, **{**PO_FIELDS, "purchase_order_number": po_number}
    )
    assert routed.status == status

    with pytest.raises(InvoiceLifecycleError, match="reason"):
        lifecycle.reject_invoice(invoice_id, reason="  ", recorded_by="Pat")
    assert store.get(invoice_id).status == status

    rejected = lifecycle.reject_invoice(
        invoice_id, reason="Not one of our orders", recorded_by="Pat"
    )

    assert rejected.status == "Rejected"
    assert rejected.rejection_reason == "Not one of our orders"
    assert moves[-1] == "Invoices/Rejected Invoices"


@pytest.mark.parametrize("po_number", ["PO-100", None])
def test_the_irj_number_is_given_at_registration_not_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, po_number: str | None
) -> None:
    lifecycle, store, invoice_id, _, _ = _lifecycle(tmp_path, monkeypatch, system="dynamics")
    names: list[str] = []
    monkeypatch.setattr(
        lifecycle, "_move_pdf_in_sharepoint", lambda invoice, folder, name: names.append(name)
    )

    confirmed = lifecycle.confirm_and_route(
        invoice_id, **{**PO_FIELDS, "purchase_order_number": po_number}
    )
    assert confirmed.irj_number is None
    assert lifecycle.irj_generator.current("Acme Trading Ltd") is None

    registered = lifecycle.register_in_sage(invoice_id, recorded_by="Pat")

    assert registered.irj_number == "000001"
    # The invoice id keeps two suppliers' "invoice.pdf" apart until then.
    assert names == [f"invoice-{invoice_id}_invoice.pdf", "000001_invoice.pdf"]


def test_a_manual_company_must_be_given_its_irj_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, _, _ = _lifecycle(tmp_path, monkeypatch, system="dynamics")
    lifecycle.configuration_getter = lambda key, default=None: (
        "manual" if key == "irj_mode:acme trading ltd" else default
    )
    lifecycle.confirm_and_route(invoice_id, **PO_FIELDS)

    with pytest.raises(InvoiceLifecycleError, match="six digits"):
        lifecycle.register_in_sage(invoice_id, recorded_by="Pat")

    assert store.get(invoice_id).status == "Awaiting Dynamics Registration"


def test_rejecting_before_a_manual_irj_is_given_names_the_file_not_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system="dynamics"
    )
    settings = {"po_registration:acme trading ltd": "dynamics", "irj_mode:acme trading ltd": "manual"}
    lifecycle.configuration_getter = lambda key, default=None: settings.get(key, default)
    logged: list[str] = []
    monkeypatch.setattr(
        lifecycle, "_log_purchase_ledger", lambda **event: logged.append(event["message"])
    )
    routed = lifecycle.confirm_and_route(invoice_id, **PO_FIELDS)
    assert routed.irj_number is None

    lifecycle.reject_invoice(invoice_id, reason="Duplicate of a paper copy", recorded_by="Pat")

    assert logged and all("None" not in message for message in logged)
    assert f"Invoice {routed.original_filename} rejected by Pat" in " ".join(logged)
    assert emails and all("None" not in email["body"] for email in emails)


def test_admin_sets_where_a_company_registers_po_invoices(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "admin", "ChangeMe-Admin1!")

    saved = client.put(
        "/api/admin/irj-configurations/Acme%20Trading%20Ltd",
        json={"mode": "automatic", "po_registration": "card_manager"},
    )
    refused = client.put(
        "/api/admin/irj-configurations/Acme%20Trading%20Ltd",
        json={"mode": "automatic", "po_registration": "sage"},
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["po_registration"] == "card_manager"
    assert refused.status_code == 422
    settings = {
        setting["company"]: setting
        for setting in client.get("/api/irj-configurations").json()
    }
    assert settings["Acme Trading Ltd"]["po_registration"] == "card_manager"


def _make_po_supplier(lifecycle) -> None:
    """Mark Supplier Ltd as a PO supplier of Acme (no approver)."""
    routes = lifecycle.approval_matrix_store
    entry = routes.find_exact("Acme Trading Ltd", "Supplier Ltd")
    routes.update(
        entry.id, approver1_name="PO supplier", approver1_email="",
        approver2_name=None, approver2_email=None,
    )


def test_a_po_supplier_invoice_cannot_be_confirmed_without_its_po_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without this it would be registered in Sage, take an IRJ number and
    # then stop, because a PO supplier has no approver.
    lifecycle, store, invoice_id, moves, _ = _lifecycle(
        tmp_path, monkeypatch, system="card_manager"
    )
    _make_po_supplier(lifecycle)

    with pytest.raises(InvoiceLifecycleError, match="Supplier Ltd is a PO supplier"):
        lifecycle.confirm_and_route(
            invoice_id, **{**PO_FIELDS, "purchase_order_number": " "}
        )
    assert store.get(invoice_id).irj_number is None
    assert moves == []

    record = lifecycle.confirm_and_route(invoice_id, **PO_FIELDS)
    assert record.status == "Awaiting Card Manager Registration"


def test_admin_can_save_a_po_supplier_route_but_not_a_person_without_an_email(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    login(client, "admin", "ChangeMe-Admin1!")
    route = {"company": "Acme Trading Ltd", "supplier": "Supplier Ltd"}

    saved = client.post(
        "/api/admin/approval-matrix",
        json={**route, "approver1_name": "PO supplier", "approver1_email": ""},
    )
    assert saved.status_code == 200
    assert saved.json()["po_supplier"] is True

    entry_url = f"/api/admin/approval-matrix/{saved.json()['id']}"
    refused = client.put(
        entry_url, json={**route, "approver1_name": "Alice", "approver1_email": ""}
    )
    assert refused.status_code == 422
    assert "email" in refused.json()["detail"]
    created = client.post(
        "/api/admin/approval-matrix",
        json={**route, "approver1_name": "Alice", "approver1_email": " "},
    )
    assert created.status_code == 422

    person = client.put(
        entry_url,
        json={**route, "approver1_name": "Alice", "approver1_email": "alice@example.test"},
    )
    assert person.status_code == 200
    assert person.json()["po_supplier"] is False


def _make_paid_in_advance(lifecycle) -> None:
    """Mark Supplier Ltd as paid in advance by Acme: paid before its invoice
    arrives, so the invoice needs no approver and no payment."""
    routes = lifecycle.approval_matrix_store
    entry = routes.find_exact("Acme Trading Ltd", "Supplier Ltd")
    routes.update(
        entry.id, approver1_name="Paid in advance", approver1_email="",
        approver2_name=None, approver2_email=None,
    )


def test_a_paid_in_advance_invoice_goes_from_po_matching_to_bank_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, emails = _lifecycle(
        tmp_path, monkeypatch, system="card_manager"
    )
    # Its payment method would send it to a payment section; it must not.
    lifecycle.supplier_terms_store.upsert(
        company="Acme Trading Ltd", supplier="Supplier Ltd", default_payment_method="Foreign POA"
    )
    _make_paid_in_advance(lifecycle)
    assert _registered(lifecycle, invoice_id).status == "Awaiting PO Matching"

    queried = lifecycle.record_po_match(
        invoice_id,
        matched=False,
        notes="Invoice is for 12 cartons, we paid for 10",
        purchasing_contact="bal@example.test",
        recorded_by="Pat",
    )
    assert queried.status == "PO Query / Matching Issue"
    assert [email["recipient"] for email in emails] == ["bal@example.test"]

    resolved = lifecycle.record_po_match(
        invoice_id, matched=True, notes="Bal confirmed 12 were paid for", recorded_by="Pat"
    )

    assert resolved.status == "Paid / Awaiting Bank Reconciliation"
    assert resolved.payment_method == "Paid in advance"
    assert "Invoice is for 12 cartons" in resolved.po_query_notes
    assert "Bal confirmed 12 were paid for" in resolved.po_query_notes
    assert moves[-1] == "Invoices/Acme Trading Ltd/Paid"
    assert not [m for m in moves if "Approved for payment" in m]

    reconciled = lifecycle.mark_reconciled(
        invoice_id, reconciliation_date="2026-12-23", notes=None, recorded_by="Pat"
    )
    assert reconciled.status == "Reconciled / Complete"


def test_a_paid_in_advance_invoice_cannot_be_confirmed_without_its_po_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, moves, _ = _lifecycle(
        tmp_path, monkeypatch, system="card_manager"
    )
    _make_paid_in_advance(lifecycle)

    with pytest.raises(InvoiceLifecycleError, match="needs its PO number"):
        lifecycle.confirm_and_route(
            invoice_id, **{**PO_FIELDS, "purchase_order_number": None}
        )
    assert store.get(invoice_id).irj_number is None
    assert moves == []


def test_admin_can_save_a_paid_in_advance_route_without_an_email(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "admin", "ChangeMe-Admin1!")

    saved = client.post(
        "/api/admin/approval-matrix",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "approver1_name": "Paid in advance",
            "approver1_email": "",
        },
    )

    assert saved.status_code == 200
    assert saved.json()["paid_in_advance"] is True


def test_the_value_before_vat_is_saved_at_confirmation_and_can_be_corrected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id, _, _ = _lifecycle(
        tmp_path, monkeypatch, system="dynamics"
    )

    routed = lifecycle.confirm_and_route(
        invoice_id, **{**PO_FIELDS, "invoice_value": 420.0}, net_value=350.0
    )
    assert (routed.invoice_value, routed.net_value) == (420.0, 350.0)

    edited = lifecycle.edit_invoice_details(
        invoice_id, **{**PO_FIELDS, "invoice_value": 420.0}, net_value=340.0,
        recorded_by="Pat",
    )
    assert edited.net_value == 340.0
    assert store.get(invoice_id).net_value == 340.0
