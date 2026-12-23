"""Stage 2: Purchase Ledger confirmation, registration (which gives the IRJ number) and PO matching."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json

from app.activity_feed import ROLE_APPROVER_1, ROLE_PURCHASING
from app.company_folders import REJECTED_INVOICES_FOLDER
from app.duplicates import duplicate_reference, find_possible_duplicate
from app.invoices import InvoiceRecord
from app.invoice_number_validation import invoice_number_warnings
from app.workflow import (
    ConfirmedInvoice,
    RoutingValidationError,
    route_confirmed_invoice,
)
from app.statuses import REGISTRATION_STATUSES, Status
from app.lifecycle.common import (
    PO_REGISTRATION_STATUSES,
    REGISTRATION_SYSTEM_NAMES,
    InvoiceLifecycleError,
    _append_history_entry,
    _is_unique_violation,
    approval_timers,
    default_irj_mode,
    irj_mode_setting_key,
    purchase_ledger_email,
)
from app.lifecycle.base import LifecycleBase
from app.irj import is_irj_number


class ConfirmationStage(LifecycleBase):
    def confirm_and_route(
        self,
        invoice_id: int,
        *,
        company: str,
        supplier: str,
        supplier_invoice_number: str | None,
        purchase_order_number: str | None,
        invoice_date: str | None,
        invoice_value: float | None,
        currency: str | None,
        net_value: float | None = None,
        override_duplicate: bool = False,
        recorded_by: str = "Purchase Ledger",
        correction_reason: str | None = None,
    ) -> InvoiceRecord:
        invoice = self._require_invoice(invoice_id)
        # Confirming routes the invoice from the start again; doing that to
        # one already in approval or payment (stale tab, double submit) would
        # rewind it and move its PDF.
        if invoice.status not in (Status.NEEDS_REVIEW, Status.AWAITING_EXTRACTION):
            raise InvoiceLifecycleError(
                f"Invoice {invoice_id} is not awaiting confirmation "
                f"(status: {invoice.status})."
            )
        return self._route_with_fields(
            invoice,
            company=company,
            supplier=supplier,
            supplier_invoice_number=supplier_invoice_number,
            purchase_order_number=purchase_order_number,
            invoice_date=invoice_date,
            invoice_value=invoice_value,
            currency=currency,
            net_value=net_value,
            override_duplicate=override_duplicate,
            recorded_by=recorded_by,
            correction_reason=correction_reason,
        )

    def edit_invoice_details(
        self,
        invoice_id: int,
        *,
        company: str,
        supplier: str,
        supplier_invoice_number: str | None,
        purchase_order_number: str | None,
        invoice_date: str | None,
        invoice_value: float | None,
        currency: str | None,
        net_value: float | None = None,
        recorded_by: str,
    ) -> InvoiceRecord:
        """Correct an invoice waiting in Sage, Dynamics or Card Manager
        registration.

        A change that moves it to another registration section (adding or
        removing the PO, or a company that registers PO invoices elsewhere),
        or a change of company, routes it again exactly as confirmation does;
        any other correction is saved where it is. A correction that would
        make it a duplicate is refused."""
        invoice = self._require_invoice(invoice_id)
        if invoice.status not in REGISTRATION_STATUSES:
            raise InvoiceLifecycleError(
                "Only an invoice waiting for registration can be edited here "
                f"(status: {invoice.status})."
            )
        company_profile = self.companies_store.get(company)
        if company_profile is None:
            raise InvoiceLifecycleError(f"'{company}' is not a recognised company.")
        supplier_profile = self.suppliers_store.get(supplier)
        if supplier_profile is not None:
            supplier = supplier_profile.name
        number_warnings = invoice_number_warnings(
            supplier_invoice_number,
            supplier=supplier,
            pattern=(
                supplier_profile.invoice_number_pattern
                if supplier_profile is not None
                else None
            ),
        )
        if number_warnings:
            raise InvoiceLifecycleError(" ".join(number_warnings))
        duplicate = find_possible_duplicate(
            self.invoice_store,
            exclude_invoice_id=invoice_id,
            company=company_profile.name,
            supplier=supplier,
            supplier_invoice_number=supplier_invoice_number,
        )
        if duplicate is not None:
            raise InvoiceLifecycleError(
                "These details make it a duplicate of "
                f"{duplicate_reference(duplicate.invoice_id, duplicate.irj_number)} "
                f"(matched on {duplicate.match_basis})."
            )

        fields: dict[str, object] = {
            "company": company_profile.name,
            "supplier": supplier,
            "supplier_invoice_number": supplier_invoice_number,
            "po_number": (purchase_order_number or "").strip() or None,
            "invoice_date": invoice_date,
            "invoice_value": invoice_value,
            "net_value": net_value,
            "currency": currency,
        }
        changes = [
            f"{name.replace('_', ' ')} {getattr(invoice, name) or '(blank)'} -> "
            f"{value or '(blank)'}"
            for name, value in fields.items()
            if getattr(invoice, name) != value
        ]
        if not changes:
            return invoice
        reroute = (
            self._registration_status(company_profile.name, fields["po_number"])
            != invoice.status
            or company_profile.name.casefold() != (invoice.company or "").casefold()
        )
        if reroute:
            record = self._route_with_fields(
                invoice,
                company=company_profile.name,
                supplier=supplier,
                supplier_invoice_number=supplier_invoice_number,
                purchase_order_number=fields["po_number"],
                invoice_date=invoice_date,
                invoice_value=invoice_value,
                currency=currency,
                net_value=net_value,
                override_duplicate=True,  # checked above
                recorded_by=recorded_by,
                correction_reason=f"{recorded_by} edited the invoice details.",
            )
        else:
            with self._claimed(invoice) as save:
                record = save(status=invoice.status, **fields)
        self._log_purchase_ledger(
            event_type="invoice_details_edited",
            message=(
                f"{recorded_by} edited invoice "
                f"{record.irj_number or record.original_filename}: "
                f"{'; '.join(changes)}. It is in {record.status}."
            ),
            invoice_id=invoice_id,
        )
        return record

    def _route_with_fields(
        self,
        invoice: InvoiceRecord,
        *,
        company: str,
        supplier: str,
        supplier_invoice_number: str | None,
        purchase_order_number: str | None,
        invoice_date: str | None,
        invoice_value: float | None,
        currency: str | None,
        net_value: float | None = None,
        override_duplicate: bool,
        recorded_by: str,
        correction_reason: str | None,
    ) -> InvoiceRecord:
        invoice_id = invoice.id
        if invoice.document_type != "invoice":
            raise InvoiceLifecycleError(
                "A supplier statement cannot enter the invoice workflow. "
                "File it to its company statement folder or mark it as an invoice."
            )
        company_profile = self.companies_store.get(company)
        if company_profile is None:
            raise InvoiceLifecycleError(
                f"'{company}' is not a recognised company. Add it to app/companies.py "
                "(or the production Companies SharePoint List) first."
            )
        supplier_profile = self.suppliers_store.get(supplier)
        company = company_profile.name
        if supplier_profile is not None:
            supplier = supplier_profile.name
        submitted_fields = {
            "company": company,
            "supplier": supplier,
            "supplier_invoice_number": supplier_invoice_number,
            "po_number": purchase_order_number or None,
            "invoice_date": invoice_date,
            "invoice_value": invoice_value,
            "net_value": net_value,
            "currency": currency,
        }
        original_fields: dict[str, object] = {}
        if invoice.extracted_fields_json:
            try:
                parsed = json.loads(invoice.extracted_fields_json)
                if isinstance(parsed, dict):
                    original_fields = parsed
            except json.JSONDecodeError:
                original_fields = {}
        corrected_fields = {
            key: {"original": original_fields.get(key), "corrected": value}
            for key, value in submitted_fields.items()
            if original_fields and original_fields.get(key) != value
        }
        review_metadata: dict[str, object] = {
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
            "reviewed_by": recorded_by,
            "corrected_fields_json": (
                json.dumps(corrected_fields, sort_keys=True, separators=(",", ":"))
                if corrected_fields
                else None
            ),
            "correction_reason": (
                correction_reason.strip()
                if correction_reason and correction_reason.strip()
                else "Purchase Ledger corrected extracted invoice fields."
                if corrected_fields
                else None
            ),
        }
        number_warnings = invoice_number_warnings(
            supplier_invoice_number,
            supplier=supplier,
            pattern=(
                supplier_profile.invoice_number_pattern
                if supplier_profile is not None
                else None
            ),
        )
        if number_warnings:
            raise InvoiceLifecycleError(" ".join(number_warnings))
        missing_po_number = self._missing_po_number(
            company, supplier, purchase_order_number
        )
        if missing_po_number:
            raise InvoiceLifecycleError(missing_po_number)

        # Claim the invoice, so a double submit (or a manual confirm racing
        # auto-confirm) cannot route it twice.
        with self._claimed(
            invoice,
            Status.PROCESSING_CONFIRMATION,
            refusal=f"Invoice {invoice_id} is not awaiting confirmation",
        ) as save_claimed:
            # Duplicate detection on
            # Company + Supplier + Supplier Invoice Number. A possible duplicate
            # is NEVER silently dropped or auto-merged -- it is flagged for
            # Purchase Ledger, who can then set override_duplicate=True (via the
            # "This is not a duplicate" action) once they have manually
            # confirmed it is a genuinely separate invoice.
            if not override_duplicate:
                duplicate = find_possible_duplicate(
                    self.invoice_store,
                    exclude_invoice_id=invoice_id,
                    company=company,
                    supplier=supplier,
                    supplier_invoice_number=supplier_invoice_number,
                )
                if duplicate is not None:
                    reference = duplicate_reference(
                        duplicate.invoice_id, duplicate.irj_number
                    )
                    self._move_to_flagged(invoice)
                    record = save_claimed(
                        **submitted_fields,
                        status=Status.NEEDS_REVIEW,
                        review_return_status=None,
                        duplicate_of_invoice_id=duplicate.invoice_id,
                        review_reason=(
                            f"It's a duplicate of {reference} "
                            f"(status {duplicate.status}), matched on "
                            f"{duplicate.match_basis}. Purchase Ledger must "
                            "confirm this is a genuinely separate invoice before it "
                            "can be routed."
                        ),
                        routing_explanation=(
                            "Routing paused because the company, supplier and invoice "
                            "number match an existing invoice."
                        ),
                        **review_metadata,
                    )
                    self._log_purchase_ledger(
                        event_type="possible_duplicate",
                        message=(
                            f"Invoice {invoice.original_filename} looks like a possible "
                            f"duplicate of {reference} "
                            f"(matched on {duplicate.match_basis})."
                        ),
                        invoice_id=invoice_id,
                    )
                    return record

            # The IRJ number is given at registration. An invoice routed again
            # keeps the one it has, unless it moved to another company.
            irj_number = (
                invoice.irj_number
                if self._irj_belongs_to_company(invoice, company_profile.name)
                else None
            )
            try:
                decision = route_confirmed_invoice(
                    ConfirmedInvoice(
                        invoice_id=str(invoice_id),
                        company=company,
                        company_folder=company_profile.company_folder,
                        original_filename=invoice.original_filename,
                        irj_number=irj_number,
                        defer_irj=irj_number is None,
                        purchase_order_number=purchase_order_number,
                        po_matching_folder=company_profile.po_matching_folder,
                        purchase_ledger_recipient=purchase_ledger_email(),
                        po_registration_status=PO_REGISTRATION_STATUSES[
                            self._po_registration(company)
                        ],
                    )
                )
            except RoutingValidationError as error:
                raise InvoiceLifecycleError(str(error)) from error

            self._move_pdf_in_sharepoint(
                invoice,
                decision.destination_folder,
                self._filed_filename(replace(invoice, irj_number=irj_number)),
            )

            base_fields: dict[str, object] = {
                **submitted_fields,
                "irj_number": irj_number,
                "duplicate_of_invoice_id": None,
                "review_return_status": None,
                **review_metadata,
            }
            if invoice.sage_registered_at and irj_number != invoice.irj_number:
                # Re-confirmed under another company: the registration was
                # under the old IRJ, so it must be registered again.
                base_fields.update(sage_registered_at=None, sage_registered_by=None)

            if decision.route == "purchase_order":
                system = REGISTRATION_SYSTEM_NAMES[decision.status]
                record = save_claimed(
                    **base_fields,
                    invoice_type="po",
                    status=decision.status,
                    review_reason=None,
                    routing_explanation=(
                        f"PO number {purchase_order_number} was confirmed by "
                        f"{recorded_by}; routed to {system} Registration, then PO "
                        "Matching."
                    ),
                )
                self._log_purchase_ledger(
                    event_type="registration_pending",
                    message=(
                        f"Invoice {irj_number or invoice.original_filename} ({supplier}) "
                        f"is awaiting {system} registration (PO {purchase_order_number})."
                    ),
                    invoice_id=invoice_id,
                )
                return record

            record = save_claimed(
                **base_fields,
                invoice_type="nominal",
                status=Status.AWAITING_SAGE_REGISTRATION,
                review_reason=None,
                routing_explanation=(
                    f"No PO number was confirmed by {recorded_by}; routed as a "
                    "nominal invoice to Sage Registration."
                ),
            )
            self._log_purchase_ledger(
                event_type="sage_registration_pending",
                message=(
                    f"Invoice {irj_number or invoice.original_filename} ({supplier}) "
                    "is awaiting Sage registration."
                ),
                invoice_id=invoice_id,
            )
            return record

    def record_po_match(
        self,
        invoice_id: int,
        *,
        matched: bool,
        notes: str | None,
        query_category: str | None = None,
        purchasing_contact: str | None = None,
        recorded_by: str = "Purchase Ledger",
    ) -> InvoiceRecord:
        """PO matching is a PO invoice's approval. Matched, it is paid by its
        supplier's payment method; a query holds it and is emailed to
        ``purchasing_contact``, the person who can answer it."""
        invoice = self._require_invoice(invoice_id)
        if invoice.status not in (Status.AWAITING_PO_MATCHING, Status.PO_QUERY):
            raise InvoiceLifecycleError(
                f"Invoice {invoice_id} is not awaiting PO matching (status: {invoice.status})."
            )
        if matched:
            po_history = invoice.po_query_notes
            if po_history:
                po_history = _append_history_entry(
                    po_history,
                    f"{recorded_by} resolved PO query / matched",
                    notes or "Matched without additional resolution notes.",
                )
            if invoice.sage_registered_at is None:
                # An older record from the PO matching step that came before
                # registration: it is registered next. A queried invoice goes
                # back to the PO matching folder; a matched one is already there.
                registration = self._registration_status(
                    str(invoice.company or ""), invoice.po_number
                )
                record = self._transition(
                    invoice,
                    registration,
                    folder=self._company_folders(invoice).po_match,
                    move_pdf=invoice.status == Status.PO_QUERY,
                    po_query_notes=po_history or notes,
                    po_query_category=None,
                    po_query_contact=None,
                )
                self._log_purchase_ledger(
                    event_type="registration_pending",
                    message=(
                        f"Invoice {invoice.irj_number or invoice.original_filename} "
                        "matched against its PO and is awaiting "
                        f"{REGISTRATION_SYSTEM_NAMES[registration]} registration."
                    ),
                    invoice_id=invoice_id,
                )
                return record
            if self._is_paid_in_advance(
                str(invoice.company or ""), str(invoice.supplier or "")
            ):
                # Already paid before the invoice came in, so it skips the
                # payment sections and waits for bank reconciliation.
                record = self._transition(
                    invoice,
                    Status.PAID,
                    payment_method="Paid in advance",
                    po_query_notes=po_history or notes,
                    po_query_category=None,
                    po_query_contact=None,
                )
                self._log_purchase_ledger(
                    event_type="paid",
                    message=(
                        f"Invoice {invoice.irj_number} matched against PO "
                        f"{invoice.po_number} by {recorded_by}; it was paid in "
                        "advance and is awaiting bank reconciliation."
                    ),
                    invoice_id=invoice_id,
                )
                return record
            record = self._transition(
                invoice,
                Status.APPROVED,
                po_query_notes=po_history or notes,
                po_query_category=None,
                po_query_contact=None,
            )
            self._log_purchase_ledger(
                event_type="approved",
                message=(
                    f"Invoice {invoice.irj_number} matched against PO "
                    f"{invoice.po_number} by {recorded_by} and approved for payment."
                ),
                invoice_id=invoice_id,
            )
            return self._route_after_approval(record.id)

        query = (notes or "").strip()
        recipient = (purchasing_contact or "").strip()
        if not query:
            raise InvoiceLifecycleError("Describe the query.")
        if "@" not in recipient or any(character.isspace() for character in recipient):
            raise InvoiceLifecycleError("Enter the email address to send the query to.")
        # A query puts the invoice and its PDF on hold (the central On Hold -
        # Queries folder) until it is matched, which approves it for payment,
        # or rejected.
        query_details = f"{query}\nSent to: {recipient}"
        if query_category:
            query_details = f"{query_details} · Category: {query_category}"
        record = self._transition(
            invoice,
            Status.PO_QUERY,
            move_pdf=invoice.status != Status.PO_QUERY,  # already on hold
            po_query_notes=_append_history_entry(
                invoice.po_query_notes,
                f"{recorded_by} recorded PO query",
                query_details,
            ),
            po_query_category=query_category,
            po_query_contact=recipient,
        )
        amount = (
            f"{invoice.currency or ''} {invoice.invoice_value:,.2f}".strip()
            if invoice.invoice_value is not None
            else "Not given"
        )
        reference = invoice.irj_number or invoice.original_filename
        self._send_stage_email(
            invoice_id,
            # Each query is its own email.
            f"po_query_{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}",
            recipient=recipient,
            subject=(
                f"Query on invoice {reference} from "
                f"{invoice.supplier or 'unknown supplier'} (PO {invoice.po_number})"
            ),
            body=(
                f"{recorded_by} in Purchase Ledger has a query on this invoice "
                "before it can be paid.\n\n"
                f"Invoice: {reference} ({invoice.original_filename})\n"
                f"Supplier: {invoice.supplier or 'Unknown'}\n"
                f"PO: {invoice.po_number or 'Not given'}\n"
                f"Amount: {amount}\n\n"
                f"Query: {query}\n"
                + (f"Category: {query_category}\n" if query_category else "")
                + "\nPlease reply to this email with your answer. The invoice is "
                "on hold until the query is resolved."
            ),
        )
        self.activity_feed.add_event(
            event_type="po_query",
            target_role=ROLE_PURCHASING,
            message=(
                f"Invoice {reference}: PO matching query"
                f"{f' ({query_category})' if query_category else ''} sent to "
                f"{recipient} — {query}."
            ),
            invoice_id=invoice_id,
        )
        return record

    def register_in_sage(
        self,
        invoice_id: int,
        *,
        irj_number: str | None = None,
        recorded_by: str,
    ) -> InvoiceRecord:
        """Record the invoice's registration in Sage (nominal), Dynamics or
        Card Manager (PO), which is when it gets its IRJ number: the one typed
        by Purchase Ledger or, for a company with automatic numbering, the
        next in its sequence. A nominal invoice then goes to its approvers; a PO
        invoice to PO Matching, which is its approval. The sage_registered_*
        fields record the registration whichever system it was."""
        invoice = self._require_invoice(invoice_id)
        retrying_missing_route = (
            invoice.status == Status.NEEDS_REVIEW
            and invoice.sage_registered_at is not None
            and not invoice.approver1_email
            # A possible duplicate waits for "This is not a duplicate".
            and invoice.duplicate_of_invoice_id is None
        )
        if invoice.status not in REGISTRATION_STATUSES and not retrying_missing_route:
            raise InvoiceLifecycleError(
                f"Invoice {invoice_id} is not awaiting registration "
                f"(status: {invoice.status})."
            )
        normalized_irj = (irj_number or "").strip() or (invoice.irj_number or "")
        allocate = not normalized_irj and not self._uses_manual_irj(str(invoice.company))
        if not allocate and not is_irj_number(normalized_irj):
            raise InvoiceLifecycleError(
                "The IRJ number must contain exactly six digits."
            )
        if retrying_missing_route and normalized_irj != (invoice.irj_number or ""):
            raise InvoiceLifecycleError(
                f"The IRJ number cannot be changed on retry; invoice {invoice_id} "
                f"was registered as IRJ {invoice.irj_number}."
            )
        existing = (
            None
            if allocate
            else self.invoice_store.get_by_irj_number(
                normalized_irj, str(invoice.company)
            )
        )
        if existing is not None and existing.id != invoice_id:
            raise InvoiceLifecycleError(
                f"IRJ number {normalized_irj} is already assigned to invoice "
                f"{existing.id}."
            )

        now = datetime.now(timezone.utc).isoformat()
        if not retrying_missing_route:
            # Claimed, so a double click cannot allocate two numbers. The number
            # is saved before the invoice moves on: if filing its PDF then
            # fails, a retry reuses it and the sequence has no gap.
            with self._claimed(invoice) as save:
                if allocate:
                    # Read again: an earlier click may have just been given one.
                    normalized_irj = self._require_invoice(
                        invoice_id
                    ).irj_number or self._allocate_irj(str(invoice.company))
                try:
                    invoice = save(
                        status=invoice.status,
                        irj_number=normalized_irj,
                        sage_registered_at=now,
                        sage_reference=None,
                        sage_registered_by=recorded_by,
                    )
                except Exception as error:
                    # Two requests can pass the check above together; the unique
                    # (company, IRJ) index then rejects the second. Report that as
                    # a normal lifecycle error, not an unhandled database error.
                    if _is_unique_violation(error):
                        raise InvoiceLifecycleError(
                            f"IRJ number {normalized_irj} is already assigned to "
                            "another invoice."
                        ) from error
                    raise

        if invoice.invoice_type == "po":
            # Already in PO Match; filing it again adds the IRJ number to its name.
            record = self._transition(
                invoice, Status.AWAITING_PO_MATCHING, review_reason=None
            )
            self._log_purchase_ledger(
                event_type="po_awaiting_match",
                message=(
                    f"Invoice {invoice.irj_number} ({invoice.supplier}) is registered "
                    f"and awaiting PO matching against PO {invoice.po_number}."
                ),
                invoice_id=invoice_id,
            )
            return record

        entry = self.approval_matrix_store.find(str(invoice.company), str(invoice.supplier))
        missing_route_detail = None
        if entry is None:
            missing_route_detail = (
                f"No approval matrix entry found for supplier '{invoice.supplier}' "
                f"under '{invoice.company}'."
            )
        else:
            missing_recipients = [
                f"Approver 1 ({entry.approver1.name})"
                if not entry.approver1.email.strip()
                else None,
                (
                    f"Approver 2 ({entry.approver2.name})"
                    if entry.approver2 is not None
                    and not entry.approver2.email.strip()
                    else None
                ),
            ]
            missing_recipients = [
                recipient for recipient in missing_recipients if recipient
            ]
            if missing_recipients:
                missing_route_detail = (
                    "The approval route is missing an email address for "
                    f"{', '.join(missing_recipients)}."
                )
        if missing_route_detail is not None:
            with self._claimed(invoice) as save:
                self._move_to_flagged(invoice)
                record = save(
                    status=Status.NEEDS_REVIEW,
                    review_return_status=None,
                    review_reason=f"{missing_route_detail} Configure the route, then retry.",
                )
            self._log_purchase_ledger(
                event_type="needs_review",
                message=(
                    f"Invoice {invoice.irj_number}: {missing_route_detail} "
                    "Purchase Ledger must update the approval matrix."
                ),
                invoice_id=invoice_id,
            )
            return record

        record = self._transition(
            invoice,
            Status.AWAITING_APPROVAL_1,
            approver1_name=entry.approver1.name,
            approver1_email=entry.approver1.email,
            approver2_name=entry.approver2.name if entry.approver2 else None,
            approver2_email=entry.approver2.email if entry.approver2 else None,
            review_reason=None,
            **approval_timers(now),
        )
        self._send_stage_email(
            invoice_id,
            "approval_1",
            recipient=entry.approver1.email,
            subject=(
                f"New invoice ({invoice.original_filename}) is waiting for approval"
            ),
            body=self._approval_email_body(record, 1, reminder=False),
        )
        self.activity_feed.add_event(
            event_type="approval_pending",
            target_role=ROLE_APPROVER_1,
            message=(
                f"Invoice {invoice.irj_number} ({invoice.supplier}) is awaiting "
                "Approver 1 approval."
            ),
            invoice_id=invoice_id,
        )
        return record

    def _allocate_irj(self, company: str) -> str:
        """The next number in the company's sequence that no invoice holds.
        Purchase Ledger can register an invoice under a number of their own,
        which the sequence does not know about, so such numbers are skipped."""
        while True:
            irj_number = self.irj_generator.generate(company)
            if self.invoice_store.get_by_irj_number(irj_number, company) is None:
                return irj_number

    def _irj_belongs_to_company(
        self, invoice: InvoiceRecord, company_name: str
    ) -> bool:
        """True when the invoice's existing IRJ came from this company's sequence.

        IRJ numbers are allocated per company, so a number issued for one company
        must not be reused if the invoice is re-confirmed under another.
        """
        if not invoice.irj_number:
            return False
        if not invoice.company:
            return True
        existing = self.companies_store.get(invoice.company)
        existing_name = existing.name if existing is not None else invoice.company
        return existing_name.strip().casefold() == company_name.strip().casefold()

    def _uses_manual_irj(self, company: str) -> bool:
        default = default_irj_mode(company)
        if self.configuration_getter is None:
            return default == "manual"
        mode = self.configuration_getter(irj_mode_setting_key(company), default)
        return str(mode).strip().casefold() == "manual"

    def reject_invoice(
        self, invoice_id: int, *, reason: str, recorded_by: str
    ) -> InvoiceRecord:
        invoice = self._require_invoice(invoice_id)
        if invoice.status not in (
            Status.AWAITING_PO_MATCHING,
            Status.PO_QUERY,
            *REGISTRATION_STATUSES,
        ):
            raise InvoiceLifecycleError(
                f"Invoice {invoice_id} cannot be rejected from status {invoice.status}."
            )
        if not reason.strip():
            raise InvoiceLifecycleError("A rejection reason is required.")
        return self._reject(
            invoice,
            reason.strip(),
            message=(
                f"Invoice {invoice.irj_number or invoice.original_filename} "
                f"rejected by {recorded_by}: {reason.strip()}"
            ),
        )

    def cancel_confirmed_duplicate(
        self, invoice_id: int, *, recorded_by: str
    ) -> InvoiceRecord:
        invoice = self._require_invoice(invoice_id)
        if (
            invoice.status != Status.NEEDS_REVIEW
            or invoice.duplicate_of_invoice_id is None
            or invoice.sage_registered_at is not None
        ):
            raise InvoiceLifecycleError(
                "Only an invoice flagged as a possible duplicate can be cancelled "
                "as a confirmed duplicate before Sage registration."
            )
        now = datetime.now(timezone.utc).isoformat()
        original = self.invoice_store.get(invoice.duplicate_of_invoice_id)
        reference = duplicate_reference(
            invoice.duplicate_of_invoice_id,
            original.irj_number if original is not None else None,
        )
        reason = f"Confirmed duplicate of {reference}."
        record = self._transition(
            invoice,
            Status.CANCELLED_DUPLICATE,
            folder=REJECTED_INVOICES_FOLDER,
            filename=self._filed_filename(invoice),
            cancelled_at=now,
            cancelled_by=recorded_by,
            cancellation_reason=reason,
        )
        self._log_purchase_ledger(
            event_type="duplicate_cancelled",
            message=f"Invoice {invoice.id} cancelled: {reason}",
            invoice_id=invoice_id,
        )
        return record
