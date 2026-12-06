# Changelog

## 0.2.0

- Replay fully qualified dbt DuckDB sources through explicit in-memory relation mappings.
- Add optional bounded group counterfactual search for interacting source revisions.

- Report skipped cross-catalog group candidates and keep per-trial rollback.
- Return the unsupported-input exit for excessive JSON nesting.

## 0.1.0

- Replay a deterministic feature SELECT on two availability-time snapshots in DuckDB.
- Emit row versions, availability timestamps, results, and tested row reversions.
- Report incomplete history and disagreements with separately captured reference values.
- Generate deterministic synthetic incident inputs and verify them against a hand-authored oracle and manual baseline.
