"""Covers app/auth.py, role-guarded endpoints in app/main.py, admin
configuration CRUD, duplicate detection, and the approval on-hold/resume
flow -- the behaviours added to implement MANUAL_VS_AUTOMATED.md end to end."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Barrier, Lock

import pytest
from fastapi.testclient import TestClient

from app.ai_extraction import ExtractionResult
from app.auth import AuthStore
from app.invoice_lifecycle import InvoiceLifecycleError
from app.suppliers import SupplierStore
from tests.helpers import login, make_client
from tests.pdf_helpers import VALID_PDF_BYTES


def test_manual_upload_runs_extraction_when_ai_is_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.main.ai_extraction_configured", lambda: True)
    client = make_client(tmp_path)
    client.app.state.lifecycle.extraction_runner = lambda path: ExtractionResult(
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        supplier_invoice_number="INV-AUTO-1",
        purchase_order_number=None,
        invoice_date="2026-09-08",
        invoice_value=250.0,
        currency="GBP",
        confidence=0.96,
        needs_review=False,
        field_confidences={
            "company": 0.99,
            "supplier": 0.98,
            "supplier_invoice_number": 0.97,
            "invoice_date": 0.96,
            "invoice_value": 0.99,
            "currency": 0.99,
        },
        warnings=(),
        model="test-model",
        prompt_version="test-v1",
    )
    login(client, "purchase.ledger", "ChangeMe-PL1!")

    response = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("auto.pdf", VALID_PDF_BYTES, "application/pdf")},
    )

    assert response.status_code == 200
    assert response.json()["supplier_invoice_number"] == "INV-AUTO-1"
    assert response.json()["ai_confidence"] == 0.96
    assert response.json()["status"] == "Needs Review"
    assert response.json()["extraction_model"] == "test-model"
    assert response.json()["extraction_prompt_version"] == "test-v1"
    assert response.json()["routing_explanation"]

    confirmed = client.post(
        f"/api/invoices/{response.json()['id']}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "INV-CORRECTED-1",
            "invoice_date": "2026-09-08",
            "invoice_value": 250.0,
            "currency": "GBP",
            "correction_reason": "The invoice number contained an OCR error.",
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    corrections = json.loads(body["corrected_fields_json"])
    assert corrections["supplier_invoice_number"] == {
        "original": "INV-AUTO-1",
        "corrected": "INV-CORRECTED-1",
    }
    assert body["correction_reason"] == "The invoice number contained an OCR error."
    assert body["reviewed_by"] == "Purchase Ledger"
    assert "Sage Registration" in body["routing_explanation"]


def test_admin_operations_shows_failed_queue_and_can_retry(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    assert client.app.state.notification_store.enqueue(
        subscription_id="subscription-1",
        message_id="message-1",
        resource="messages/message-1",
        change_type="created",
        payload={},
    )
    queued = client.app.state.notification_store.claim_next()
    assert queued is not None
    notification_id = queued.id
    client.app.state.notification_store.mark_failed(queued.id, "Temporary Graph error")
    login(client, "admin", "ChangeMe-Admin1!")

    operations = client.get("/api/admin/operations")
    assert operations.status_code == 200
    assert operations.json()["worker"] is None
    assert operations.json()["queue"]["failed"][0]["id"] == notification_id
    assert "Temporary Graph error" in operations.json()["queue"]["failed"][0]["last_error"]

    retried = client.post(f"/api/admin/outlook-queue/{notification_id}/retry")
    assert retried.status_code == 200
    assert retried.json()["status"] == "pending"


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


def test_login_succeeds_with_seeded_credentials_and_sets_role(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    response = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "ChangeMe-Admin1!"},
    )
    assert response.status_code == 200
    assert response.json()["role"] == "admin"

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["username"] == "admin"


def test_login_fails_with_wrong_password(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    response = client.post(
        "/api/auth/login", json={"username": "admin", "password": "wrong"}
    )
    assert response.status_code == 401


def test_supplier_names_and_aliases_are_case_insensitive(tmp_path: Path) -> None:
    suppliers = SupplierStore(tmp_path / "config.db")
    profile = suppliers.create(
        name="Case Sensitive Supplies",
        aliases=["CSS Limited"],
    )

    assert suppliers.get("case sensitive supplies") == profile
    assert suppliers.get("css limited") == profile
    with pytest.raises(ValueError, match="regardless of capitalisation"):
        suppliers.create(name="CASE SENSITIVE SUPPLIES")
    with pytest.raises(ValueError, match="regardless of capitalisation"):
        suppliers.create(name="Another Supplier", aliases=["css LIMITED"])

    updated = suppliers.update(
        "CASE SENSITIVE SUPPLIES",
        contact_email="accounts@example.test",
    )
    assert updated.contact_email == "accounts@example.test"
    suppliers.delete("case SENSITIVE supplies")
    assert suppliers.get("Case Sensitive Supplies") is None


def test_me_requires_authentication(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    response = client.get("/api/auth/me")
    assert response.status_code == 401


def test_logout_clears_session(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "admin", "ChangeMe-Admin1!")
    assert client.get("/api/auth/me").status_code == 200
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------------------
# Role guards
# ---------------------------------------------------------------------------


def test_non_admin_cannot_access_admin_endpoints(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    assert client.get("/api/admin/companies").status_code == 403
    assert client.get("/api/admin/users").status_code == 404
    assert (
        client.put(
            "/api/admin/supplier-terms/1",
            json={"company": "*", "supplier": "Supplier Ltd"},
        ).status_code
        == 403
    )


def test_local_development_identities_are_not_persisted_as_users(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    login(client, "admin", "ChangeMe-Admin1!")

    with client.app.state.auth_store._connect() as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert "users" not in tables
    assert "federated_sessions" not in tables
    assert "sessions" in tables
    assert client.get("/api/admin/users").status_code == 404


def test_auth_store_migrates_legacy_users_and_preserves_entra_sessions(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy-auth.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE users (
                username TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                email TEXT,
                role TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            CREATE TABLE federated_sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                display_name TEXT NOT NULL,
                email TEXT,
                role TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            INSERT INTO federated_sessions VALUES (
                'entra-token', 'entra-user', 'Entra User',
                'entra@example.test', 'purchase_ledger',
                '2026-09-21T12:00:00+00:00', '2099-09-21T12:00:00+00:00'
            );
            """
        )

    store = AuthStore(database)

    user = store.get_user_by_session("entra-token")
    assert user is not None
    assert user.username == "entra-user"
    with store._connect() as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert "users" not in tables
    assert "federated_sessions" not in tables


def test_admin_can_manage_companies_suppliers_and_matrix(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "admin", "ChangeMe-Admin1!")

    created = client.post(
        "/api/admin/companies",
        json={
            "name": "New Co Ltd",
            "company_folder": "Invoices/New Co Ltd",
            "po_matching_folder": "Invoices/New Co Ltd/PO Matching",
            "aliases": ["New Co"],
        },
    )
    assert created.status_code == 200, created.text
    assert any(c["name"] == "New Co Ltd" for c in client.get("/api/admin/companies").json())
    company_updated = client.put(
        "/api/admin/companies/New%20Co%20Ltd",
        json={
            "aliases": ["New Company"],
            "vat_number": "GB123456789",
            "address": None,
        },
    )
    assert company_updated.status_code == 200, company_updated.text
    assert company_updated.json()["aliases"] == ["New Company"]
    assert company_updated.json()["vat_number"] == "GB123456789"
    assert company_updated.json()["address"] is None

    supplier = client.post(
        "/api/admin/suppliers",
        json={
            "name": "New Supplier",
            "contact_email": "ns@example.test",
            "invoice_number_pattern": "INV-######",
        },
    )
    assert supplier.status_code == 200
    supplier_updated = client.put(
        "/api/admin/suppliers/New%20Supplier",
        json={
            "aliases": ["Supplier Alias"],
            "default_company": "New Co Ltd",
            "contact_email": None,
            "invoice_number_pattern": "########@@@",
        },
    )
    assert supplier_updated.status_code == 200, supplier_updated.text
    assert supplier_updated.json()["default_company"] == "New Co Ltd"
    assert supplier_updated.json()["contact_email"] is None
    assert supplier_updated.json()["invoice_number_pattern"] == "########@@@"

    matrix_entry = client.post(
        "/api/admin/approval-matrix",
        json={
            "company": "New Co Ltd",
            "supplier": "New Supplier",
            "approver1_name": "Approver One",
            "approver1_email": "approver.one@example.test",
        },
    )
    assert matrix_entry.status_code == 200
    entry_id = matrix_entry.json()["id"]

    saved_again = client.post(
        "/api/admin/approval-matrix",
        json={
            "company": "New Co Ltd",
            "supplier": "New Supplier",
            "approver1_name": "Replacement Approver",
            "approver1_email": "replacement.approver@example.test",
        },
    )
    assert saved_again.status_code == 200
    assert saved_again.json()["id"] == entry_id
    assert saved_again.json()["approver1_email"] == "replacement.approver@example.test"

    updated = client.put(
        f"/api/admin/approval-matrix/{entry_id}",
        json={"approver2_name": "Approver Two", "approver2_email": "approver.two@example.test"},
    )
    assert updated.status_code == 200
    assert updated.json()["approver2_email"] == "approver.two@example.test"
    cleared = client.put(
        f"/api/admin/approval-matrix/{entry_id}",
        json={"approver2_name": None, "approver2_email": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["approver2_name"] is None
    assert cleared.json()["approver2_email"] is None

    deleted = client.delete(f"/api/admin/approval-matrix/{entry_id}")
    assert deleted.status_code == 200


def test_purchase_ledger_cannot_approve_invoice(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    response = client.post(
        "/api/invoices/1/approve", json={"level": 1, "decision": "approved"}
    )
    assert response.status_code == 403


def test_flagged_invoice_can_be_accepted_back_to_its_workflow_stage(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("review.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]

    flagged = client.post(
        f"/api/invoices/{invoice_id}/flag-review",
        json={"reason": "Supplier identity needs checking."},
    )
    assert flagged.status_code == 200
    assert flagged.json()["status"] == "Needs Review"
    assert flagged.json()["review_return_status"] == "Awaiting AI Extraction"

    accepted = client.post(
        f"/api/invoices/{invoice_id}/review-decision",
        json={"accepted": True},
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "Awaiting AI Extraction"
    assert accepted.json()["review_reason"] is None
    assert accepted.json()["review_return_status"] is None
    # The flag and its outcome stay in the invoice's query history.
    assert "Supplier identity needs checking." in accepted.json()["hold_reason"]
    assert "accepted flagged review" in accepted.json()["hold_reason"]


def test_flagged_invoice_can_be_rejected_directly(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("flagged.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    client.app.state.invoice_store.update_fields(
        invoice_id,
        status="Needs Review",
        review_reason="Invoice details require review.",
    )

    rejected = client.post(
        f"/api/invoices/{invoice_id}/reject-flagged",
        json={"reason": "Not a valid supplier invoice."},
    )

    assert rejected.status_code == 200
    assert rejected.json()["status"] == "Rejected"
    assert rejected.json()["rejection_reason"] == "Not a valid supplier invoice."
    assert rejected.json()["review_reason"] is None
    assert "Invoice details require review." in rejected.json()["hold_reason"]


def test_purchase_ledger_can_delete_invoice_before_approval(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("delete-me.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    stored_path = Path(upload.json()["stored_path"])
    client.app.state.invoice_store.update_fields(
        invoice_id,
        status="Needs Review",
        duplicate_of_invoice_id=999,
    )

    deleted = client.delete(f"/api/invoices/{invoice_id}")

    assert deleted.status_code == 200
    assert deleted.json() == {"id": invoice_id, "deleted": True}
    assert client.get(f"/api/invoices/{invoice_id}").status_code == 404
    assert not stored_path.exists()


def test_invoice_cannot_be_deleted_after_approval_starts(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    invoice_id = _upload_and_confirm(client, supplier_invoice_number="NO-DELETE")
    client.app.state.invoice_store.update_fields(
        invoice_id,
        status="Awaiting Approval 1",
    )

    deleted = client.delete(f"/api/invoices/{invoice_id}")

    assert deleted.status_code == 422
    assert "possible duplicate" in deleted.json()["detail"]
    assert client.get(f"/api/invoices/{invoice_id}").status_code == 200


def test_flagged_invoice_can_be_rejected_during_review(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("reject-review.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    client.post(
        f"/api/invoices/{invoice_id}/flag-review",
        json={"reason": "Invoice appears invalid."},
    )

    rejected = client.post(
        f"/api/invoices/{invoice_id}/review-decision",
        json={"accepted": False, "reason": "Supplier confirmed it was issued in error."},
    )

    assert rejected.status_code == 200
    assert rejected.json()["status"] == "Rejected"
    assert rejected.json()["rejection_reason"] == (
        "Supplier confirmed it was issued in error."
    )
    assert "Invoice appears invalid." in rejected.json()["hold_reason"]


def test_duplicate_review_cannot_use_generic_acceptance(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    _upload_and_confirm(client, supplier_invoice_number="DEDICATED-DUP")
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("duplicate-review.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "DEDICATED-DUP",
        },
    )

    response = client.post(
        f"/api/invoices/{invoice_id}/review-decision",
        json={"accepted": True},
    )

    assert response.status_code == 422


def _awaiting_approval(
    client: TestClient,
    tmp_path: Path,
    irj_number: str,
    *,
    level: int,
    approver1_email: str,
    approver2_email: str | None = None,
) -> int:
    store = client.app.state.invoice_store
    pdf = tmp_path / f"{irj_number}.pdf"
    pdf.write_bytes(VALID_PDF_BYTES)
    invoice = store.add_from_outlook(
        message={"id": irj_number},
        attachment={"id": irj_number, "name": pdf.name},
        stored_path=pdf,
    )
    return store.update_fields(
        invoice.id,
        company="Acme Trading Ltd",
        supplier="Supplier Ltd",
        irj_number=irj_number,
        invoice_type="nominal",
        status=f"Awaiting Approval {level}",
        approver1_name="First",
        approver1_email=approver1_email,
        approver2_name="Second" if approver2_email else None,
        approver2_email=approver2_email,
    ).id


@pytest.mark.parametrize(
    ("username", "password", "email"),
    [
        ("jordan.blake", "ChangeMe-App1!", "jordan.blake@example.test"),
        ("sam.ellis", "ChangeMe-App2!", "sam.ellis@example.test"),
    ],
)
def test_either_approver_role_approves_at_the_level_the_invoice_names_them_for(
    tmp_path: Path, username: str, password: str, email: str
) -> None:
    client = make_client(tmp_path)
    sole = _awaiting_approval(
        client, tmp_path, "100001", level=1, approver1_email=email
    )
    second = _awaiting_approval(
        client, tmp_path, "100002", level=2,
        approver1_email="other@example.test", approver2_email=email,
    )
    not_yet = _awaiting_approval(
        client, tmp_path, "100003", level=1,
        approver1_email="other@example.test", approver2_email=email,
    )
    login(client, username, password)

    listed = {invoice["id"] for invoice in client.get("/api/invoices").json()}
    assert listed == {sole, second, not_yet}
    found = client.get("/api/invoice-search/filter?supplier=Supplier%20Ltd").json()
    assert {invoice["id"] for invoice in found} == listed

    def approve(invoice_id: int, level: int):
        return client.post(
            f"/api/invoices/{invoice_id}/approve",
            json={"level": level, "decision": "approved"},
        )

    # Second approver here, so the first approval is not theirs to give.
    assert approve(not_yet, 1).status_code == 404
    assert approve(sole, 1).status_code == 200
    assert approve(second, 2).status_code == 200


def test_one_person_cannot_give_both_approvals_on_an_invoice(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    email = "jordan.blake@example.test"
    invoice_id = _awaiting_approval(
        client, tmp_path, "100001", level=1,
        approver1_email=email, approver2_email=f" {email.upper()} ",
    )
    login(client, "jordan.blake", "ChangeMe-App1!")

    first = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 1, "decision": "approved"},
    )
    assert first.status_code == 200
    second = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 2, "decision": "approved"},
    )

    assert second.status_code == 403
    assert "someone else" in second.json()["detail"]
    record = client.app.state.invoice_store.get(invoice_id)
    assert record.status == "Awaiting Approval 2"


def test_approvers_only_see_and_act_on_their_assigned_invoices(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    store = client.app.state.invoice_store

    def assigned_invoice(
        message_id: str,
        filename: str,
        irj_number: str,
        approver1_email: str,
        approver2_email: str,
    ) -> int:
        pdf = tmp_path / filename
        pdf.write_bytes(VALID_PDF_BYTES)
        invoice = store.add_from_outlook(
            message={"id": message_id},
            attachment={"id": f"attachment-{message_id}", "name": filename},
            stored_path=pdf,
        )
        return store.update_fields(
            invoice.id,
            company="Acme Trading Ltd",
            supplier="Supplier Ltd",
            irj_number=irj_number,
            invoice_type="nominal",
            status="Awaiting Approval 1",
            approver1_name="Assigned Approver 1",
            approver1_email=approver1_email,
            approver2_name="Assigned Approver 2",
            approver2_email=approver2_email,
        ).id

    own_id = assigned_invoice(
        "own-message",
        "own.pdf",
        "100001",
        "  JORDAN.BLAKE@example.test ",
        "sam.ellis@example.test",
    )
    other_id = assigned_invoice(
        "other-message",
        "other.pdf",
        "100002",
        "another.approver@example.test",
        "another.second.approver@example.test",
    )
    client.app.state.activity_feed.add_event(
        event_type="approval_pending",
        target_role="approver1",
        message="Own invoice event",
        invoice_id=own_id,
    )
    client.app.state.activity_feed.add_event(
        event_type="approval_pending",
        target_role="approver1",
        message="Other invoice event",
        invoice_id=other_id,
    )

    login(client, "jordan.blake", "ChangeMe-App1!")

    listed = client.get("/api/invoices?limit=500")
    assert listed.status_code == 200
    assert [invoice["id"] for invoice in listed.json()] == [own_id]
    assert client.get(f"/api/invoices/{own_id}").status_code == 200
    assert client.get(f"/api/invoices/{other_id}").status_code == 404
    assert client.get(f"/api/invoices/{own_id}/pdf").status_code == 200
    assert client.get(f"/api/invoices/{other_id}/pdf").status_code == 404
    assert client.get("/api/invoice-search?irj_number=100001").status_code == 200
    assert client.get("/api/invoice-search?irj_number=100002").status_code == 404
    filtered = client.get("/api/invoice-search/filter?supplier=Supplier%20Ltd")
    assert [invoice["id"] for invoice in filtered.json()] == [own_id]
    assert [
        event["message"] for event in client.get("/api/activity").json()
    ] == ["Own invoice event"]

    forbidden = client.post(
        f"/api/invoices/{other_id}/approve",
        json={
            "level": 1,
            "decision": "on_hold",
            "comments": "This must not be accepted.",
        },
    )
    assert forbidden.status_code == 404
    assert forbidden.json()["detail"] == "Invoice was not found."

    allowed = client.post(
        f"/api/invoices/{own_id}/approve",
        json={
            "level": 1,
            "decision": "on_hold",
            "comments": "Please clarify this invoice.",
        },
    )
    assert allowed.status_code == 200

    login(client, "sam.ellis", "ChangeMe-App2!")
    assert [
        invoice["id"] for invoice in client.get("/api/invoices").json()
    ] == [own_id]
    assert client.get(f"/api/invoices/{other_id}").status_code == 404


# ---------------------------------------------------------------------------
# End-to-end nominal invoice flow: confirm -> Sage registration -> approver1
# hold -> resume -> approver1 approve -> approver2 approve -> pay
# ---------------------------------------------------------------------------


def _upload_and_confirm(client: TestClient, *, supplier_invoice_number: str = "INV-1") -> int:
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("invoice.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    assert upload.status_code == 200, upload.text
    invoice_id = upload.json()["id"]

    confirm = client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": supplier_invoice_number,
            "invoice_value": 500.0,
            "currency": "GBP",
        },
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["status"] == "Awaiting Sage Registration"
    register = client.post(
        f"/api/invoices/{invoice_id}/register-sage",
        json={"irj_number": confirm.json()["irj_number"]},
    )
    assert register.status_code == 200, register.text
    assert register.json()["status"] == "Awaiting Approval 1"
    return invoice_id


def test_full_nominal_approval_hold_resume_and_pay_flow(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    invoice_id = _upload_and_confirm(client)
    sharepoint_moves: list[tuple[object, ...]] = []
    client.app.state.lifecycle._move_pdf_in_sharepoint = (
        lambda *args: sharepoint_moves.append(args)
    )

    # Approver 1 places the invoice on hold with a required comment.
    login(client, "jordan.blake", "ChangeMe-App1!")
    hold = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 1, "decision": "on_hold", "comments": "Querying unit price with supplier."},
    )
    assert hold.status_code == 200, hold.text
    assert hold.json()["status"] == "Awaiting Approval 1"
    assert hold.json()["hold_level"] == 1
    assert "Jordan Blake (Approver 1) recorded approval query" in hold.json()["hold_reason"]
    assert "BST]" in hold.json()["hold_reason"] or "GMT]" in hold.json()["hold_reason"]
    assert "Querying unit price with supplier." in hold.json()["hold_reason"]
    # The PDF waits in the central On Hold - Queries folder while the query is open.
    assert [move[1] for move in sharepoint_moves] == ["On Hold - Queries"]

    # A second query on an invoice already on hold leaves the PDF there.
    again = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 1, "decision": "on_hold", "comments": "Still waiting."},
    )
    assert again.status_code == 200, again.text
    assert len(sharepoint_moves) == 1

    # A hold requires a comment.
    login(client, "jordan.blake", "ChangeMe-App1!")

    # Purchase Ledger resumes once resolved.
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    resumed = client.post(
        f"/api/invoices/{invoice_id}/resume-approval",
        json={"resolution_notes": "Supplier confirmed the price is correct."},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "Awaiting Approval 1"
    assert resumed.json()["hold_level"] is None
    assert "Querying unit price with supplier." in resumed.json()["hold_reason"]
    assert "Supplier confirmed the price is correct." in resumed.json()["hold_reason"]
    # Resolved: the PDF goes back to the approver's folder.
    assert sharepoint_moves[-1][1] == "Invoices/Acme Trading Ltd/Nominal Invoices/Approver 1"

    # Approver 1 approves; since a second approver is configured this moves
    # to Awaiting Approval 2 rather than Approved.
    login(client, "jordan.blake", "ChangeMe-App1!")
    approve1 = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 1, "decision": "approved", "comments": "Looks correct."},
    )
    assert approve1.status_code == 200
    assert approve1.json()["status"] == "Awaiting Approval 2"
    # The query and its resolution stay with the invoice after it moves on.
    assert "Querying unit price with supplier." in approve1.json()["hold_reason"]
    assert "Supplier confirmed the price is correct." in approve1.json()["hold_reason"]
    assert "Looks correct." in approve1.json()["approver1_comments"]

    # Approver 2 also records a query, which Purchase Ledger resolves.
    login(client, "sam.ellis", "ChangeMe-App2!")
    hold2 = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 2, "decision": "on_hold", "comments": "Which cost centre?"},
    )
    assert hold2.status_code == 200, hold2.text
    assert hold2.json()["hold_level"] == 2
    assert "Querying unit price with supplier." in hold2.json()["hold_reason"]
    assert "Which cost centre?" in hold2.json()["hold_reason"]
    assert "Looks correct." in hold2.json()["approver1_comments"]
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    resumed2 = client.post(
        f"/api/invoices/{invoice_id}/resume-approval",
        json={"resolution_notes": "Cost centre 400."},
    )
    assert resumed2.json()["status"] == "Awaiting Approval 2"
    assert sharepoint_moves[-1][1] == "Invoices/Acme Trading Ltd/Nominal Invoices/Approver 2"

    # Approver 2 approves -> fully approved.
    login(client, "sam.ellis", "ChangeMe-App2!")
    approve2 = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 2, "decision": "approved"},
    )
    assert approve2.status_code == 200
    assert approve2.json()["status"] == "Payment Routing Issue / On Hold"
    # The routing issue is added to the history, not written over it.
    assert "Querying unit price with supplier." in approve2.json()["hold_reason"]
    assert "Cost centre 400." in approve2.json()["hold_reason"]
    assert "payment" in approve2.json()["hold_reason"].lower()

    # Purchase Ledger selects BACS, then records payment.
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    client.app.state.invoice_store.update_fields(
        invoice_id,
        foreign_allocation_date="2026-01-14",
        foreign_allocation_reference="STALE-FX",
        foreign_allocated_by="Previous User",
    )
    routed = client.post(
        f"/api/invoices/{invoice_id}/payment-route",
        json={"route": "bacs"},
    )
    assert routed.status_code == 200
    assert routed.json()["status"] == "Approved for Payment - BACS"
    assert "Querying unit price with supplier." in routed.json()["hold_reason"]
    assert "Purchase Ledger routed the payment to BACS" in routed.json()["hold_reason"]
    paid = client.post(
        f"/api/invoices/{invoice_id}/pay",
        json={
            "payment_date": "2026-01-15",
            "supplier_account_number": "SUPP0001",
            "payment_reference": "BACS-001",
            "payment_method": "BACS",
        },
    )
    assert paid.status_code == 200
    assert paid.json()["status"] == "Paid / Awaiting Bank Reconciliation"
    assert paid.json()["is_foreign_payment"] == 0
    assert paid.json()["supplier_account_number"] == "SUPP0001"
    assert paid.json()["payment_route_decided_by"] == "Purchase Ledger"
    assert paid.json()["foreign_allocation_date"] is None
    assert paid.json()["foreign_allocation_reference"] is None
    assert paid.json()["foreign_allocated_by"] is None

    reconciled = client.post(
        f"/api/invoices/{invoice_id}/reconcile",
        json={
            "reconciliation_date": "2026-01-17",
            "notes": "Matched to bank statement.",
        },
    )
    assert reconciled.status_code == 200
    assert reconciled.json()["status"] == "Reconciled / Complete"
    # Every note recorded on the way is still there at the end.
    for note in (
        "Querying unit price with supplier.",
        "Supplier confirmed the price is correct.",
        "Which cost centre?",
        "Cost centre 400.",
    ):
        assert note in reconciled.json()["hold_reason"]
    assert "Looks correct." in reconciled.json()["approver1_comments"]
    assert reconciled.json()["reconciliation_notes"] == "Matched to bank statement."
    # The date the payment appears on the bank statement (user-entered) is
    # distinct from the system-recorded timestamp of when the invoice was
    # marked reconciled.
    assert reconciled.json()["reconciliation_date"] == "2026-01-17"
    reconciled_at = datetime.fromisoformat(reconciled.json()["reconciled_at"])
    assert abs(datetime.now(timezone.utc) - reconciled_at) < timedelta(minutes=5)


def test_concurrent_final_approval_sends_one_email(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(tmp_path)
    invoice_id = _upload_and_confirm(client)

    login(client, "jordan.blake", "ChangeMe-App1!")
    approve1 = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 1, "decision": "approved"},
    )
    assert approve1.status_code == 200
    assert approve1.json()["status"] == "Awaiting Approval 2"

    lifecycle = client.app.state.lifecycle
    claim_barrier = Barrier(2)
    moved_invoice_ids: list[int] = []
    sent_subjects: list[str] = []
    sent_subjects_lock = Lock()
    original_claim = lifecycle.invoice_store.update_fields_if_status

    def synchronized_claim(
        invoice_id: int,
        expected_status: str,
        **fields: object,
    ):
        if expected_status == "Awaiting Approval 2":
            claim_barrier.wait(timeout=5)
        return original_claim(invoice_id, expected_status, **fields)

    def capture_move(invoice, *args: object, **kwargs: object) -> None:
        moved_invoice_ids.append(invoice.id)

    def capture_email(*, recipient: str, subject: str, body: str) -> None:
        with sent_subjects_lock:
            sent_subjects.append(subject)

    monkeypatch.setattr(
        lifecycle.invoice_store,
        "update_fields_if_status",
        synchronized_claim,
    )
    monkeypatch.setattr(lifecycle, "_move_pdf_in_sharepoint", capture_move)
    monkeypatch.setattr(
        "app.lifecycle.notifications.send_email_notification",
        capture_email,
    )

    def approve() -> str:
        try:
            return lifecycle.decide_approval(
                invoice_id,
                level=2,
                decision="approved",
                comments=None,
                recorded_by="Sam Ellis",
            ).status
        except InvoiceLifecycleError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _: approve(), range(2)))

    assert outcomes.count("Payment Routing Issue / On Hold") == 1
    assert sum("is not Awaiting Approval 2" in outcome for outcome in outcomes) == 1
    assert moved_invoice_ids == [invoice_id]
    assert sent_subjects == ["Invoice (invoice.pdf) fully approved"]


def test_approval_query_cycle_does_not_repeat_stage_email(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(tmp_path)
    sent_subjects: list[str] = []
    monkeypatch.setattr(
        "app.lifecycle.notifications.send_email_notification",
        lambda *, recipient, subject, body: sent_subjects.append(subject),
    )

    invoice_id = _upload_and_confirm(client)
    assert sent_subjects == ["New invoice (invoice.pdf) is waiting for approval"]

    login(client, "jordan.blake", "ChangeMe-App1!")
    hold = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={
            "level": 1,
            "decision": "on_hold",
            "comments": "Please confirm the coding.",
        },
    )
    assert hold.status_code == 200

    login(client, "purchase.ledger", "ChangeMe-PL1!")
    resumed = client.post(
        f"/api/invoices/{invoice_id}/resume-approval",
        json={"resolution_notes": "Coding confirmed."},
    )
    assert resumed.status_code == 200
    assert sent_subjects == ["New invoice (invoice.pdf) is waiting for approval"]

    lifecycle = client.app.state.lifecycle
    lifecycle._send_stage_email_once(
        invoice_id,
        "approval_1",
        recipient="jordan.blake@example.test",
        subject="Duplicate approval request",
        body="This must not be sent.",
    )
    assert sent_subjects == ["New invoice (invoice.pdf) is waiting for approval"]


def test_failed_stage_email_can_be_retried_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(tmp_path)
    lifecycle = client.app.state.lifecycle
    attempts: list[str] = []

    def fail_once(*, recipient: str, subject: str, body: str) -> bool:
        attempts.append(subject)
        if len(attempts) == 1:
            raise RuntimeError("Graph unavailable")
        return True

    monkeypatch.setattr(
        "app.lifecycle.notifications.send_email_notification",
        fail_once,
    )

    with pytest.raises(RuntimeError, match="Graph unavailable"):
        lifecycle._send_stage_email_once(
            99,
            "approval_1",
            recipient="approver@example.test",
            subject="Approval required",
            body="Review invoice.",
        )
    lifecycle._send_stage_email_once(
        99,
        "approval_1",
        recipient="approver@example.test",
        subject="Approval required",
        body="Review invoice.",
    )
    lifecycle._send_stage_email_once(
        99,
        "approval_1",
        recipient="approver@example.test",
        subject="Duplicate",
        body="Must not send.",
    )

    assert attempts == ["Approval required", "Approval required"]


def test_sage_registration_stops_before_approval_when_recipient_email_is_missing(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    route = client.app.state.approval_matrix_store.find(
        "Acme Trading Ltd", "Supplier Ltd"
    )
    assert route is not None
    client.app.state.approval_matrix_store.update(
        route.id,
        approver2_email="",
    )
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("missing-email.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    confirm = client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "MISSING-APPROVER-EMAIL",
            "invoice_value": 500.0,
            "currency": "GBP",
        },
    )
    registration = client.post(
        f"/api/invoices/{invoice_id}/register-sage",
        json={"irj_number": confirm.json()["irj_number"]},
    )
    assert registration.status_code == 200
    assert registration.json()["status"] == "Needs Review"
    assert "Approver 2 (Sam Ellis)" in registration.json()["review_reason"]
    assert registration.json()["approver1_email"] is None

    client.app.state.approval_matrix_store.update(
        route.id,
        approver2_email="sam.ellis@example.test",
    )
    retried = client.post(
        f"/api/invoices/{invoice_id}/register-sage",
        json={"irj_number": confirm.json()["irj_number"]},
    )
    assert retried.status_code == 200
    assert retried.json()["status"] == "Awaiting Approval 1"

    login(client, "jordan.blake", "ChangeMe-App1!")
    approved = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 1, "decision": "approved"},
    )

    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "Awaiting Approval 2"
    assert approved.json()["approver2_name"] == "Sam Ellis"
    assert approved.json()["approver2_email"] == "sam.ellis@example.test"


def test_manual_irj_company_accepts_unique_six_digit_irj_at_sage(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    client.app.state.process_configuration_store.set(
        "irj_mode:acme trading ltd", "manual"
    )
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("edit-irj.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    confirmed = client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "EDIT-IRJ-1",
        },
    )
    assert confirmed.json()["irj_number"] is None

    registered = client.post(
        f"/api/invoices/{invoice_id}/register-sage",
        json={"irj_number": "000250"},
    )

    assert registered.status_code == 200
    assert registered.json()["irj_number"] == "000250"
    assert registered.json()["sage_reference"] is None

    second_upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("next-irj.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    second_confirmed = client.post(
        f"/api/invoices/{second_upload.json()['id']}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "EDIT-IRJ-2",
        },
    )
    assert second_confirmed.json()["irj_number"] is None
    duplicate = client.post(
        f"/api/invoices/{second_upload.json()['id']}/register-sage",
        json={"irj_number": "000250"},
    )
    assert duplicate.status_code == 422
    assert "already assigned" in duplicate.json()["detail"]


def test_automatic_irj_can_be_typed_at_registration(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("automatic-irj.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    confirmed = client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "AUTO-IRJ-1",
        },
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["irj_number"] is None

    response = client.post(
        f"/api/invoices/{invoice_id}/register-sage",
        json={"irj_number": "000250"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["irj_number"] == "000250"


def test_admin_sets_company_irj_mode_and_latest_paper_number(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    login(client, "admin", "ChangeMe-Admin1!")

    response = client.put(
        "/api/admin/irj-configurations/Acme%20Trading%20Ltd",
        json={"mode": "automatic", "current_irj": "004321"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "company": "Acme Trading Ltd",
        "mode": "automatic",
        "current_irj": "004321",
        "po_registration": "dynamics",
    }

    login(client, "purchase.ledger", "ChangeMe-PL1!")
    invoice_id = _upload_and_confirm(
        client, supplier_invoice_number="AUTO-IRJ-4322"
    )
    invoice = client.get(f"/api/invoices/{invoice_id}").json()
    assert invoice["irj_number"] == "004322"


def test_foreign_poa_payment_flows_through_bank_reconciliation(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    invoice_id = _upload_and_confirm(
        client, supplier_invoice_number="FOREIGN-1"
    )

    login(client, "jordan.blake", "ChangeMe-App1!")
    assert client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 1, "decision": "approved"},
    ).status_code == 200
    login(client, "sam.ellis", "ChangeMe-App2!")
    approved = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 2, "decision": "approved"},
    )
    assert approved.json()["status"] == "Payment Routing Issue / On Hold"

    login(client, "purchase.ledger", "ChangeMe-PL1!")
    client.app.state.invoice_store.update_fields(
        invoice_id,
        payment_date="2026-01-19",
        payment_reference="STALE-BACS",
        payment_method="BACS",
        paid_by="Previous User",
        reconciliation_date="2026-01-20",
        reconciliation_notes="Stale reconciliation",
        reconciled_by="Previous User",
    )
    routed = client.post(
        f"/api/invoices/{invoice_id}/payment-route",
        json={"route": "foreign_poa"},
    )
    assert routed.status_code == 200
    assert routed.json()["status"] == "Approved for Payment - Foreign POA"
    assert routed.json()["is_foreign_payment"] == 1
    assert routed.json()["payment_route_decided_by"] == "Purchase Ledger"
    assert routed.json()["payment_date"] is None
    assert routed.json()["payment_reference"] is None
    assert routed.json()["reconciliation_date"] is None

    paid = client.post(
        f"/api/invoices/{invoice_id}/pay",
        json={
            "payment_date": "2026-01-20",
            "payment_reference": "FX-ALLOC-9",
        },
    )
    assert paid.status_code == 200
    assert paid.json()["status"] == "Paid / Awaiting Bank Reconciliation"
    assert paid.json()["payment_method"] == "Foreign POA"

    reconciled = client.post(
        f"/api/invoices/{invoice_id}/reconcile",
        json={
            "reconciliation_date": "2026-01-22",
            "notes": "Appeared on the bank statement.",
        },
    )
    assert reconciled.status_code == 200
    assert reconciled.json()["status"] == "Reconciled / Complete"
    assert reconciled.json()["reconciliation_date"] == "2026-01-22"


def test_on_hold_requires_a_comment(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    invoice_id = _upload_and_confirm(client, supplier_invoice_number="INV-2")

    login(client, "jordan.blake", "ChangeMe-App1!")
    response = client.post(
        f"/api/invoices/{invoice_id}/approve",
        json={"level": 1, "decision": "on_hold"},
    )
    assert response.status_code == 422


def test_missing_approver_route_can_be_configured_and_retried(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("new-supplier.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    confirmed = client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "New Route Supplier",
            "supplier_invoice_number": "NEW-ROUTE-1",
        },
    )
    assert confirmed.json()["status"] == "Awaiting Sage Registration"

    registered = client.post(
        f"/api/invoices/{invoice_id}/register-sage",
        json={"irj_number": confirmed.json()["irj_number"]},
    )
    assert registered.json()["status"] == "Needs Review"
    assert "No approval matrix entry" in registered.json()["review_reason"]

    login(client, "admin", "ChangeMe-Admin1!")
    matrix = client.post(
        "/api/admin/approval-matrix",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "New Route Supplier",
            "approver1_name": "Approver One",
            "approver1_email": "approver.one@example.test",
        },
    )
    assert matrix.status_code == 200

    login(client, "purchase.ledger", "ChangeMe-PL1!")
    retried = client.post(
        f"/api/invoices/{invoice_id}/register-sage",
        json={"irj_number": confirmed.json()["irj_number"]},
    )
    assert retried.status_code == 200
    assert retried.json()["status"] == "Awaiting Approval 1"
    assert retried.json()["sage_reference"] is None


def test_older_po_matching_record_resolves_its_query_then_goes_to_registration(
    tmp_path: Path,
) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("po-invoice.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    confirmed = client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "PO-INV-1",
            "purchase_order_number": "PO-100",
            "invoice_value": 750.0,
        },
    )
    assert confirmed.json()["status"] == "Awaiting Dynamics Registration"
    # An invoice still in the PO matching step that came before registration.
    client.app.state.invoice_store.update_fields(
        invoice_id, status="Awaiting PO Matching"
    )
    sharepoint_moves: list[tuple[object, ...]] = []
    client.app.state.lifecycle._move_pdf_in_sharepoint = (
        lambda *args: sharepoint_moves.append(args)
    )

    query = client.post(
        f"/api/invoices/{invoice_id}/po-match",
        json={
            "matched": False,
            "notes": "Goods receipt is missing.",
            "query_category": "missing goods receipt",
            "purchasing_contact": "purchasing@example.test",
        },
    )
    assert query.json()["status"] == "PO Query / Matching Issue"
    assert "Purchase Ledger recorded PO query" in query.json()["po_query_notes"]
    assert "BST]" in query.json()["po_query_notes"] or "GMT]" in query.json()["po_query_notes"]
    assert "Goods receipt is missing." in query.json()["po_query_notes"]
    assert query.json()["po_query_category"] == "missing goods receipt"
    assert [move[1] for move in sharepoint_moves] == ["On Hold - Queries"]

    # A second query leaves the PDF in the On Hold - Queries folder.
    again = client.post(
        f"/api/invoices/{invoice_id}/po-match",
        json={
            "matched": False,
            "notes": "Still no goods receipt.",
            "purchasing_contact": "purchasing@example.test",
        },
    )
    assert again.json()["status"] == "PO Query / Matching Issue"
    assert len(sharepoint_moves) == 1

    matched = client.post(
        f"/api/invoices/{invoice_id}/po-match",
        json={"matched": True, "notes": "Goods receipt recorded."},
    )
    assert matched.json()["status"] == "Awaiting Dynamics Registration"
    assert sharepoint_moves[-1][1] == "Invoices/Acme Trading Ltd/PO Invoices/PO Match"
    assert "Goods receipt is missing." in matched.json()["po_query_notes"]
    assert "Goods receipt recorded." in matched.json()["po_query_notes"]

    registered = client.post(
        f"/api/invoices/{invoice_id}/register-sage",
        json={"irj_number": matched.json()["irj_number"]},
    )
    assert registered.status_code == 200
    # Registered, it comes back to PO Matching, which approves it for payment.
    assert registered.json()["status"] == "Awaiting PO Matching"
    assert registered.json()["sage_registered_by"] == "Purchase Ledger"
    approved = client.post(
        f"/api/invoices/{invoice_id}/po-match", json={"matched": True, "notes": None}
    )
    assert approved.status_code == 200, approved.text
    # This supplier has no payment method, so routing it needs Purchase Ledger.
    assert approved.json()["status"] == "Payment Routing Issue / On Hold"


def test_older_po_matching_record_can_be_rejected(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("po-reject.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "PO-REJECT",
            "purchase_order_number": "PO-REJECT",
        },
    )
    client.app.state.invoice_store.update_fields(
        invoice_id, status="Awaiting PO Matching"
    )

    rejected = client.post(
        f"/api/invoices/{invoice_id}/reject",
        json={"reason": "Invoice is not valid for this company."},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "Rejected"
    assert rejected.json()["rejection_reason"] == (
        "Invoice is not valid for this company."
    )


# ---------------------------------------------------------------------------
# Duplicate detection
# ---------------------------------------------------------------------------


def test_duplicate_invoice_is_flagged_for_review(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    original_id = _upload_and_confirm(client, supplier_invoice_number="DUP-1")
    original_irj = client.get(f"/api/invoices/{original_id}").json()["irj_number"]

    # A second invoice for the same company/supplier/supplier-invoice-number
    # combination should be flagged rather than routed.
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload2 = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("invoice2.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice2_id = upload2.json()["id"]
    confirm2 = client.post(
        f"/api/invoices/{invoice2_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "DUP-1",
            "invoice_value": 500.0,
        },
    )
    assert confirm2.status_code == 200
    body = confirm2.json()
    assert body["status"] == "Needs Review"
    assert body["duplicate_of_invoice_id"] is not None
    assert body["review_reason"].startswith(
        f"It's a duplicate of IRJ {original_irj}"
    )

    # Purchase Ledger can override once they've confirmed it's genuinely
    # a separate invoice.
    override = client.post(
        f"/api/invoices/{invoice2_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "DUP-1",
            "invoice_value": 500.0,
            "override_duplicate": True,
        },
    )
    assert override.status_code == 200
    assert override.json()["status"] == "Awaiting Sage Registration"
    assert override.json()["duplicate_of_invoice_id"] is None


def test_confirmed_duplicate_can_be_cancelled(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    original_id = _upload_and_confirm(client, supplier_invoice_number="DUP-CANCEL")
    original_irj = client.get(f"/api/invoices/{original_id}").json()["irj_number"]

    login(client, "purchase.ledger", "ChangeMe-PL1!")
    upload = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("duplicate.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice_id = upload.json()["id"]
    duplicate = client.post(
        f"/api/invoices/{invoice_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": "DUP-CANCEL",
            "invoice_value": 500.0,
        },
    )
    assert duplicate.json()["status"] == "Needs Review"

    cancelled = client.post(f"/api/invoices/{invoice_id}/cancel-duplicate")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "Cancelled - Duplicate"
    assert cancelled.json()["cancelled_by"] == "Purchase Ledger"
    assert cancelled.json()["cancellation_reason"] == (
        f"Confirmed duplicate of IRJ {original_irj}."
    )


def test_duplicate_invoice_is_flagged_when_invoice_number_is_blank(
    tmp_path: Path,
) -> None:
    """If Purchase Ledger confirms an invoice without typing a supplier
    invoice number (e.g. AI extraction hasn't run and nobody filled it in
    manually), the primary company+supplier+number duplicate key has
    nothing to compare -- but re-processing the exact same source PDF
    should still be caught via the file-identity fallback rather than
    silently routing a second time."""
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")

    upload1 = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("same-invoice.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice1_id = upload1.json()["id"]
    confirm1 = client.post(
        f"/api/invoices/{invoice1_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": None,
            "invoice_value": 500.0,
        },
    )
    assert confirm1.status_code == 200, confirm1.text
    assert confirm1.json()["status"] == "Awaiting Sage Registration"
    registered = client.post(f"/api/invoices/{invoice1_id}/register-sage", json={})
    assert registered.status_code == 200, registered.text

    # The exact same PDF (same filename + size) is added again and
    # confirmed the same way, again without a supplier invoice number.
    upload2 = client.post(
        "/api/invoices/manual-upload",
        files={"file": ("same-invoice.pdf", VALID_PDF_BYTES, "application/pdf")},
    )
    invoice2_id = upload2.json()["id"]
    confirm2 = client.post(
        f"/api/invoices/{invoice2_id}/confirm",
        json={
            "company": "Acme Trading Ltd",
            "supplier": "Supplier Ltd",
            "supplier_invoice_number": None,
            "invoice_value": 500.0,
        },
    )
    assert confirm2.status_code == 200, confirm2.text
    body = confirm2.json()
    assert body["status"] == "Needs Review"
    assert body["duplicate_of_invoice_id"] == invoice1_id
    assert body["review_reason"].startswith(
        f"It's a duplicate of IRJ {registered.json()['irj_number']}"
    )
    assert "matched on matching filename and file size" in body["review_reason"]


def test_auto_confirm_switch_is_admin_only_and_off_by_default(tmp_path: Path) -> None:
    client = make_client(tmp_path)
    login(client, "purchase.ledger", "ChangeMe-PL1!")
    assert client.get("/api/admin/ai-auto-confirm").status_code == 403
    assert client.put("/api/admin/ai-auto-confirm", json={"enabled": True}).status_code == 403

    login(client, "admin", "ChangeMe-Admin1!")
    assert client.get("/api/admin/ai-auto-confirm").json() == {"enabled": False}
    assert client.put("/api/admin/ai-auto-confirm", json={"enabled": True}).json() == {"enabled": True}
    assert client.get("/api/admin/ai-auto-confirm").json() == {"enabled": True}
    client.put("/api/admin/ai-auto-confirm", json={"enabled": False})
    assert client.get("/api/admin/ai-auto-confirm").json() == {"enabled": False}
