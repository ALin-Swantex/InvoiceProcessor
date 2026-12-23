"""State shared by every stage: the stores, the claim-and-transition helpers and SharePoint filing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import contextmanager
from typing import Callable, Iterator

from app.activity_feed import ROLE_PURCHASE_LEDGER, ActivityFeedStore
from app.ai_extraction import (
    ExtractionResult,
    ReferenceData,
    confidence_threshold,
    run_ai_extraction,
)
from app.approval_matrix import ALL_COMPANIES, ApprovalMatrixStore
from app.companies import CompanyStore
from app.company_folders import (
    FLAGGED_INVOICES_FOLDER,
    ON_HOLD_QUERIES_FOLDER,
    REJECTED_INVOICES_FOLDER,
    CompanyFolderStructure,
)
from app.document_classification import (
    DocumentClassification,
    classify_pdf_document,
)
from app.invoices import InvoiceRecord, InvoiceStore
from app.irj import IrjNumberGenerator
from app.sharepoint import SharePointClient, SharePointError
from app.suppliers import SupplierStore
from app.supplier_terms import SupplierTermsStore
from app.workflow import clean_invoice_filename, prefixed_invoice_filename
from app.statuses import PROCESSING_STATUSES, REGISTRATION_STATUSES, Status
from app.lifecycle.common import (
    PO_REGISTRATION_STATUSES,
    STATUS_FOLDERS,
    InvoiceLifecycleError,
    default_po_registration,
    po_registration_setting_key,
)

# Saved with the status that ends a claim (see LifecycleBase._claimed).
_CLAIM_ENDED: dict[str, object] = {"claimed_from_status": None, "claimed_at": None}


class LifecycleBase:
    """Orchestrates every stage of the invoice workflow: AI extraction, company/IRJ/routing, SharePoint filing,
    PO matching, nominal approvals (Approver 1 / Approver 2), payment, and
    bank reconciliation.

    `sharepoint_client` may be None (e.g. no SharePoint site configured yet).
    In that case the workflow still progresses through every status; the
    SharePoint move is simply skipped and recorded as a pending integration
    step in the activity feed, so the rest of the process can be tested
    before SharePoint credentials exist.

    The company, supplier and approval-matrix stores are required: the
    web app and the worker pass the same stores they use everywhere else, so
    an Admin edit is seen here at once. `supplier_terms_store` may be None;
    payment routing then holds the invoice with a clear reason.
    """

    def __init__(
        self,
        invoice_store: InvoiceStore,
        irj_generator: IrjNumberGenerator,
        activity_feed: ActivityFeedStore,
        sharepoint_client: SharePointClient | None,
        companies_store: CompanyStore,
        approval_matrix_store: ApprovalMatrixStore,
        suppliers_store: SupplierStore,
        supplier_terms_store: SupplierTermsStore | None = None,
        configuration_getter: Callable[[str, str | None], str | None] | None = None,
        extraction_runner: Callable[[Path], ExtractionResult] | None = None,
        classification_runner: Callable[[Path], DocumentClassification] = (
            classify_pdf_document
        ),
    ) -> None:
        self.invoice_store = invoice_store
        self.irj_generator = irj_generator
        self.activity_feed = activity_feed
        self.sharepoint_client = sharepoint_client
        self.companies_store = companies_store
        self.approval_matrix_store = approval_matrix_store
        self.suppliers_store = suppliers_store
        self.supplier_terms_store = supplier_terms_store
        self.configuration_getter = configuration_getter
        # By default extraction is given the configured companies and suppliers
        # so the model can return exactly the names the application knows.
        self.extraction_runner = extraction_runner or self._extract_with_reference_data
        self.classification_runner = classification_runner

    def _extract_with_reference_data(self, pdf_path: Path) -> ExtractionResult:
        # The Admin threshold from this lifecycle's own settings store, the
        # same one the Admin page reads and writes.
        return run_ai_extraction(
            pdf_path,
            reference=self._reference_data(),
            threshold=confidence_threshold(self.configuration_getter),
        )

    def _reference_data(self) -> ReferenceData | None:
        """Companies and suppliers (with aliases) for the extraction prompt."""
        try:
            companies = self.companies_store.list()
            suppliers = self.suppliers_store.list()
            routes = self.approval_matrix_store.list()
        except Exception:
            return None  # extraction still works, just without name hints
        by_company: dict[str, list[str]] = {}
        for route in routes:
            if route.company != ALL_COMPANIES:
                by_company.setdefault(route.company, []).append(route.supplier)
        return ReferenceData(
            companies=tuple((c.name, tuple(c.aliases)) for c in companies),
            suppliers=tuple((s.name, tuple(s.aliases)) for s in suppliers),
            company_suppliers=tuple(
                (company, tuple(names)) for company, names in by_company.items()
            ),
        )

    def _log_purchase_ledger(
        self, *, event_type: str, message: str, invoice_id: int | None = None
    ) -> None:
        self.activity_feed.add_event(
            event_type=event_type,
            target_role=ROLE_PURCHASE_LEDGER,
            message=message,
            invoice_id=invoice_id,
        )

    @contextmanager
    def _claimed(
        self,
        invoice: InvoiceRecord,
        claim_status: str = Status.PROCESSING_UPDATE,
        *,
        refusal: str | None = None,
    ) -> Iterator[Callable[..., InvoiceRecord]]:
        """Hold ``invoice`` in ``claim_status`` while a stage works on it.

        Only one caller can move an invoice out of its current status, so a
        second action on the same invoice (a double click, two people, the web
        app and the worker) fails cleanly instead of both running. Yields a
        ``save(**fields)`` that commits only while the claim is held. A save
        without ``status`` keeps the claim (an intermediate save); the last
        save must set the status. If anything fails before that, the invoice
        returns to its original status, so nothing is left in a status no
        queue shows. The original status is saved with the claim, so
        release_stuck_claims can do the same if the process dies."""
        original = invoice.status
        if self.invoice_store.update_fields_if_status(
            invoice.id,
            original,
            status=claim_status,
            claimed_from_status=original,
            claimed_at=datetime.now(timezone.utc).isoformat(),
        ) is None:
            current = self._require_invoice(invoice.id)
            raise InvoiceLifecycleError(
                f"{refusal or f'Invoice {invoice.id} changed while this action started'} "
                f"(status: {current.status})."
            )

        def save(**fields: object) -> InvoiceRecord:
            if "status" in fields:
                fields.update(_CLAIM_ENDED)
            record = self.invoice_store.update_fields_if_status(
                invoice.id, claim_status, **fields
            )
            if record is None:
                current = self._require_invoice(invoice.id)
                raise InvoiceLifecycleError(
                    f"Invoice {invoice.id} could not be saved "
                    f"(status: {current.status})."
                )
            return record

        try:
            yield save
        except BaseException:
            # A no-op once save() has run: the claim status is gone by then.
            self.invoice_store.update_fields_if_status(
                invoice.id, claim_status, status=original, **_CLAIM_ENDED
            )
            raise

    def release_stuck_claims(self, older_than_seconds: float) -> int:
        """Put back invoices whose action never finished (a crash, or the
        database out of reach when it ended). Only the status goes back: the
        action is not repeated, so Purchase Ledger is told to check. Returns
        how many were put back."""
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
        released = 0
        for invoice in self.invoice_store.list_all_with_status(
            list(PROCESSING_STATUSES)
        ):
            claimed_at = self._as_utc(invoice.claimed_at)
            original = invoice.claimed_from_status
            if original is None or claimed_at is None or claimed_at > cutoff:
                continue
            if self.invoice_store.update_fields_if_status(
                invoice.id, invoice.status, status=original, **_CLAIM_ENDED
            ) is None:
                continue  # finished meanwhile
            released += 1
            self._log_purchase_ledger(
                event_type="action_interrupted",
                message=(
                    f"An action on invoice {invoice.irj_number or invoice.original_filename} "
                    f"was interrupted before it finished, so it is back in {original}. "
                    "Check it and repeat the action."
                ),
                invoice_id=invoice.id,
            )
        return released

    def _transition(
        self,
        invoice: InvoiceRecord,
        status: str,
        *,
        folder: str | None = None,
        filename: str | None = None,
        move_pdf: bool = True,
        **fields: object,
    ) -> InvoiceRecord:
        """Move ``invoice`` to ``status``: claim it, file its PDF (in
        ``folder``, by default the status's own folder, if it has one), then
        save ``status`` and ``fields``. See _claimed for what happens on
        failure."""
        with self._claimed(invoice) as save:
            if move_pdf:
                destination = folder or self._folder_for_status(invoice, status)
                if destination is not None:
                    self._move_pdf_in_sharepoint(
                        invoice, destination, filename or self._filed_filename(invoice)
                    )
            return save(status=status, **fields)

    def _reject(
        self, invoice: InvoiceRecord, reason: str, *, message: str, **fields: object
    ) -> InvoiceRecord:
        """File ``invoice`` as Rejected for ``reason``, log ``message`` for
        Purchase Ledger and email them."""
        record = self._transition(
            invoice,
            Status.REJECTED,
            folder=REJECTED_INVOICES_FOLDER,
            filename=self._filed_filename(invoice),
            rejection_reason=reason,
            **fields,
        )
        self._log_purchase_ledger(
            event_type="rejected", message=message, invoice_id=invoice.id
        )
        self._notify_purchase_ledger_rejection(record)
        return record

    @staticmethod
    def _as_utc(value: str | datetime | None) -> datetime | None:
        if not value:
            return None
        parsed = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(value.replace("Z", "+00:00"))
        )
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)

    def _require_invoice(self, invoice_id: int) -> InvoiceRecord:
        invoice = self.invoice_store.get(invoice_id)
        if invoice is None:
            raise InvoiceLifecycleError(f"Invoice {invoice_id} was not found.")
        return invoice

    def _move_to_flagged(self, invoice: InvoiceRecord) -> None:
        destination = FLAGGED_INVOICES_FOLDER
        if self.sharepoint_client is not None:
            destination = getattr(
                getattr(self.sharepoint_client, "settings", None),
                "flagged_folder",
                destination,
            )
        self._move_pdf_in_sharepoint(
            invoice,
            destination,
            self._filed_filename(invoice),
        )

    def _folder_for_status(
        self, invoice: InvoiceRecord, status: str
    ) -> str | None:
        if status == Status.AWAITING_EXTRACTION:
            if self.sharepoint_client is None:
                return None
            return self.sharepoint_client.settings.incoming_folder
        if status == Status.PO_QUERY:
            return ON_HOLD_QUERIES_FOLDER
        structure = self._company_folders(invoice)
        # A PO invoice is filed in PO Match from registration until it is matched.
        if invoice.invoice_type == "po" and status in REGISTRATION_STATUSES:
            return structure.po_match
        if status == Status.AWAITING_SAGE_REGISTRATION:
            return structure.nominal_invoices
        folder = STATUS_FOLDERS.get(status)
        return getattr(structure, folder) if folder else None

    def _is_po_supplier(self, company: str, supplier: str) -> bool:
        route = self.approval_matrix_store.find(company, supplier)
        return route is not None and route.is_po_supplier

    def _is_paid_in_advance(self, company: str, supplier: str) -> bool:
        route = self.approval_matrix_store.find(company, supplier)
        return route is not None and route.is_paid_in_advance

    def _missing_po_number(
        self, company: str | None, supplier: str | None, po_number: str | None
    ) -> str | None:
        """Why this invoice cannot go on without a PO number: a PO supplier has
        no approver, so without one nothing could approve it. None if it can."""
        if not company or not supplier or (po_number or "").strip():
            return None
        if not self._is_po_supplier(company, supplier):
            return None
        return (
            f"{supplier} is a PO supplier of {company}, so the invoice needs its PO "
            "number. Enter it, or set an approver for this supplier in Admin."
        )

    def _po_registration(self, company: str) -> str:
        """Where this company registers PO invoices: 'dynamics' or 'card_manager'."""
        default = default_po_registration(company)
        if self.configuration_getter is None:
            return default
        value = self.configuration_getter(po_registration_setting_key(company), default)
        return value if value in PO_REGISTRATION_STATUSES else default

    def _registration_status(self, company: str, po_number: str | None) -> str:
        """The registration section for an invoice: Sage without a PO,
        otherwise the company's PO registration system."""
        if not (po_number or "").strip():
            return Status.AWAITING_SAGE_REGISTRATION
        return PO_REGISTRATION_STATUSES[self._po_registration(company)]

    def _move_pdf_in_sharepoint(
        self,
        invoice: InvoiceRecord,
        destination_folder: str,
        destination_filename: str,
    ) -> None:
        if self.sharepoint_client is None:
            self._log_purchase_ledger(
                event_type="sharepoint_pending",
                message=(
                    "SharePoint is not configured; the PDF was routed but not "
                    "moved. Set SHAREPOINT_SITE_ID / SHAREPOINT_DRIVE_ID to "
                    "enable filing."
                ),
                invoice_id=invoice.id,
            )
            return
        try:
            item_id = invoice.sharepoint_item_id
            if not item_id:
                item_id = self._upload_to_incoming(invoice)
            item = self.sharepoint_client.move_to_folder(
                item_id,
                destination_folder,
                destination_filename,
            )
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id:
                raise SharePointError(
                    "SharePoint did not return an item ID after moving the invoice."
                )
            self.invoice_store.update_fields(
                invoice.id,
                sharepoint_item_id=item_id,
                sharepoint_web_url=self.sharepoint_client.get_item_web_url(item),
            )
        except SharePointError as error:
            self._log_purchase_ledger(
                event_type="sharepoint_error",
                message=f"SharePoint move failed for invoice {invoice.id}: {error}",
                invoice_id=invoice.id,
            )
            raise InvoiceLifecycleError(
                f"SharePoint filing failed: {error}"
            ) from error

    def _upload_to_incoming(self, invoice: InvoiceRecord) -> str:
        """Upload a PDF that has no DriveItem yet and record the item at once,
        so a failed move cannot leave an unregistered copy in Incoming."""
        assert self.sharepoint_client is not None
        item = self.sharepoint_client.upload_to_incoming(
            invoice.original_filename, Path(invoice.stored_path).read_bytes()
        )
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise SharePointError(
                "SharePoint did not return a valid item ID after upload."
            )
        self.invoice_store.update_fields(
            invoice.id,
            sharepoint_item_id=item_id,
            sharepoint_web_url=self.sharepoint_client.get_item_web_url(item),
        )
        return item_id

    def _company_folders(self, invoice: InvoiceRecord) -> CompanyFolderStructure:
        if not invoice.company:
            raise InvoiceLifecycleError(
                f"Invoice {invoice.id} has no company folder configuration."
            )
        company = self.companies_store.get(invoice.company)
        if company is None:
            raise InvoiceLifecycleError(
                f"Company '{invoice.company}' is not configured."
            )
        return CompanyFolderStructure.from_root(company.sharepoint_root_folder)

    @staticmethod
    def _filed_filename(invoice: InvoiceRecord) -> str:
        """The PDF's name in SharePoint: IRJ-prefixed once it has one, else
        prefixed with the invoice id, so two suppliers' "Invoice.pdf" cannot
        collide in the same folder."""
        if invoice.irj_number:
            return prefixed_invoice_filename(
                invoice.irj_number, invoice.original_filename
            )
        prefix = f"invoice-{invoice.id}_"
        original_filename = clean_invoice_filename(invoice.original_filename)
        return (
            original_filename
            if original_filename.startswith(prefix)
            else f"{prefix}{original_filename}"
        )
