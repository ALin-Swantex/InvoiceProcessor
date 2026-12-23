"""Request models and role groupings shared by the API routers."""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.activity_feed import ROLE_PURCHASE_LEDGER
from app.auth import ROLE_ADMIN, ROLE_APPROVER_1, ROLE_APPROVER_2


# ---------------------------------------------------------------------------
# Role access map. Every state-changing endpoint and every admin
# configuration endpoint is restricted to the role(s) that should be able to
# perform that action; approvers only see the invoices assigned to them. The
# frontend nav then only surfaces the sections/actions relevant to the
# signed-in role.
# ---------------------------------------------------------------------------
ROLES_PURCHASE_LEDGER_ADMIN = (ROLE_PURCHASE_LEDGER, ROLE_ADMIN)
ROLES_APPROVERS_ADMIN = (ROLE_APPROVER_1, ROLE_APPROVER_2, ROLE_ADMIN)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class ConfirmationRequest(BaseModel):
    """Raw routing calculator request. Kept for direct testing of
    app.workflow.route_confirmed_invoice without any persistence or
    SharePoint side effects."""

    invoice_id: str
    company: str
    company_folder: str
    original_filename: str
    irj_number: str
    purchase_order_number: str | None = None
    po_matching_folder: str | None = None
    purchase_ledger_recipient: str | None = None


class InvoiceDetailsRequest(BaseModel):
    """An invoice's details as Purchase Ledger corrects them."""

    company: str
    supplier: str
    supplier_invoice_number: str | None = None
    purchase_order_number: str | None = None
    invoice_date: str | None = None
    # JSON like 1e999 parses as infinity; once saved it breaks every invoice
    # list response, so only finite numbers are accepted.
    invoice_value: float | None = Field(None, allow_inf_nan=False)
    currency: str | None = "GBP"
    # The total before VAT; invoice_value includes VAT.
    net_value: float | None = Field(None, allow_inf_nan=False)


class InvoiceConfirmRequest(InvoiceDetailsRequest):
    """Purchase Ledger's confirmation of AI-extracted (or manually entered)
    invoice fields. Triggers PO/nominal routing to registration and
    SharePoint filing."""

    override_duplicate: bool = False
    correction_reason: str | None = None


class ApprovalDecisionRequest(BaseModel):
    level: int
    decision: str
    comments: str | None = None


class PoMatchRequest(BaseModel):
    matched: bool
    notes: str | None = None
    query_category: str | None = None
    purchasing_contact: str | None = None


class FlagReviewRequest(BaseModel):
    reason: str


class ReviewDecisionRequest(BaseModel):
    accepted: bool
    reason: str | None = None


class StatementFileRequest(BaseModel):
    company: str


class PaymentRequest(BaseModel):
    payment_date: str
    supplier_account_number: str | None = None
    payment_reference: str


class ReconciliationRequest(BaseModel):
    reconciliation_date: str
    notes: str | None = None


class ResumeApprovalRequest(BaseModel):
    resolution_notes: str | None = None


class SageRegistrationRequest(BaseModel):
    # Left out, a company with automatic numbering gets its next IRJ number.
    irj_number: str | None = None


class PaymentRouteRequest(BaseModel):
    route: str


class ContraMarkOffRequest(BaseModel):
    contra_date: str
    notes: str | None = None


class RejectInvoiceRequest(BaseModel):
    reason: str


class ForeignAllocationRequest(BaseModel):
    allocation_date: str
    allocation_reference: str


class LoginRequest(BaseModel):
    username: str
    password: str


class CompanyRequest(BaseModel):
    name: str
    sharepoint_root_folder: str | None = None
    company_folder: str | None = None
    po_matching_folder: str | None = None
    aliases: list[str] | None = None
    vat_number: str | None = None
    address: str | None = None


class CompanyUpdateRequest(BaseModel):
    sharepoint_root_folder: str | None = None
    company_folder: str | None = None
    po_matching_folder: str | None = None
    aliases: list[str] | None = None
    vat_number: str | None = None
    address: str | None = None


class SupplierRequest(BaseModel):
    name: str
    aliases: list[str] | None = None
    default_company: str | None = None
    contact_email: str | None = None
    invoice_number_pattern: str | None = None


class SupplierUpdateRequest(BaseModel):
    aliases: list[str] | None = None
    default_company: str | None = None
    contact_email: str | None = None
    invoice_number_pattern: str | None = None


class ApprovalMatrixRequest(BaseModel):
    company: str
    supplier: str
    approver1_name: str
    approver1_email: str
    approver2_name: str | None = None
    approver2_email: str | None = None


class ApprovalMatrixUpdateRequest(BaseModel):
    company: str | None = None
    supplier: str | None = None
    approver1_name: str | None = None
    approver1_email: str | None = None
    approver2_name: str | None = None
    approver2_email: str | None = None


class SupplierTermsUpdateRequest(BaseModel):
    company: str
    supplier: str
    supplier_account_number: str | None = None
    default_payment_method: str | None = None
    payment_terms_notice: str | None = None
    bank_account: str | None = None


class ThresholdUpdateRequest(BaseModel):
    threshold: float


class AutoConfirmUpdateRequest(BaseModel):
    enabled: bool


class IrjConfigurationUpdateRequest(BaseModel):
    mode: str
    current_irj: str | None = None
    # Where the company registers PO invoices: "dynamics" or "card_manager".
    po_registration: str | None = None
