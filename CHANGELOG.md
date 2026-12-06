# Changelog

## Unreleased

- Replay fully qualified dbt DuckDB sources through explicit in-memory relation mappings.

## 0.1.0

- Replay a deterministic feature SELECT on two availability-time snapshots in DuckDB.
- Emit row versions, availability timestamps, results, and tested row reversions.
- Report incomplete history and disagreements with separately captured reference values.
- Generate deterministic synthetic incident inputs and verify them against a hand-authored oracle and manual baseline.
