# Known-at SQL v0.2.0 release notes

- Replay a byte-identical compiled dbt DuckDB SELECT over explicit in-memory catalog and schema mappings. Two source relations may share a table name across schemas.
- Find minimal groups of interacting revisions within a bounded search. Reports distinguish completed searches from skipped cross-catalog candidates and budget exhaustion. Every executed trial rolls back.
- Report excessive JSON nesting through the existing unsupported-input exit path.

Synthetic checks cover a group reversion from 46 to 30 and a compiled dbt audit from 30 to 92. The audit still requires a trusted SELECT and sufficient retained history. The demo uses dbt Core 1.11.11, dbt-duckdb 1.11.1, and DuckDB 2.0.1.

## Demo asset handoff

Use the GitHub release tag `v0.2.0` and attach the reviewed Gemini-narrated export as `known-at-sql-demo.mp4`. Verify the released asset is playable and displays the verified CLI results. Then add this link near the top of the README.

```markdown
[Watch the v0.2.0 demo](https://github.com/Tien-203/known-at-sql/releases/download/v0.2.0/known-at-sql-demo.mp4)
```

Review the linked README against the release candidate and confirm the asset URL works for a signed-out visitor after publication. The checked-in commands are in the [dbt walkthrough](examples/dbt_duckdb/README.md). Run the group CLI walkthrough with `python -m unittest discover -s tests -p test_groups.py -v`.
