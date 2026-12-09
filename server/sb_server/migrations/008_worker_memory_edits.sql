-- The worker's periodic consolidation may rewrite or archive proposed memories, but never one a
-- person has touched: it may change a row only at revision 1 (as imported) or at the revision of
-- its own last change. NULL means the worker never changed it.
ALTER TABLE memories ADD COLUMN worker_revision integer;
