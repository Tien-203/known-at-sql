# Security

Run Known-at SQL only on local inputs that you have reviewed and are authorized to read. The trust flag applies to the database, manifest, SQL and optional reference. The CLI checks for a single SELECT and evaluates it on a separate in-memory DuckDB connection with external access and extension loading disabled. The source connection is read-only. These controls do not provide isolation for arbitrary untrusted SQL or database files.

A report can contain source values and query results. Store and share it according to the source data's access rules. Use synthetic input for public issue reports. For security issues, use private vulnerability reporting where available.
