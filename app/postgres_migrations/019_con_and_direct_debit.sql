-- CON and direct debit share one payment section, named CON&DD in the app, the
-- database and SharePoint. invoices.payment_method keeps which of the two it is.
UPDATE invoices
SET status = 'Approved for Payment - CON&DD'
WHERE status = 'Approved for Payment - CON';

UPDATE invoices
SET review_return_status = 'Approved for Payment - CON&DD'
WHERE review_return_status = 'Approved for Payment - CON';

-- The supplier import used both spellings of the same payment method.
UPDATE supplier_terms
SET default_payment_method = 'Direct Debit'
WHERE lower(btrim(default_payment_method)) IN ('d/d', 'dd', 'direct debit');
