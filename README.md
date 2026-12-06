# Known-at SQL

Replay an existing feature query against two versions of its inputs, then inspect which source revisions can explain the difference. Known-at SQL ships a local synthetic simulation and a bounded DuckDB audit. Its results establish what follows from the supplied histories and query.

## Demo

[Watch the 68-second Gemini-narrated demo](https://github.com/Tien-203/known-at-sql/releases/download/v0.2.0/known-at-sql-demo.mp4). It shows an unchanged dbt-compiled query replaying from 30 to 92 on synthetic data, then isolates the two source revisions.

[Run the same dbt walkthrough](examples/dbt_duckdb/README.md).

## Quickstart

Use Python 3.11 or newer. From the checkout, install the pinned dependency and generate the synthetic incidents.

```powershell
python -m pip install -r requirements.txt
python -m simulator --out demo-out
$d = 'demo-out/late_insert'
python -m known_at_sql audit --db "$d/incident.duckdb" --manifest "$d/manifest.json" --sql "$d/feature.sql" --cutoff 2025-02-02T09:00:00Z --as-of 2025-02-02T12:00:00Z --reference "$d/reference.json" --out "$d/evidence.json" --trust-local-inputs
Get-Content -Raw "$d/evidence.json"
```

Use the same options in other shells with paths expanded. The late insert returns exit 1. It changes the feature from 30 at the decision cutoff to 46 with the later input state. Both evaluations use the same SQL and preserve the decision cutoff in the model data. `--cutoff` and `--as-of` select source snapshots. Set any time predicates or decision parameters inside the supplied model or its input tables.

## Input contract

The manifest lists versioned sources and optional static tables. Each source declares its query-facing table name, its physical ledger table, logical key columns, projected columns, and the period for which it has complete revision history.

```json
{
  "sources": [
    {
      "name": "events",
      "ledger": "events_history",
      "keys": ["event_id"],
      "columns": ["event_id", "account_id", "amount"],
      "retained_from": "2025-02-02T00:00:00Z",
      "retained_through": "2025-02-02T12:00:00Z"
    }
  ],
  "static_tables": ["requests"]
}
```

Each ledger has an integer `revision`, a timestamp-with-time-zone `available_at`, and a Boolean `deleted`. The snapshot selects the latest available version of each key at or before the requested instant, ordering ties by greatest revision. A selected deletion removes that key. Record the clock for visibility to the actual feature computation. Coverage bounds are assertions supplied by the owner. Include the opening state if live records predate the retention window. Use static tables only when their contents are valid at both snapshots. Timestamp arguments require an explicit offset.

Supply one deterministic read-only feature SELECT over the declared tables. Queries that depend on row order require explicit ordering with deterministic tie-breakers. An optional reference JSON object has a `rows` array of independently captured rows in model column order. Preserve the JSON representation of SQL values as shown in the simulator. The comparison is order-independent and preserves multiplicity. A reference mismatch makes the result indeterminate. The audit accepts up to 12 tables, 25,000 rows and 16 MiB of projected data per physical table, 100 changed keys and 10,000 rows per result. Input limits are 256 KiB of SQL and 4 MiB per JSON file. A result is capped at 4 MiB and an evidence report at 16 MiB. Use scalar columns with standard DuckDB semantics. Generated source columns, source collations, nanosecond timestamps, and temporal values outside Python's supported finite range are unsupported. Each encoded row is capped at 256 KiB. Timestamps support up to microsecond precision and the session uses UTC. Dates, timestamps and decimals are encoded as JSON strings.

## Evidence and exit codes

The evidence records the query digest, input cutoffs, results, and changed row versions. Individual row reversions rerun the original query in the audit snapshot. An output change under that intervention is evidence of dependence in that context. The report gives added and removed row counts and a bounded sample for each such change. Equal totals can conceal offsetting changes. Multiple revisions can interact and there may be no unique explanation.

| Exit | Meaning |
| --- | --- |
| 0 | Outputs agree on the evaluated snapshots |
| 1 | Outputs differ |
| 2 | Indeterminate because history or reference evidence is insufficient |
| 3 | Unsupported input or an execution failure |

## Replay compiled dbt SQL

For a source referenced by a fully qualified name, add an optional `"relation": ["warehouse", "facts", "inventory"]` to its manifest entry. Supply each identifier separately. The `name` stays the unique evidence label and `ledger` still names a base table in the input database's main schema. This lets `warehouse.facts.inventory` and `warehouse.dims.inventory` bind independently. The evidence's retention entries show their mapped relations.

The CLI makes at most four new in-memory catalogs and eight mapped schemas, within the existing table limit. It rejects duplicate targets case-insensitively and reserves the built-in catalogs and system schemas. Unmapped source and static table names keep their existing behavior. Static tables use unqualified names. The SQL must remain a single deterministic SELECT. Catalog aliases exist only in replay memory, with external access and extension loading disabled. The audit relies on the declared history and visibility clock. Missing coverage returns indeterminate.

The [dbt DuckDB walkthrough](examples/dbt_duckdb/README.md) compiles a two-schema model and verifies the exact SQL digest against independent synthetic snapshots.

## Group counterfactuals

Add `--group-budget 8 --group-max-size 3` to the audit command to search for interactions. The group budget defaults to zero, which preserves the original report. The maximum budget is 64 additional group trials. Each trial runs the unchanged SELECT twice for a repeatability check. The group-size limit defaults to three and accepts two through four.

The original `changes` array still reports individual reversions. The optional `group_search` field reports `tested`, `pruned`, `total_candidates`, and `complete`. A witness lists zero-based `change_indices` into `changes`, with counts and a bounded sample of the output rows that the intervention removed or added. Trials revert the whole group in the audit snapshot and roll back before the next trial.

The search considers smaller groups first. A group is inclusion-minimal if it changes the audit output and no proper subset does. A group containing an already proven witness can be pruned because it cannot be minimal, even when the larger group's output behaves differently. `complete` applies only to finding inclusion-minimal groups within the chosen size limit. When the budget runs out, more minimal groups may exist. DuckDB permits a trial to modify one catalog. Qualified tables in different schemas of that catalog can participate together. Cross-catalog candidates that remain after singleton pruning are counted in `skipped_cross_catalog` and make the search incomplete. Snapshot status and exit codes remain based on the cutoff, audit and optional reference results.

In the synthetic cross-source test, either of two late rows keeps the joined feature at 46. Reverting either row alone leaves 46. Reverting both recovers 30. An independent enumeration of the four input states gives the same explanation. The test suite also covers offsetting changes and a non-monotone case in which larger reversions can restore the original output.

Published engineering accounts document the time needed to diagnose offline and online feature discrepancies. This fixture tests an interaction that the existing single-row procedure misses. It supplies no measurement of operator effort or prevalence. [DoorDash engineering investigation](https://careersatdoordash.com/blog/how-to-investigate-the-online-vs-offline-performance-for-dnn-models/) · [Query causality research](https://www.vldb.org/pvldb/vol4/p34-meliou.pdf)

## Trust boundary

Use `--trust-local-inputs` only for a database, manifest, query and reference you have reviewed. The CLI opens the source database read-only and evaluates the model over in-memory relations with DuckDB external access disabled. These checks limit the supported workflow. Run this tool under your own trusted local account. Review evidence before sharing because it can contain input and result values.

## Verification

```text
python -m unittest discover -s tests -v
```

Hosted CI is not configured in this release. The synthetic manual comparison runs with `python -m simulator.manual demo-out/late_insert --trust-local-inputs`. The release evidence is synthetic. It does not establish production adoption, accuracy on arbitrary SQL, or a reduction in operator investigation time.
