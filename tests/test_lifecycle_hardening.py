"""Workflow steps must not overwrite newer state, leak IRJ numbers or strand PDFs."""

import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.approval_matrix import ApprovalMatrixStore
from app.activity_feed import ActivityFeedStore
from app.ai_extraction import ExtractionResult
from app.companies import CompanyStore
from app.document_classification import DocumentClassification
from app.invoice_lifecycle import InvoiceLifecycle, InvoiceLifecycleError
from app.invoices import InvoiceStore
from app.irj import IrjNumberGenerator
from app.statuses import Status
from app.suppliers import SupplierStore
from tests.helpers import confirm_invoice, lifecycle_with_invoice


def _lifecycle(tmp_path: Path) -> tuple[InvoiceLifecycle, InvoiceStore, int]:
    pdf = tmp_path / "invoice.pdf"
    pdf.write_bytes(b"%PDF-1.7\n%%EOF")
    store = InvoiceStore(tmp_path / "invoices.db")
    record = store.add_from_outlook(
        message={"id": "message-1"},
        attachment={"id": "attachment-1", "name": "invoice.pdf"},
        stored_path=pdf,
    )
    lifecycle = InvoiceLifecycle(
        store,
        IrjNumberGenerator(tmp_path / "irj.db"),
        ActivityFeedStore(tmp_path / "activity.db"),
        None,
        companies_store=CompanyStore(tmp_path / "config.db"),
        approval_matrix_store=ApprovalMatrixStore(tmp_path / "config.db"),
        suppliers_store=SupplierStore(tmp_path / "config.db"),
        classification_runner=lambda path: DocumentClassification(
            document_type="invoice", confidence=0.99, reason="Looks like an invoice."
        ),
    )
    return lifecycle, store, record.id


def _confirm_fields(**overrides: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "company": "Acme Trading Ltd",
        "supplier": "Supplier Ltd",
        "supplier_invoice_number": "INV-1",
        "purchase_order_number": None,
        "invoice_date": "2026-08-31",
        "invoice_value": 100.0,
        "currency": "GBP",
    }
    fields.update(overrides)
    return fields


def _result(**overrides: object) -> ExtractionResult:
    values: dict[str, object] = {
        "company": "Acme Trading Ltd",
        "supplier": "Supplier Ltd",
        "supplier_invoice_number": "INV-1",
        "purchase_order_number": None,
        "invoice_date": "2026-08-31",
        "invoice_value": 100.0,
        "currency": "GBP",
        "confidence": 0.99,
        "needs_review": False,
        "field_confidences": {},
        "warnings": (),
    }
    values.update(overrides)
    return ExtractionResult(**values)  # type: ignore[arg-type]


# 1. Races --------------------------------------------------------------------


def test_stale_extraction_does_not_overwrite_a_confirmed_invoice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    flagged_moves: list[int] = []
    original_move_to_flagged = lifecycle._move_to_flagged

    def record_flagged(invoice: object) -> None:
        flagged_moves.append(invoice.id)  # type: ignore[attr-defined]
        original_move_to_flagged(invoice)  # type: ignore[arg-type]

    monkeypatch.setattr(lifecycle, "_move_to_flagged", record_flagged)

    def extraction_while_purchase_ledger_confirms(path: Path) -> ExtractionResult:
        lifecycle.confirm_and_route(invoice_id, **_confirm_fields())
        return _result()

    lifecycle.extraction_runner = extraction_while_purchase_ledger_confirms

    with pytest.raises(InvoiceLifecycleError):
        lifecycle.run_extraction(invoice_id)

    record = store.get(invoice_id)
    assert record.status == "Awaiting Sage Registration"
    assert flagged_moves == []


def test_two_concurrent_registrations_allocate_only_one_irj(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    lifecycle.confirm_and_route(invoice_id, **_confirm_fields())
    generator = lifecycle.irj_generator
    real_generate = generator.generate
    calls: list[str] = []
    nested_errors: list[Exception] = []

    def generate_while_second_registration_arrives(company: str | None = None) -> str:
        calls.append(str(company))
        if len(calls) == 1:
            try:
                lifecycle.register_in_sage(invoice_id, recorded_by="Pat")
            except InvoiceLifecycleError as error:
                nested_errors.append(error)
        return real_generate(company)

    generator.generate = generate_while_second_registration_arrives  # type: ignore[method-assign]

    record = lifecycle.register_in_sage(invoice_id, recorded_by="Pat")

    assert len(calls) == 1
    assert len(nested_errors) == 1
    assert record.status == "Awaiting Approval 1"
    assert record.irj_number == "000001"
    assert generator.current("Acme Trading Ltd") == "000001"


def test_failed_confirmation_returns_the_invoice_to_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(invoice_id, status="Needs Review")

    def broken_move(*args: object, **kwargs: object) -> None:
        raise InvoiceLifecycleError("SharePoint filing failed")

    monkeypatch.setattr(lifecycle, "_move_pdf_in_sharepoint", broken_move)

    with pytest.raises(InvoiceLifecycleError, match="SharePoint filing failed"):
        lifecycle.confirm_and_route(invoice_id, **_confirm_fields())

    record = store.get(invoice_id)
    assert record.status == "Needs Review"
    assert record.irj_number is None  # none is given before registration


def test_failed_auto_confirm_does_not_overwrite_a_manual_confirm(
    tmp_path: Path,
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    stale = store.update_fields(
        invoice_id,
        status="Needs Review",
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        supplier_invoice_number="INV-1",
    )
    store.update_fields(invoice_id, status="Awaiting Sage Registration")

    returned = lifecycle._auto_confirm(stale, _result())

    assert returned.status == "Awaiting Sage Registration"
    assert store.get(invoice_id).status == "Awaiting Sage Registration"


# 2. Flagging for review ------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        "Workflow Issue / On Hold",
        "Processing Approval 1",
        "Rejected",
        "Cancelled - Duplicate",
        "Statement Filed",
        "Reconciled / Complete",
    ],
)
def test_flag_for_review_refuses_held_processing_and_finished_invoices(
    tmp_path: Path, status: str
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(
        invoice_id,
        status=status,
        company="Acme Trading Ltd",
        review_return_status="Awaiting Approval 1",
    )

    with pytest.raises(InvoiceLifecycleError, match="cannot be flagged"):
        lifecycle.flag_for_review(invoice_id, reason="Check this")

    record = store.get(invoice_id)
    assert record.status == status
    assert record.review_return_status == "Awaiting Approval 1"


def test_flag_for_review_still_holds_an_active_invoice(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(
        invoice_id, status="Awaiting Approval 1", company="Acme Trading Ltd"
    )

    record = lifecycle.flag_for_review(invoice_id, reason="Wrong cost centre")

    assert record.status == "Workflow Issue / On Hold"
    assert record.review_return_status == "Awaiting Approval 1"


def test_flag_for_review_from_extraction_goes_to_needs_review(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)

    record = lifecycle.flag_for_review(invoice_id, reason="Unreadable scan")

    assert record.status == "Needs Review"
    assert record.review_reason == "Unreadable scan"


# 3. Canonical company and supplier names -----------------------------------


def test_confirm_stores_canonical_names_for_aliases(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)

    record = lifecycle.confirm_and_route(
        invoice_id, **_confirm_fields(company="Acme", supplier="Supplier Limited")
    )

    assert record.company == "Acme Trading Ltd"
    assert record.supplier == "Supplier Ltd"


def test_duplicate_check_uses_canonical_names(tmp_path: Path) -> None:
    lifecycle, store, first_id = _lifecycle(tmp_path)
    store.update_fields(
        first_id,
        status="Awaiting Sage Registration",
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        supplier_invoice_number="INV-1",
        irj_number="000001",
    )
    second = store.add_from_outlook(
        message={"id": "message-2"},
        attachment={"id": "attachment-2", "name": "again.pdf"},
        stored_path=tmp_path / "invoice.pdf",
    )

    record = lifecycle.confirm_and_route(
        second.id, **_confirm_fields(company="Acme", supplier="Supplier Limited")
    )

    assert record.status == "Needs Review"
    assert record.duplicate_of_invoice_id == first_id
    assert record.company == "Acme Trading Ltd"
    assert record.supplier == "Supplier Ltd"


def test_an_invoice_is_not_a_duplicate_of_its_own_cancelled_resends(
    tmp_path: Path,
) -> None:
    # The supplier emails the same invoice three times. Both resends are
    # cancelled as duplicates of the first, which must still route and stay
    # editable rather than be flagged as a duplicate of its own resends.
    lifecycle, store, original = _lifecycle(tmp_path)
    lifecycle.extraction_runner = lambda path: ExtractionResult(
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        supplier_invoice_number="INV-1",
        purchase_order_number=None,
        invoice_date="2026-08-31",
        invoice_value=100.0,
        currency="GBP",
        confidence=0.99,
        needs_review=False,
        field_confidences={},
        warnings=(),
    )
    lifecycle.run_extraction(original)
    resends = []
    for name in ("resend-1", "resend-2"):
        pdf = tmp_path / f"{name}.pdf"
        pdf.write_bytes(b"%PDF-1.7\n%%EOF")
        resend = store.add_from_outlook(
            message={"id": name},
            attachment={"id": name, "name": f"{name}.pdf"},
            stored_path=pdf,
        )
        resends.append(lifecycle.run_extraction(resend.id))

    assert [r.status for r in resends] == ["Cancelled - Duplicate"] * 2
    assert [r.duplicate_of_invoice_id for r in resends] == [original, original]

    routed = lifecycle.confirm_and_route(original, **_confirm_fields())

    assert routed.status == "Awaiting Sage Registration"
    assert routed.duplicate_of_invoice_id is None
    edited = lifecycle.edit_invoice_details(
        original,
        **_confirm_fields(invoice_date="2026-09-01"),
        recorded_by="Purchase Ledger",
    )
    assert edited.invoice_date == "2026-09-01"


# 4. Statement detection ------------------------------------------------------


def test_failed_statement_move_is_not_saved_as_an_invoice_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    lifecycle.classification_runner = lambda path: DocumentClassification(
        document_type="statement", confidence=0.97, reason="Statement of account."
    )
    attempts: list[int] = []

    def flaky_move(invoice: object) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise InvoiceLifecycleError("SharePoint filing failed: timeout")

    monkeypatch.setattr(lifecycle, "_move_to_flagged", flaky_move)

    with pytest.raises(InvoiceLifecycleError, match="timeout"):
        lifecycle.run_extraction(invoice_id)

    # Saved as a statement for review even though the PDF is still in
    # Incoming: left in "Awaiting AI Extraction" nothing would retry it.
    record = store.get(invoice_id)
    assert record.status == "Needs Review"
    assert record.document_type == "statement"


# 5. Rejection notice retries ------------------------------------------------


def test_rejection_notice_is_retried_only_for_recent_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, recent_id = _lifecycle(tmp_path)
    now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
    old = store.add_from_outlook(
        message={"id": "message-2"},
        attachment={"id": "attachment-2", "name": "old.pdf"},
        stored_path=tmp_path / "invoice.pdf",
        created_at=(now - timedelta(days=200)).isoformat(),
    )
    old_po = store.add_from_outlook(
        message={"id": "message-3"},
        attachment={"id": "attachment-3", "name": "old-po.pdf"},
        stored_path=tmp_path / "invoice.pdf",
        created_at=(now - timedelta(days=200)).isoformat(),
    )
    store.update_fields(
        recent_id,
        status="Rejected",
        approver1_decision="rejected",
        approver1_date=(now - timedelta(days=1)).isoformat(),
    )
    store.update_fields(
        old.id,
        status="Rejected",
        approver1_decision="rejected",
        approver1_date=(now - timedelta(days=90)).isoformat(),
    )
    store.update_fields(old_po.id, status="Rejected", rejection_reason="Wrong PO")
    sent: list[str] = []
    monkeypatch.setattr(
        "app.lifecycle.notifications.send_email_notification",
        lambda *, recipient, subject, body: sent.append(subject) or True,
    )

    lifecycle.process_scheduled_notifications(now=now)

    assert sent == ["Invoice (invoice.pdf) rejected"]


# 6. Sage registration retry -------------------------------------------------


def test_sage_retry_refuses_a_different_irj(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    lifecycle.configuration_getter = lambda key, default=None: (
        "manual" if key.startswith("irj_mode:") else default
    )
    store.update_fields(
        invoice_id,
        status="Needs Review",
        invoice_type="nominal",
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        irj_number="000005",
        sage_registered_at="2026-11-20T10:00:00+00:00",
    )

    with pytest.raises(InvoiceLifecycleError, match="cannot be changed"):
        lifecycle.register_in_sage(
            invoice_id, irj_number="000006", recorded_by="Purchase Ledger"
        )

    assert store.get(invoice_id).irj_number == "000005"


def test_purchase_ledger_can_change_an_automatically_allocated_irj(
    tmp_path: Path,
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)  # Acme: automatic IRJs
    store.update_fields(
        invoice_id,
        status="Awaiting Sage Registration",
        invoice_type="po",
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        irj_number="000005",
    )

    lifecycle.register_in_sage(
        invoice_id, irj_number="004321", recorded_by="Purchase Ledger"
    )

    assert store.get(invoice_id).irj_number == "004321"


def test_automatic_irj_skips_a_number_purchase_ledger_typed(tmp_path: Path) -> None:
    lifecycle, store, first = _lifecycle(tmp_path)  # Acme: automatic IRJs
    lifecycle.confirm_and_route(first, **_confirm_fields())
    lifecycle.register_in_sage(first, irj_number="000001", recorded_by="Purchase Ledger")
    second = store.add_from_outlook(
        message={"id": "message-2"},
        attachment={"id": "attachment-2", "name": "second.pdf"},
        stored_path=tmp_path / "invoice.pdf",
    )

    lifecycle.confirm_and_route(
        second.id, **_confirm_fields(supplier_invoice_number="INV-2")
    )

    registered = lifecycle.register_in_sage(second.id, recorded_by="Purchase Ledger")

    assert registered.irj_number == "000002"


def test_an_irj_taken_while_registering_is_reported_not_crashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PostgreSQL's unique (company, IRJ) index (migration 007), emulated here,
    # catches another request taking the number between the check and the save.
    lifecycle, store, first = _lifecycle(tmp_path)
    with sqlite3.connect(tmp_path / "invoices.db") as connection:
        connection.execute(
            "CREATE UNIQUE INDEX company_irj ON invoices (lower(company), irj_number) "
            "WHERE company IS NOT NULL AND irj_number IS NOT NULL"
        )
    other = store.add_from_outlook(
        message={"id": "message-2"},
        attachment={"id": "attachment-2", "name": "other.pdf"},
        stored_path=tmp_path / "invoice.pdf",
    )
    store.update_fields(other.id, company="Acme Trading Ltd", irj_number="000001")
    monkeypatch.setattr(store, "get_by_irj_number", lambda *args, **kwargs: None)
    lifecycle.confirm_and_route(first, **_confirm_fields())

    with pytest.raises(InvoiceLifecycleError, match="000001"):
        lifecycle.register_in_sage(first, recorded_by="Pat")

    assert store.get(first).status == "Awaiting Sage Registration"
    assert store.get(first).sage_registered_at is None


# 7. Reverting a foreign payment route ---------------------------------------


def test_foreign_poa_route_can_be_reverted(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(
        invoice_id,
        status="Approved",
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        irj_number="000001",
    )
    lifecycle.route_for_payment(
        invoice_id, route="foreign_poa", recorded_by="Purchase Ledger"
    )

    record = lifecycle.revert_foreign_payment_route(
        invoice_id, recorded_by="Purchase Ledger"
    )

    assert record.status == "Approved"
    assert record.payment_method is None
    assert record.is_foreign_payment is None


# Shared claim (_claimed / _transition) ----------------------------------------


def test_a_failed_pdf_move_leaves_the_invoice_where_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(
        invoice_id,
        status="Paid / Awaiting Bank Reconciliation",
        company="Acme Trading Ltd",
        irj_number="000001",
    )

    def broken_move(*args: object, **kwargs: object) -> None:
        raise OSError("SharePoint timed out")

    monkeypatch.setattr(lifecycle, "_move_pdf_in_sharepoint", broken_move)

    with pytest.raises(OSError):
        lifecycle.mark_reconciled(
            invoice_id, reconciliation_date="2026-11-24", notes=None
        )

    record = store.get(invoice_id)
    assert record.status == "Paid / Awaiting Bank Reconciliation"
    assert record.reconciled_at is None


# Run in its own process, which dies while the invoice's PDF is being filed.
_CRASH_MID_ACTION = """
import os, sys
from pathlib import Path
from tests.test_lifecycle_hardening import _lifecycle

lifecycle, store, invoice_id = _lifecycle(Path(sys.argv[1]))
store.update_fields(
    invoice_id,
    status="Paid / Awaiting Bank Reconciliation",
    company="Acme Trading Ltd",
    irj_number="000001",
)
lifecycle._move_pdf_in_sharepoint = lambda *args: os._exit(9)
lifecycle.mark_reconciled(invoice_id, reconciliation_date="2026-11-24", notes=None)
"""


def test_an_invoice_caught_in_a_crash_is_put_back(tmp_path: Path) -> None:
    crashed = subprocess.run(
        [sys.executable, "-c", _CRASH_MID_ACTION, str(tmp_path)],
        cwd=Path(__file__).parent.parent,
    )
    assert crashed.returncode == 9
    lifecycle, store, invoice_id = _lifecycle(tmp_path)  # the app starts again
    assert store.get(invoice_id).status == "Processing Update"

    # Not yet: another process may still be working on a recent claim.
    assert lifecycle.release_stuck_claims(900) == 0
    assert store.get(invoice_id).status == "Processing Update"

    assert lifecycle.release_stuck_claims(0) == 1

    record = store.get(invoice_id)
    assert record.status == "Paid / Awaiting Bank Reconciliation"
    assert record.claimed_from_status is None and record.claimed_at is None
    event = lifecycle.activity_feed.list_for_invoice(invoice_id)[-1]
    assert event.invoice_id == invoice_id
    assert "back in Paid / Awaiting Bank Reconciliation" in event.message
    assert lifecycle.release_stuck_claims(0) == 0
    done = lifecycle.mark_reconciled(
        invoice_id, reconciliation_date="2026-11-24", notes=None
    )
    assert done.status == "Reconciled / Complete"


@pytest.mark.parametrize(
    "claim_status",
    [
        "Processing Update",
        "Processing Confirmation",
        "Processing Approval 1",
        "Processing Approval 2",
    ],
)
def test_every_kind_of_stuck_claim_is_released(
    tmp_path: Path, claim_status: str
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(invoice_id, status="Needs Review")
    claim = lifecycle._claimed(store.get(invoice_id), claim_status)
    claim.__enter__()  # and never leaves, as if the process had died
    assert store.get(invoice_id).status == claim_status

    assert lifecycle.release_stuck_claims(0) == 1

    assert store.get(invoice_id).status == "Needs Review"


def test_an_action_whose_claim_was_released_cannot_save(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(invoice_id, status="Needs Review")

    with pytest.raises(InvoiceLifecycleError, match="could not be saved"):
        with lifecycle._claimed(store.get(invoice_id)) as save:
            assert lifecycle.release_stuck_claims(0) == 1
            save(status="Approved")

    assert store.get(invoice_id).status == "Needs Review"


def test_a_claim_is_recorded_only_while_it_is_held(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(invoice_id, status="Needs Review")

    with pytest.raises(OSError):
        with lifecycle._claimed(store.get(invoice_id)):
            raise OSError("SharePoint timed out")
    failed = store.get(invoice_id)
    assert (failed.status, failed.claimed_from_status, failed.claimed_at) == (
        "Needs Review",
        None,
        None,
    )

    with lifecycle._claimed(failed) as save:
        held = save(irj_number="000001")  # an intermediate save keeps the claim
        assert held.claimed_from_status == "Needs Review" and held.claimed_at
        finished = save(status="Approved")
    assert finished.claimed_from_status is None and finished.claimed_at is None


def test_a_claim_without_a_saved_status_is_left_alone(tmp_path: Path) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(invoice_id, status="Processing Update")

    assert lifecycle.release_stuck_claims(0) == 0
    assert store.get(invoice_id).status == "Processing Update"


def test_a_second_action_on_a_claimed_invoice_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    store.update_fields(
        invoice_id,
        status="Paid / Awaiting Bank Reconciliation",
        company="Acme Trading Ltd",
        irj_number="000001",
    )
    seen: list[str] = []

    def reconcile_again_mid_move(*args: object, **kwargs: object) -> None:
        # While the first reconcile holds the invoice, a second one starts.
        seen.append(store.get(invoice_id).status)
        with pytest.raises(InvoiceLifecycleError, match="status: Processing Update"):
            lifecycle.mark_reconciled(
                invoice_id, reconciliation_date="2026-11-24", notes="again"
            )

    monkeypatch.setattr(lifecycle, "_move_pdf_in_sharepoint", reconcile_again_mid_move)

    record = lifecycle.mark_reconciled(
        invoice_id, reconciliation_date="2026-11-24", notes="first"
    )

    assert seen == ["Processing Update"]
    assert record.status == "Reconciled / Complete"
    assert record.reconciliation_notes == "first"


def test_a_failed_move_after_upload_keeps_the_sharepoint_item(tmp_path: Path) -> None:
    """An invoice with no DriveItem is uploaded to Incoming, then moved. If the
    move fails, the record must already point at the uploaded item: otherwise
    the next Incoming scan registers that PDF as a second invoice, and a retry
    uploads it again."""
    import httpx

    from app.outlook_graph import OutlookSettings
    from app.sharepoint import SharePointClient, SharePointSettings
    from app.sharepoint_intake import SharePointIncomingMonitor

    lifecycle, store, invoice_id = _lifecycle(tmp_path)
    requests: list[str] = []
    move_fails = [True]

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        if request.method == "PUT":
            return httpx.Response(200, json={"id": "item-1", "name": "invoice.pdf"})
        if request.method == "GET":
            return httpx.Response(
                200, json={"value": [{"id": "paid", "name": "Paid", "folder": {}}]}
            )
        if move_fails:
            move_fails.pop()
            return httpx.Response(400, json={"error": {"code": "invalidRequest"}})
        return httpx.Response(200, json={"id": "item-1", "webUrl": "https://sp/paid"})

    client = SharePointClient(
        SharePointSettings(site_id="site", drive_id="drive", incoming_folder="Incoming"),
        OutlookSettings(
            tenant_id="tenant",
            client_id="client",
            client_secret="secret",
            mailbox="invoices@example.test",
            download_directory=tmp_path,
        ),
        token_provider=lambda: "token",
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    )
    lifecycle.sharepoint_client = client
    invoice = store.get(invoice_id)

    with pytest.raises(InvoiceLifecycleError, match="SharePoint filing failed"):
        lifecycle._move_pdf_in_sharepoint(invoice, "Paid", "invoice.pdf")

    assert store.get(invoice_id).sharepoint_item_id == "item-1"
    monitor = SharePointIncomingMonitor(client, store, cache_directory=tmp_path / "cache")
    assert monitor.ingest_item({"id": "item-1", "name": "invoice.pdf"}) is None
    assert len(store.list()) == 1

    lifecycle._move_pdf_in_sharepoint(store.get(invoice_id), "Paid", "invoice.pdf")
    assert requests.count("PUT") == 1
    assert store.get(invoice_id).sharepoint_web_url == "https://sp/paid"


# 8. Half-hourly approval digest ---------------------------------------------


def _waiting_for_approval(
    store: InvoiceStore, tmp_path: Path, name: str, approver: str, **fields: object
) -> int:
    record = store.add_from_outlook(
        message={"id": f"message-{name}"},
        attachment={"id": f"attachment-{name}", "name": f"{name}.pdf"},
        stored_path=tmp_path / "invoice.pdf",
    )
    store.update_fields(
        record.id,
        status="Awaiting Approval 1",
        approver1_email=approver,
        approval_requested_at=datetime.now(timezone.utc).isoformat(),
        **fields,
    )
    return record.id


def test_approvers_get_one_digest_every_half_hour_only_when_invoices_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, _ = _lifecycle(tmp_path)
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "app.lifecycle.notifications.send_email_notification",
        lambda *, recipient, subject, body: sent.append((recipient, subject, body))
        or True,
    )
    now = datetime(2026, 12, 2, 10, 5, tzinfo=timezone.utc)

    lifecycle.send_approval_digests(now=now)
    assert sent == []  # nothing waiting, no email

    _waiting_for_approval(
        store, tmp_path, "a", "approver@example.test",
        irj_number="000101", supplier="Acme Ltd", invoice_value=120.5, currency="GBP",
    )
    _waiting_for_approval(store, tmp_path, "b", "approver@example.test", irj_number="000102")
    _waiting_for_approval(
        store, tmp_path, "c", "approver@example.test", irj_number="000103", hold_level=1
    )

    lifecycle.send_approval_digests(now=now)
    lifecycle.send_approval_digests(now=now + timedelta(minutes=20))  # same half hour
    assert len(sent) == 1
    recipient, subject, body = sent[0]
    assert recipient == "approver@example.test"
    assert subject == "2 invoices are waiting for your approval"
    assert "Invoice 000101 (Acme Ltd), GBP 120.50" in body
    assert "000102" in body
    assert "000103" not in body  # on hold, shown under On Hold / Query instead

    lifecycle.send_approval_digests(now=now + timedelta(minutes=30))
    assert len(sent) == 2


def test_approval_digests_go_out_only_in_working_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lifecycle, store, _ = _lifecycle(tmp_path)
    sent: list[str] = []
    monkeypatch.setattr(
        "app.lifecycle.notifications.send_email_notification",
        lambda *, recipient, subject, body: sent.append(subject) or True,
    )
    _waiting_for_approval(store, tmp_path, "a", "approver@example.test")

    # December: UK time is UTC. 06:30 and 19:00 are outside 07:00-19:00.
    lifecycle.send_approval_digests(now=datetime(2026, 12, 2, 6, 30, tzinfo=timezone.utc))
    lifecycle.send_approval_digests(now=datetime(2026, 12, 2, 19, 0, tzinfo=timezone.utc))
    assert sent == []
    lifecycle.send_approval_digests(now=datetime(2026, 12, 2, 7, 0, tzinfo=timezone.utc))
    lifecycle.send_approval_digests(now=datetime(2026, 12, 2, 18, 30, tzinfo=timezone.utc))
    assert len(sent) == 2
    # Summer: 06:30 UTC is 07:30 UK time, so it is sent.
    lifecycle.send_approval_digests(now=datetime(2026, 7, 1, 6, 30, tzinfo=timezone.utc))
    assert len(sent) == 3


def _second_invoice(store: InvoiceStore, tmp_path: Path, name: str) -> int:
    pdf = tmp_path / f"{name}.pdf"
    pdf.write_bytes(b"%PDF-1.7\n%%EOF")
    return store.add_from_outlook(
        message={"id": f"message-{name}"},
        attachment={"id": f"attachment-{name}", "name": f"{name}.pdf"},
        stored_path=pdf,
    ).id


def test_retry_after_a_missing_route_waits_for_a_duplicate_decision(
    tmp_path: Path,
) -> None:
    lifecycle, store, original = lifecycle_with_invoice(tmp_path)
    confirm_invoice(
        lifecycle, original, company="Northfield Manufacturing", supplier="Northgate Supplies"
    )
    lifecycle.register_in_sage(original, irj_number="000001", recorded_by="PL")
    assert store.get(original).status == Status.NEEDS_REVIEW  # no approval route
    other = _second_invoice(store, tmp_path, "other")
    store.update_fields(
        other, status=Status.NEEDS_REVIEW, company="Northfield Manufacturing",
        supplier="Northgate Supplies", supplier_invoice_number="INV-1", invoice_value=250.0,
    )
    flagged = confirm_invoice(
        lifecycle, original, company="Northfield Manufacturing", supplier="Northgate Supplies"
    )
    assert flagged.duplicate_of_invoice_id == other
    lifecycle.approval_matrix_store.create(
        company="Northfield Manufacturing", supplier="Northgate Supplies",
        approver1_name="Priya Nair", approver1_email="priya.nair@example.test",
    )

    with pytest.raises(InvoiceLifecycleError, match="not awaiting registration"):
        lifecycle.register_in_sage(original, irj_number="000001", recorded_by="PL")
    assert store.get(original).status == Status.NEEDS_REVIEW


def test_reconfirming_under_another_company_clears_the_registration(
    tmp_path: Path,
) -> None:
    lifecycle, store, original = lifecycle_with_invoice(tmp_path)
    lifecycle.configuration_getter = lambda key, default=None: (
        "manual" if key == "irj_mode:acme trading ltd" else default
    )
    confirm_invoice(
        lifecycle, original, company="Northfield Manufacturing", supplier="Northgate Supplies"
    )
    lifecycle.register_in_sage(original, irj_number="000001", recorded_by="PL")

    rerouted = confirm_invoice(
        lifecycle, original, company="Acme Trading Ltd", supplier="Northgate Supplies"
    )

    assert rerouted.irj_number is None
    assert rerouted.sage_registered_at is None
    assert rerouted.sage_registered_by is None
