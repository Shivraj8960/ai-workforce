-- A deleted account leaves only its number, so that invoices and the credit ledger still add up.
ALTER TABLE customers ADD COLUMN deleted_at INTEGER;
CREATE TRIGGER deleted_customer BEFORE UPDATE ON customers WHEN OLD.deleted_at IS NOT NULL BEGIN
    SELECT RAISE(ABORT, 'Account is deleted');
END;
