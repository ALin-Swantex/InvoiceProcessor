import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

import pytest
from fastapi.testclient import TestClient

from app.activity_feed import ActivityFeedStore
from app.auth import AuthStore
from app.invoices import InvoiceStore
from app.main import create_app
from app.outlook_notifications import OutlookNotificationStore
from app.outlook_worker import OutlookInvoiceWorker
from app.sharepoint import SharePointClient
from app.sharepoint_intake import SharePointIncomingMonitor
from tests.pdf_helpers import VALID_PDF_BYTES


class FakeOutlookRetriever:
    def __init__(self, pdf_path: Path, *, attachments: bool = True) -> None:
        self.pdf_path = pdf_path
        self.attachments = attachments
        self.received_since: datetime | None = None

    async def list_invoice_emails(
        self,
        limit: int = 20,
        unread_only: bool = True,
        received_since: datetime | None = None,
    ) -> list[dict[str, object]]:
        self.received_since = received_since
        return [{"id": "message-1", "hasAttachments": True}]

    async def get_invoice_email(self, message_id: str) -> dict[str, object]:
        return {
            "id": message_id,
            "internetMessageId": "<invoice@example.test>",
            "subject": "Supplier invoice 1001",
            "from": {
                "emailAddress": {
                    "name": "Supplier Ltd",
                    "address": "accounts@supplier.example",
                }
            },
            "receivedDateTime": "2026-04-06T10:00:00Z",
        }

    async def list_invoice_attachments(
        self, message_id: str
    ) -> list[dict[str, object]]:
        if not self.attachments:
            return []
        return [
            {
                "id": "attachment-1",
                "name": "invoice-1001.pdf",
                "size": self.pdf_path.stat().st_size,
            }
        ]

    async def download_invoice_attachment(
        self, message_id: str, attachment_id: str, filename: str
    ) -> str:
        # Like the real client, every download is a new local file.
        self.downloads = getattr(self, "downloads", [])
        copy = self.pdf_path.with_name(
            f"download-{len(self.downloads) + 1}-{self.pdf_path.name}"
        )
        copy.write_bytes(self.pdf_path.read_bytes())
        self.downloads.append(copy)
        return str(copy)


class FakeExcelRetriever(FakeOutlookRetriever):
    async def list_invoice_attachments(
        self, message_id: str
    ) -> list[dict[str, object]]:
        return [
            {
                "id": "excel-attachment-1",
                "name": "invoice-1001.xlsx",
                "size": 1234,
            }
        ]


class FakeSharePointIncomingClient:
    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes]] = []
        self.conflict_behaviors: list[str] = []
        self.moves: list[tuple[str, str, str]] = []

    def upload_to_incoming(
        self,
        filename: str,
        content: bytes,
        *,
        conflict_behavior: str = "rename",
    ) -> dict[str, object]:
        self.uploads.append((filename, content))
        self.conflict_behaviors.append(conflict_behavior)
        return {
            "id": "sharepoint-item-1",
            "name": filename,
            "size": len(content),
            "file": {"mimeType": "application/pdf"},
            "webUrl": "https://sharepoint.example/invoice.pdf",
        }

    def list_incoming_pdfs(self) -> list[dict[str, object]]:
        return []

    def download_item(self, item_id: str) -> bytes:
        raise AssertionError("Outlook content should be passed directly to intake")

    def get_item_web_url(self, item: dict[str, object]) -> str | None:
        return str(item["webUrl"])

    def move_to_folder(
        self, item_id: str, folder: str, filename: str
    ) -> dict[str, object]:
        self.moves.append((item_id, folder, filename))
        return {
            "id": item_id,
            "name": filename,
            "webUrl": f"https://sharepoint.example/{folder}/{filename}",
        }


class RetryingMultiAttachmentRetriever(FakeOutlookRetriever):
    def __init__(self, directory: Path) -> None:
        super().__init__(directory / "unused.pdf")
        self.directory = directory
        self.second_attempts = 0
        self.downloaded_ids: list[str] = []

    async def list_invoice_attachments(
        self, message_id: str
    ) -> list[dict[str, object]]:
        return [
            {"id": "attachment-1", "name": "invoice-1.pdf", "size": 100},
            {"id": "attachment-2", "name": "invoice-2.pdf", "size": 100},
        ]

    async def download_invoice_attachment(
        self, message_id: str, attachment_id: str, filename: str
    ) -> str:
        self.downloaded_ids.append(attachment_id)
        if attachment_id == "attachment-2":
            self.second_attempts += 1
            if self.second_attempts == 1:
                raise RuntimeError("temporary download failure")
        path = self.directory / f"{attachment_id}.pdf"
        path.write_bytes(VALID_PDF_BYTES)
        return str(path)


class UniqueSharePointIncomingClient(FakeSharePointIncomingClient):
    def upload_to_incoming(
        self,
        filename: str,
        content: bytes,
        *,
        conflict_behavior: str = "rename",
    ) -> dict[str, object]:
        self.uploads.append((filename, content))
        self.conflict_behaviors.append(conflict_behavior)
        item_number = len(self.uploads)
        return {
            "id": f"sharepoint-item-{item_number}",
            "name": filename,
            "size": len(content),
            "file": {"mimeType": "application/pdf"},
            "webUrl": f"https://sharepoint.example/invoice-{item_number}.pdf",
        }


class IdempotentSharePointIncomingClient(FakeSharePointIncomingClient):
    def __init__(self) -> None:
        super().__init__()
        self.items_by_name: dict[str, dict[str, object]] = {}

    def upload_to_incoming(
        self,
        filename: str,
        content: bytes,
        *,
        conflict_behavior: str = "rename",
    ) -> dict[str, object]:
        self.uploads.append((filename, content))
        self.conflict_behaviors.append(conflict_behavior)
        existing = self.items_by_name.get(filename)
        if existing is not None and conflict_behavior == "replace":
            return existing
        item = {
            "id": f"sharepoint-item-{len(self.items_by_name) + 1}",
            "name": filename,
            "size": len(content),
            "file": {"mimeType": "application/pdf"},
            "webUrl": "https://sharepoint.example/idempotent-invoice.pdf",
        }
        self.items_by_name[filename] = item
        return item


class FailFirstIngestMonitor(SharePointIncomingMonitor):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.failed = False

    def ingest_item(
        self,
        item: dict[str, object],
        **kwargs: object,
    ):
        if not self.failed:
            self.failed = True
            raise RuntimeError("database unavailable after upload")
        return super().ingest_item(item, **kwargs)


def queued_store(tmp_path: Path) -> OutlookNotificationStore:
    store = OutlookNotificationStore(tmp_path / "notifications.db")
    store.enqueue(
        subscription_id="subscription-1",
        message_id="message-1",
        resource="Users/mailbox/Messages/message-1",
        change_type="created",
        payload={"resourceData": {"id": "message-1"}},
    )
    return store


def test_worker_persists_outlook_pdf_and_completes_notification(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "invoice-1001.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    notifications = queued_store(tmp_path)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    worker = OutlookInvoiceWorker(
        notifications,
        invoices,
        FakeOutlookRetriever(pdf_path),
    )

    assert asyncio.run(worker.process_next()) is True

    records = invoices.list()
    assert len(records) == 1
    assert records[0].sender_address == "accounts@supplier.example"
    assert records[0].status == "Awaiting AI Extraction"
    completed = notifications.list(status="completed")
    assert len(completed) == 1
    assert completed[0].attempts == 1

    client = TestClient(
        create_app(
            invoice_store=invoices,
            auth_store=AuthStore(tmp_path / "auth.db"),
            activity_feed=ActivityFeedStore(tmp_path / "activity_feed.db"),
            notification_store=OutlookNotificationStore(
                tmp_path / "outlook_notifications.db"
            ),
        )
    )
    login = client.post(
        "/api/auth/login",
        json={"username": "purchase.ledger", "password": "ChangeMe-PL1!"},
    )
    assert login.status_code == 200
    listed = client.get("/api/invoices")
    served_pdf = client.get(f"/api/invoices/{records[0].id}/pdf")
    assert listed.json()[0]["subject"] == "Supplier invoice 1001"
    assert served_pdf.status_code == 200
    assert served_pdf.content.startswith(b"%PDF-")


def test_worker_runs_configured_extraction_after_outlook_intake(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "invoice-1001.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    extracted_ids: list[int] = []
    worker = OutlookInvoiceWorker(
        queued_store(tmp_path),
        invoices,
        FakeOutlookRetriever(pdf_path),
        extraction_runner=extracted_ids.append,
    )

    assert asyncio.run(worker.process_next()) is True

    assert extracted_ids == [invoices.list()[0].id]


def test_worker_uploads_outlook_pdf_to_sharepoint_before_registration(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "invoice-1001.pdf"
    content = VALID_PDF_BYTES
    pdf_path.write_bytes(content)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    fake_sharepoint = FakeSharePointIncomingClient()
    extracted_ids: list[int] = []
    monitor = SharePointIncomingMonitor(
        cast(SharePointClient, fake_sharepoint),
        invoices,
        cache_directory=tmp_path / "cache",
        extraction_runner=extracted_ids.append,
    )
    worker = OutlookInvoiceWorker(
        queued_store(tmp_path),
        invoices,
        FakeOutlookRetriever(pdf_path),
        incoming_monitor=monitor,
    )

    assert asyncio.run(worker.process_next()) is True

    record = invoices.list()[0]
    assert len(fake_sharepoint.uploads) == 1
    assert fake_sharepoint.uploads[0][0].startswith("outlook-")
    assert fake_sharepoint.uploads[0][0].endswith("-invoice-1001.pdf")
    assert fake_sharepoint.uploads[0][1] == content
    assert fake_sharepoint.conflict_behaviors == ["replace"]
    assert record.message_id == "message-1"
    assert record.attachment_id == "attachment-1"
    assert record.sharepoint_item_id == "sharepoint-item-1"
    assert record.sender_address == "accounts@supplier.example"
    assert extracted_ids == [record.id]


def test_outlook_intake_flags_identical_pdf_before_extraction(
    tmp_path: Path,
) -> None:
    invoices = InvoiceStore(tmp_path / "invoices.db")
    first_path = tmp_path / "first.pdf"
    first_path.write_bytes(VALID_PDF_BYTES)
    original = invoices.add_from_outlook(
        message={"id": "earlier-message"},
        attachment={"id": "earlier-attachment", "name": "original.pdf"},
        stored_path=first_path,
    )
    extracted_ids: list[int] = []
    monitor = SharePointIncomingMonitor(
        cast(SharePointClient, FakeSharePointIncomingClient()),
        invoices,
        cache_directory=tmp_path / "cache",
        extraction_runner=extracted_ids.append,
        activity_feed=ActivityFeedStore(tmp_path / "activity.db"),
    )

    duplicate = monitor.ingest_item(
        {
            "id": "new-sharepoint-item",
            "name": "resent.pdf",
            "size": len(VALID_PDF_BYTES),
            "webUrl": "https://sharepoint.example/resent.pdf",
        },
        source_message={"id": "new-message"},
        source_attachment={"id": "new-attachment", "name": "resent.pdf"},
        content=VALID_PDF_BYTES,
        event_type="outlook_intake",
        check_identical_pdf=True,
    )

    assert duplicate is not None
    assert duplicate.status == "Needs Review"
    assert duplicate.duplicate_of_invoice_id == original.id
    assert "identical PDF content" in str(duplicate.review_reason)
    assert extracted_ids == []
    assert monitor.client.moves == [
        (
            "new-sharepoint-item",
            "Invoices/Flagged Invoices",
            "resent.pdf",
        )
    ]


class EarlierCopyInSharePointClient(FakeSharePointIncomingClient):
    def download_item(self, item_id: str) -> bytes:
        assert item_id == "earlier-sharepoint-item"
        return VALID_PDF_BYTES


def test_identical_pdf_is_flagged_when_the_earlier_copy_is_only_in_sharepoint(
    tmp_path: Path,
) -> None:
    # The earlier invoice was registered on another machine, so its stored
    # path does not exist here; SharePoint still has its PDF.
    invoices = InvoiceStore(tmp_path / "invoices.db")
    original = invoices.add_from_outlook(
        message={"id": "earlier-message"},
        attachment={
            "id": "earlier-attachment",
            "name": "original.pdf",
            "sharepoint_item_id": "earlier-sharepoint-item",
        },
        stored_path=tmp_path / "other-machine" / "original.pdf",
    )
    monitor = SharePointIncomingMonitor(
        cast(SharePointClient, EarlierCopyInSharePointClient()),
        invoices,
        cache_directory=tmp_path / "cache",
        extraction_runner=lambda invoice_id: None,
        activity_feed=ActivityFeedStore(tmp_path / "activity.db"),
    )

    duplicate = monitor.ingest_item(
        {
            "id": "new-sharepoint-item",
            "name": "resent.pdf",
            "size": len(VALID_PDF_BYTES),
            "webUrl": "https://sharepoint.example/resent.pdf",
        },
        source_message={"id": "new-message"},
        source_attachment={"id": "new-attachment", "name": "resent.pdf"},
        content=VALID_PDF_BYTES,
        event_type="outlook_intake",
        check_identical_pdf=True,
    )

    assert duplicate is not None
    assert duplicate.duplicate_of_invoice_id == original.id
    assert "identical PDF content" in str(duplicate.review_reason)


class FailingMoveSharePointIncomingClient(FakeSharePointIncomingClient):
    def move_to_folder(
        self, item_id: str, folder: str, filename: str
    ) -> dict[str, object]:
        raise RuntimeError("SharePoint move failed")


def test_identical_pdf_stays_flagged_when_the_flagged_move_fails(
    tmp_path: Path,
) -> None:
    invoices = InvoiceStore(tmp_path / "invoices.db")
    first_path = tmp_path / "first.pdf"
    first_path.write_bytes(VALID_PDF_BYTES)
    original = invoices.add_from_outlook(
        message={"id": "earlier-message"},
        attachment={"id": "earlier-attachment", "name": "original.pdf"},
        stored_path=first_path,
    )
    extracted_ids: list[int] = []
    monitor = SharePointIncomingMonitor(
        cast(SharePointClient, FailingMoveSharePointIncomingClient()),
        invoices,
        cache_directory=tmp_path / "cache",
        extraction_runner=extracted_ids.append,
    )
    item = {
        "id": "new-sharepoint-item",
        "name": "resent.pdf",
        "size": len(VALID_PDF_BYTES),
        "webUrl": "https://sharepoint.example/resent.pdf",
    }

    with pytest.raises(RuntimeError, match="SharePoint move failed"):
        monitor.ingest_item(
            item,
            source_message={"id": "new-message"},
            source_attachment={"id": "new-attachment", "name": "resent.pdf"},
            content=VALID_PDF_BYTES,
            event_type="outlook_intake",
            check_identical_pdf=True,
        )

    record = invoices.get_by_sharepoint_item_id("new-sharepoint-item")
    assert record is not None
    assert record.status == "Needs Review"
    assert record.duplicate_of_invoice_id == original.id
    assert extracted_ids == []
    # The Incoming scan finds the PDF still there and leaves it flagged.
    assert monitor.ingest_item(item) is None
    assert invoices.get(record.id) == record
    assert extracted_ids == []


def test_worker_repairs_existing_unlinked_outlook_attachment(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "invoice-1001.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    retriever = FakeOutlookRetriever(pdf_path)
    message = asyncio.run(retriever.get_invoice_email("message-1"))
    attachment = asyncio.run(retriever.list_invoice_attachments("message-1"))[0]
    existing = invoices.add_from_outlook(
        message=message,
        attachment=attachment,
        stored_path=pdf_path,
    )
    assert existing.sharepoint_item_id is None

    fake_sharepoint = FakeSharePointIncomingClient()
    monitor = SharePointIncomingMonitor(
        cast(SharePointClient, fake_sharepoint),
        invoices,
        cache_directory=tmp_path / "cache",
    )
    worker = OutlookInvoiceWorker(
        queued_store(tmp_path),
        invoices,
        retriever,
        incoming_monitor=monitor,
    )

    assert asyncio.run(worker.process_next()) is True

    records = invoices.list()
    assert len(records) == 1
    assert records[0].id == existing.id
    assert records[0].sharepoint_item_id == "sharepoint-item-1"
    assert records[0].sharepoint_web_url == (
        "https://sharepoint.example/invoice.pdf"
    )


def test_worker_persists_converted_excel_as_a_pdf(tmp_path: Path) -> None:
    converted_pdf = tmp_path / "invoice-1001.pdf"
    converted_pdf.write_bytes(VALID_PDF_BYTES)
    notifications = queued_store(tmp_path)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    retriever = FakeExcelRetriever(converted_pdf)
    worker = OutlookInvoiceWorker(
        notifications,
        invoices,
        retriever,
    )

    assert asyncio.run(worker.process_next()) is True

    record = invoices.list()[0]
    assert record.attachment_id == "excel-attachment-1"
    assert record.original_filename == "invoice-1001.pdf"
    assert record.stored_path == str(retriever.downloads[0])
    assert record.size_bytes == converted_pdf.stat().st_size


def test_worker_completes_email_without_supported_attachments(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "unused.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    notifications = queued_store(tmp_path)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    worker = OutlookInvoiceWorker(
        notifications,
        invoices,
        FakeOutlookRetriever(pdf_path, attachments=False),
    )

    # The webhook queues every inbox message; one with no invoice attachment
    # is skipped, not failed.
    assert asyncio.run(worker.process_next()) is True

    assert notifications.list(status="failed") == []
    assert len(notifications.list(status="completed")) == 1
    assert invoices.list() == []


def test_worker_is_idempotent_for_duplicate_invoice_attachment(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "invoice.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    notifications = queued_store(tmp_path)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    worker = OutlookInvoiceWorker(
        notifications,
        invoices,
        FakeOutlookRetriever(pdf_path),
    )

    asyncio.run(worker.process_next())
    notifications.enqueue(
        subscription_id="subscription-2",
        message_id="message-1",
        resource="Users/mailbox/Messages/message-1",
        change_type="created",
        payload={"resourceData": {"id": "message-1"}},
    )
    asyncio.run(worker.process_next())

    assert len(invoices.list()) == 1


def test_worker_retry_skips_attachments_already_registered_in_sharepoint(
    tmp_path: Path,
) -> None:
    notifications = queued_store(tmp_path)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    retriever = RetryingMultiAttachmentRetriever(tmp_path)
    fake_sharepoint = UniqueSharePointIncomingClient()
    monitor = SharePointIncomingMonitor(
        cast(SharePointClient, fake_sharepoint),
        invoices,
        cache_directory=tmp_path / "cache",
    )
    worker = OutlookInvoiceWorker(
        notifications,
        invoices,
        retriever,
        incoming_monitor=monitor,
    )

    with pytest.raises(RuntimeError, match="temporary download failure"):
        asyncio.run(worker.process_next())

    notifications.enqueue(
        subscription_id="subscription-2",
        message_id="message-1",
        resource="Users/mailbox/Messages/message-1",
        change_type="created",
        payload={"resourceData": {"id": "message-1"}},
    )
    assert asyncio.run(worker.process_next()) is True

    records = sorted(invoices.list(), key=lambda record: record.attachment_id)
    assert [record.attachment_id for record in records] == [
        "attachment-1",
        "attachment-2",
    ]
    assert retriever.downloaded_ids == [
        "attachment-1",
        "attachment-2",
        "attachment-2",
    ]
    assert len(fake_sharepoint.uploads) == 2
    assert fake_sharepoint.conflict_behaviors == ["replace", "replace"]


def test_worker_reuses_drive_item_after_failure_between_upload_and_registration(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "invoice.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    notifications = queued_store(tmp_path)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    fake_sharepoint = IdempotentSharePointIncomingClient()
    monitor = FailFirstIngestMonitor(
        cast(SharePointClient, fake_sharepoint),
        invoices,
        cache_directory=tmp_path / "cache",
    )
    worker = OutlookInvoiceWorker(
        notifications,
        invoices,
        FakeOutlookRetriever(pdf_path),
        incoming_monitor=monitor,
    )

    with pytest.raises(RuntimeError, match="database unavailable after upload"):
        asyncio.run(worker.process_next())
    assert invoices.list() == []

    uploaded_item = next(iter(fake_sharepoint.items_by_name.values()))
    SharePointIncomingMonitor.ingest_item(
        monitor,
        uploaded_item,
        content=VALID_PDF_BYTES,
    )
    notifications.enqueue(
        subscription_id="subscription-2",
        message_id="message-1",
        resource="Users/mailbox/Messages/message-1",
        change_type="created",
        payload={"resourceData": {"id": "message-1"}},
    )

    assert asyncio.run(worker.process_next()) is True
    records = invoices.list()
    assert len(records) == 1
    assert records[0].sharepoint_item_id == uploaded_item["id"]
    assert records[0].message_id == "message-1"
    assert records[0].attachment_id == "attachment-1"
    assert len(fake_sharepoint.items_by_name) == 1
    assert fake_sharepoint.conflict_behaviors == ["replace", "replace"]

    fake_sharepoint.items_by_name.clear()
    notifications.enqueue(
        subscription_id="subscription-3",
        message_id="message-1",
        resource="Users/mailbox/Messages/message-1",
        change_type="created",
        payload={"resourceData": {"id": "message-1"}},
    )

    assert asyncio.run(worker.process_next()) is True
    assert len(invoices.list()) == 1
    assert len(fake_sharepoint.uploads) == 2


def test_local_polling_enqueues_unread_outlook_messages(tmp_path: Path) -> None:
    pdf_path = tmp_path / "invoice.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    notifications = OutlookNotificationStore(tmp_path / "notifications.db")
    retriever = FakeOutlookRetriever(pdf_path)
    worker = OutlookInvoiceWorker(
        notifications,
        InvoiceStore(tmp_path / "invoices.db"),
        retriever,
    )

    start = datetime(2026, 9, 24, tzinfo=timezone.utc)
    assert asyncio.run(worker.enqueue_from_mailbox(received_since=start)) == 1
    assert asyncio.run(worker.enqueue_from_mailbox(received_since=start)) == 0
    assert retriever.received_since == start

    pending = notifications.list()
    assert len(pending) == 1
    assert pending[0].message_id == "message-1"
    assert pending[0].subscription_id == "local-mcp-polling"


def test_upload_name_does_not_depend_on_leftover_local_downloads(
    tmp_path: Path,
) -> None:
    # An earlier interrupted run left invoice-1001.pdf on disk, so this
    # download was saved as invoice-1001_2.pdf. The SharePoint name must still
    # be the same as on the first attempt, so 'replace' overwrites that upload
    # instead of creating a second Incoming file (and a second invoice).
    pdf_path = tmp_path / "invoice-1001_2.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    fake_sharepoint = FakeSharePointIncomingClient()
    monitor = SharePointIncomingMonitor(
        cast(SharePointClient, fake_sharepoint),
        invoices,
        cache_directory=tmp_path / "cache",
    )
    retriever = FakeOutlookRetriever(pdf_path)
    worker = OutlookInvoiceWorker(
        queued_store(tmp_path),
        invoices,
        retriever,
        incoming_monitor=monitor,
    )

    assert asyncio.run(worker.process_next()) is True

    assert fake_sharepoint.uploads[0][0].endswith("-invoice-1001.pdf")
    assert not retriever.downloads[0].exists()  # the download is not left behind


def test_failed_registration_removes_the_local_download(tmp_path: Path) -> None:
    pdf_path = tmp_path / "invoice-1001.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    invoices = InvoiceStore(tmp_path / "invoices.db")
    monitor = SharePointIncomingMonitor(
        cast(SharePointClient, FakeSharePointIncomingClient()),
        invoices,
        cache_directory=tmp_path / "cache",
    )

    def failing_ingest(*args: object, **kwargs: object) -> None:
        raise RuntimeError("database unavailable")

    monitor.ingest_item = failing_ingest  # type: ignore[method-assign]
    retriever = FakeOutlookRetriever(pdf_path)
    worker = OutlookInvoiceWorker(
        queued_store(tmp_path),
        invoices,
        retriever,
        incoming_monitor=monitor,
    )

    with pytest.raises(RuntimeError):
        asyncio.run(worker.process_next())

    assert not retriever.downloads[0].exists()


def test_local_polling_never_looks_before_the_intake_start_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = tmp_path / "invoice.pdf"
    pdf_path.write_bytes(VALID_PDF_BYTES)
    retriever = FakeOutlookRetriever(pdf_path)
    worker = OutlookInvoiceWorker(
        OutlookNotificationStore(tmp_path / "notifications.db"),
        InvoiceStore(tmp_path / "invoices.db"),
        retriever,
    )
    monkeypatch.setenv("OUTLOOK_INTAKE_START_DATE", "2026-09-24")

    # A catch-up reaching further back is cut to the start date (midnight UK, BST).
    asyncio.run(worker.enqueue_from_mailbox(received_since=datetime(2026, 9, 1, tzinfo=timezone.utc)))
    assert retriever.received_since == datetime(2026, 9, 23, 23, tzinfo=timezone.utc)

    # A later window is left alone.
    later = datetime(2026, 10, 1, tzinfo=timezone.utc)
    asyncio.run(worker.enqueue_from_mailbox(received_since=later))
    assert retriever.received_since == later

    monkeypatch.setenv("OUTLOOK_INTAKE_START_DATE", "24/09/2026")
    with pytest.raises(RuntimeError, match="OUTLOOK_INTAKE_START_DATE"):
        asyncio.run(worker.enqueue_from_mailbox(received_since=later))
