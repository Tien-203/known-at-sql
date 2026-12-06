# Replay compiled dbt SQL

From the repository root on Windows, use Python 3.13 and an environment with these optional demo dependencies.

```powershell
py -3 -m pip install -r examples/dbt_duckdb/requirements.txt
py -3 -B examples/dbt_duckdb/demo.py --out demo-out/dbt-qualified
Get-Content -Raw demo-out/dbt-qualified/evidence.json
```

Use a new output directory. The demo runs local `dbt compile`, then reads the model from `target/compiled/qualified_demo/models/inventory_total.sql` without editing it. The dbt profile uses in-memory DuckDB. The demo disables usage reporting.

The fact event at 08:20 UTC was first visible to the feature inputs at 11:40 UTC. A separate dimension revision became visible at 10:10 UTC. Independent literal snapshots give **30** at 09:00 and **92** at noon. The two isolated manual reversions yield **60** and **46**, respectively. The CLI records the input SQL digest and exact revision evidence. Removing the relation mappings reproduces the binding error. An insufficient retention declaration yields exit 2 and no cutoff result.

For manual replay, create two schemas and their inventory tables in an in-memory catalog, fill them with cutoff rows, execute the compiled SELECT, and repeat with later rows. To attribute the delta, also assemble each shadow snapshot with just one revision reverted. The demo automates that control in `manual()`. Known-at SQL uses the same compiled SELECT and two ledger-to-relation declarations instead of preparing four database states manually. Both approaches require accurate visibility history and an independently captured reference if you want to check the reconstructed cutoff. This comparison covers steps on one synthetic case. Actual investigator effort and production compatibility remain unmeasured.
