"""Builders shared by several test modules (test modules do not import
from each other)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.activity_feed import ActivityFeedStore
from app.approval_matrix import ApprovalMatrixStore
from app.auth import AuthStore
from app.companies import CompanyStore
from app.config_db import SQLiteProcessConfigurationStore
from app.invoice_lifecycle import InvoiceLifecycle
from app.invoices import InvoiceStore
from app.irj import IrjNumberGenerator
from app.main import create_app
from app.outlook_notifications import OutlookNotificationStore
from app.supplier_terms import SupplierTermsStore
from app.suppliers import SupplierStore

CLIENT_STATE = "test-client-state"


def client_for(tmp_path) -> TestClient:
    return TestClient(
        create_app(
            invoice_store=InvoiceStore(tmp_path / "invoices.db"),
            auth_store=AuthStore(tmp_path / "auth.db"),
            companies_store=CompanyStore(tmp_path / "config.db"),
            suppliers_store=SupplierStore(tmp_path / "config.db"),
            approval_matrix_store=ApprovalMatrixStore(tmp_path / "config.db"),
            activity_feed=ActivityFeedStore(tmp_path / "activity_feed.db"),
            notification_store=OutlookNotificationStore(
                tmp_path / "outlook_notifications.db"
            ),
        )
    )


def make_client(tmp_path: Path) -> TestClient:
    # Every store must be pointed at tmp_path -- create_app() otherwise
    # falls back to the real runtime_data/*.db files, which would let test
    # runs silently write fabricated invoices/IRJ numbers/activity events
    # into whatever the live dev server is using.
    return TestClient(
        create_app(
            invoice_store=InvoiceStore(tmp_path / "invoices.db"),
            auth_store=AuthStore(tmp_path / "auth.db"),
            companies_store=CompanyStore(tmp_path / "config.db"),
            suppliers_store=SupplierStore(tmp_path / "config.db"),
            approval_matrix_store=ApprovalMatrixStore(tmp_path / "config.db"),
            process_configuration_store=SQLiteProcessConfigurationStore(
                tmp_path / "config.db"
            ),
            activity_feed=ActivityFeedStore(tmp_path / "activity_feed.db"),
            notification_store=OutlookNotificationStore(
                tmp_path / "outlook_notifications.db"
            ),
            auto_configure_sharepoint=False,
        )
    )


def webhook_client(tmp_path: Path) -> tuple[TestClient, OutlookNotificationStore]:
    store = OutlookNotificationStore(tmp_path / "notifications.db")
    client = TestClient(
        create_app(
            notification_store=store,
            webhook_client_state=CLIENT_STATE,
            auth_store=AuthStore(tmp_path / "auth.db"),
            invoice_store=InvoiceStore(tmp_path / "invoices.db"),
            activity_feed=ActivityFeedStore(tmp_path / "activity_feed.db"),
        )
    )
    return client, store


def login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text


def lifecycle_with_invoice(tmp_path: Path) -> tuple[InvoiceLifecycle, InvoiceStore, int]:
    pdf = tmp_path / "invoice.pdf"
    pdf.write_bytes(b"%PDF-1.7\n%%EOF")
    store = InvoiceStore(tmp_path / "invoices.db")
    invoice = store.add_from_outlook(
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
        supplier_terms_store=SupplierTermsStore(tmp_path / "config.db"),
    )
    return lifecycle, store, invoice.id


def lifecycle_without_supplier_terms(tmp_path: Path) -> tuple[InvoiceLifecycle, InvoiceStore, int]:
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
    )
    return lifecycle, store, record.id


def confirm_invoice(lifecycle: InvoiceLifecycle, invoice_id: int, **overrides: object) -> object:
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
    return lifecycle.confirm_and_route(invoice_id, **fields)
