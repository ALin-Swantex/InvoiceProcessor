-- While an action works on an invoice (status "Processing ..."), what its status
-- was and since when, so the worker can put it back if the action never finished.
ALTER TABLE invoices
    ADD COLUMN claimed_from_status text,
    ADD COLUMN claimed_at text;
