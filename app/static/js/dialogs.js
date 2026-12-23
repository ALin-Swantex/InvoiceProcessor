// Opens a <dialog> holding its own form. Resolves to what submit()
// returns, or null when cancelled or closed; submit() returning
// undefined keeps the dialog open (for example to show an error).
function modalForm(dialog, form, cancelButton, submit) {
  return new Promise(resolve => {
    let settled = false;
    const finish = value => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    form.onsubmit = event => {
      event.preventDefault();
      const value = submit();
      if (value === undefined) return;
      dialog.close();
      finish(value);
    };
    cancelButton.onclick = () => dialog.close();
    dialog.onclose = () => finish(null);
    dialog.showModal();
  });
}

async function collectDomesticPayment(invoice) {
  const response = await fetch(
    `/api/supplier-terms?company=${encodeURIComponent(invoice.company || "")}` +
    `&supplier=${encodeURIComponent(invoice.supplier || "")}`
  );
  const terms = response.ok ? await response.json() : {};
  const dialog = document.getElementById("payment-dialog");
  const form = document.getElementById("payment-form");
  const method = document.getElementById("payment-method");
  const account = document.getElementById("payment-supplier-account");
  const profiles = terms.profiles || [];
  account.innerHTML = profiles.length
    ? profiles.map(profile =>
        `<option value="${escapeAttr(profile.supplier_account_number || "")}">` +
        `${escapeHtml(profile.supplier_account_number || "No account number")} — ` +
        `${escapeHtml(profile.bank_account || "No bank specified")}` +
        `</option>`
      ).join("")
    : '<option value="">No configured supplier account</option>';
  account.disabled = !profiles.length;
  const applyProfile = () => {
    const profile = profiles.find(item => item.supplier_account_number === account.value) || profiles[0] || {};
    method.value = invoice.payment_method || "";
    document.getElementById("payment-terms").value = profile.payment_terms_notice || "";
    document.getElementById("payment-bank-account").value = profile.bank_account || "";
  };
  account.onchange = applyProfile;
  applyProfile();
  document.getElementById("payment-date").value = localTodayIsoDate();
  document.getElementById("payment-reference").value = "";
  document.getElementById("payment-supplier-context").textContent = [
    invoiceAccessibleName(invoice) || invoice.supplier || "Supplier",
    formatInvoiceValue(invoice),
  ].filter(Boolean).join(" · ");

  return modalForm(dialog, form, document.getElementById("payment-cancel"), () => ({
    payment_date: document.getElementById("payment-date").value,
    supplier_account_number: account.value || null,
    payment_reference: document.getElementById("payment-reference").value,
  }));
}

// The IRJ mode per company (automatic or manual from paper
// records). Loaded here, not only in the admin panel, so Purchase
// Ledger's Sage registration knows a company's mode too.
async function loadIrjConfigurations() {
  const response = await fetch("/api/irj-configurations");
  if (!response.ok) return;
  const settings = await response.json();
  irjConfigurations = new Map(
    settings.map(setting => [setting.company, setting])
  );
}

async function collectSageRegistration(invoice) {
  await loadIrjConfigurations();
  const dialog = document.getElementById("sage-registration-dialog");
  const form = document.getElementById("sage-registration-form");
  const irjInput = document.getElementById("sage-registration-irj");
  const errorEl = document.getElementById("sage-registration-error");
  document.getElementById("sage-registration-title").textContent =
    `Confirm ${REGISTRATION_SYSTEMS[invoice.status] || "Sage"} registration`;
  document.getElementById("sage-registration-context").textContent =
    `${invoice.supplier || "Supplier"} — ${invoice.original_filename}`;
  irjInput.value = invoice.irj_number || "";
  const irjSetting = irjConfigurations.get(invoice.company);
  // Left blank, an automatic company's invoice gets the next number.
  const isAutomatic = !invoice.irj_number && irjSetting?.mode === "automatic";
  // Always editable, except on a retry after registration, when the IRJ is
  // already registered.
  irjInput.readOnly = Boolean(invoice.sage_registered_at);
  irjInput.required = !isAutomatic;
  irjInput.placeholder = isAutomatic ? "Next number, given automatically" : "";
  irjInput.title = isAutomatic
    ? "Leave blank to use the next number in the sequence."
    : irjSetting?.mode === "manual"
      ? "Enter the IRJ from the paper records."
      : "Change it if needed.";
  errorEl.textContent = "";

  const result = modalForm(dialog, form, document.getElementById("sage-registration-cancel"), () => {
    const irjNumber = irjInput.value.trim();
    if (!/^\d{6}$/.test(irjNumber) && (irjNumber || !isAutomatic)) {
      errorEl.textContent = "Enter exactly six digits.";
      return undefined;
    }
    return { irj_number: irjNumber || null };
  });
  irjInput.focus();
  return result;
}

// Purchase Ledger's corrections to an invoice waiting for registration
// (Sage, Dynamics or Card Manager). Resolves to the request body, or
// null when cancelled.
async function collectInvoiceDetails(invoice, error = "") {
  const dialog = document.getElementById("invoice-details-dialog");
  const field = name => document.getElementById(`invoice-details-${name}`);
  const companySelect = field("company");
  const supplierSelect = field("supplier");
  const fillOptions = (select, names, selected) => {
    select.replaceChildren(...names.map(name => new Option(name, name)));
    select.value = selected || "";
  };
  const loadSupplierOptions = async (company, selected) => {
    const response = await fetch(`/api/suppliers?company=${encodeURIComponent(company)}`);
    const names = response.ok ? (await response.json()).map(supplier => supplier.name) : [];
    // Keep a supplier that is not set up for this company selectable.
    if (selected && !names.includes(selected)) names.unshift(selected);
    fillOptions(supplierSelect, ["", ...names], selected);
  };
  const pdf = field("pdf");
  const pdfUrl = invoicePdfUrl(invoice);
  if (pdf.getAttribute("src") !== pdfUrl) pdf.src = pdfUrl;
  document.getElementById("invoice-details-context").textContent =
    `${invoice.irj_number ? `IRJ ${invoice.irj_number} — ` : ""}${invoice.original_filename}`;
  fillOptions(companySelect, invoiceCompanies.map(company => company.name), invoice.company);
  await loadSupplierOptions(invoice.company, invoice.supplier);
  companySelect.onchange = () => loadSupplierOptions(companySelect.value, "");
  field("number").value = invoice.supplier_invoice_number || "";
  field("po").value = invoice.po_number || "";
  field("date").value = invoice.invoice_date || "";
  field("value").value = invoice.invoice_value ?? "";
  field("net-value").value = invoice.net_value ?? "";
  field("currency").value = invoice.currency || "GBP";
  field("error").textContent = error;

  const result = modalForm(dialog, document.getElementById("invoice-details-form"), field("cancel"), () => {
    if (!companySelect.value || !supplierSelect.value) {
      field("error").textContent = "Company and supplier are required.";
      return undefined;
    }
    return {
      company: companySelect.value,
      supplier: supplierSelect.value,
      supplier_invoice_number: field("number").value.trim() || null,
      purchase_order_number: field("po").value.trim() || null,
      invoice_date: field("date").value || null,
      invoice_value: field("value").value === "" ? null : Number(field("value").value),
      net_value: field("net-value").value === "" ? null : Number(field("net-value").value),
      currency: field("currency").value.trim().toUpperCase() || "GBP",
    };
  });
  companySelect.focus();
  return result;
}

// ---------------------------------------------------------
// In-page dialogs replacing window.prompt / window.confirm.
// formDialog() resolves to an object of field values, or null
// when cancelled (Cancel button, Escape, or closing the dialog).
// ---------------------------------------------------------
const uiDialog = document.getElementById("ui-dialog");
let uiDialogPending = null;

function formDialog({
  title,
  message = "",
  fields = [],
  confirmLabel = "OK",
  cancelLabel = "Cancel",
  tone = "default",
  scrollMessage = false,
  context = "",
}) {
  if (uiDialogPending) uiDialogPending(null);
  const form = document.getElementById("ui-dialog-form");
  const fieldContainer = document.getElementById("ui-dialog-fields");
  const messageEl = document.getElementById("ui-dialog-message");
  const errorEl = document.getElementById("ui-dialog-error");
  const confirmButton = document.getElementById("ui-dialog-confirm");
  const cancelButton = document.getElementById("ui-dialog-cancel");
  const opener = document.activeElement;
  document.getElementById("ui-dialog-title").textContent = title;
  const contextEl = document.getElementById("ui-dialog-context");
  contextEl.textContent = context;
  contextEl.hidden = !context;
  messageEl.textContent = message;
  messageEl.hidden = !message;
  messageEl.classList.toggle("scroll", scrollMessage);
  errorEl.textContent = "";
  confirmButton.textContent = confirmLabel;
  cancelButton.textContent = cancelLabel;
  confirmButton.className = tone === "danger" ? "danger-solid" : "primary";
  form.classList.toggle("dialog-tone-danger", tone === "danger");
  fieldContainer.replaceChildren();
  fieldContainer.hidden = !fields.length;
  const controls = [];
  fields.forEach((field, index) => {
    const label = document.createElement("label");
    const caption = document.createElement("span");
    caption.textContent = field.label;
    if (field.required) {
      const mark = document.createElement("span");
      mark.className = "required-mark";
      mark.setAttribute("aria-hidden", "true");
      mark.textContent = " *";
      caption.appendChild(mark);
    }
    label.appendChild(caption);
    const control = document.createElement(
      field.multiline ? "textarea" : "input"
    );
    if (!field.multiline) control.type = field.type || "text";
    control.id = `ui-dialog-field-${index}`;
    control.value = field.value ?? "";
    control.required = Boolean(field.required);
    control.placeholder = field.placeholder || "";
    control.autocomplete = "off";
    if (field.required) control.setAttribute("aria-required", "true");
    label.appendChild(control);
    fieldContainer.appendChild(label);
    controls.push([field.name, control]);
  });

  return new Promise(resolve => {
    const finish = value => {
      if (uiDialogPending !== finish) return;
      uiDialogPending = null;
      form.onsubmit = null;
      cancelButton.onclick = null;
      uiDialog.onclose = null;
      if (uiDialog.open) uiDialog.close();
      // Return focus to whatever opened the dialog when it is
      // still on the page; otherwise leave focus where it lands.
      if (opener && opener.isConnected && typeof opener.focus === "function") {
        window.requestAnimationFrame(() => {
          if (!opener.disabled) opener.focus();
        });
      }
      resolve(value);
    };
    uiDialogPending = finish;
    form.onsubmit = event => {
      event.preventDefault();
      for (const [, control] of controls) {
        if (control.required && !control.value) {
          errorEl.textContent = "Please complete the required field.";
          control.focus();
          return;
        }
      }
      const values = {};
      for (const [name, control] of controls) values[name] = control.value;
      finish(values);
    };
    cancelButton.onclick = () => finish(null);
    uiDialog.onclose = () => finish(null);
    uiDialog.showModal();
    const firstControl = controls.length ? controls[0][1] : null;
    if (firstControl) {
      firstControl.focus();
    } else if (tone === "danger") {
      cancelButton.focus();
    } else {
      confirmButton.focus();
    }
  });
}

// Resolves true when confirmed, false when cancelled.
async function confirmDialog(options) {
  return (await formDialog({ ...options, fields: [] })) !== null;
}

// Resolves to the entered text, or null when cancelled. A required
// prompt cannot be submitted empty.
async function promptDialog({
  title,
  message = "",
  label,
  value = "",
  required = false,
  multiline = true,
  type = "text",
  placeholder = "",
  confirmLabel = "OK",
  tone = "default",
  context = "",
}) {
  const result = await formDialog({
    title,
    message,
    confirmLabel,
    tone,
    context,
    fields: [{ name: "value", label, value, required, multiline, type, placeholder }],
  });
  return result === null ? null : result.value;
}
