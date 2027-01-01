-- Allow customer files of up to 10 MiB. Other tables refer to this one, so the
-- column is replaced in place instead of rebuilding the table, which would
-- cascade into deliverables.
ALTER TABLE customer_files ADD COLUMN saved_content BLOB;
UPDATE customer_files SET saved_content=content;
ALTER TABLE customer_files DROP COLUMN content;
ALTER TABLE customer_files ADD COLUMN content BLOB NOT NULL DEFAULT x''
    CHECK(typeof(content)='blob' AND length(content)<=10485760);
UPDATE customer_files SET content=saved_content;
ALTER TABLE customer_files DROP COLUMN saved_content;
