-- The invoice total before VAT, when the invoice shows it. invoice_value stays
-- the total payable including VAT.
ALTER TABLE invoices
    ADD COLUMN net_value double precision;
