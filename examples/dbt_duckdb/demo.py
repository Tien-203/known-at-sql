"""Compile a tiny dbt model and verify unchanged SQL against synthetic snapshots."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import duckdb

HERE = Path(__file__).resolve().parent
CUTOFF = "2025-02-02T09:00:00Z"
AUDIT = "2025-02-02T12:00:00Z"
BOUNDS = {"retained_from": "2025-02-02T00:00:00Z", "retained_through": AUDIT}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def run(*args, expected=0, env=None):
    result = subprocess.run([sys.executable, "-B", *map(str, args)], env=env, check=False)
    if result.returncode != expected:
        raise RuntimeError(f"Expected exit {expected}, got {result.returncode}")


def compile_model(out):
    profiles = out / "profiles"
    profiles.mkdir()
    shutil.copyfile(HERE / "profiles.yml", profiles / "profiles.yml")
    env = dict(os.environ, DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    run("-c", "from dbt.cli.main import cli; cli()", "--no-use-colors",
        "--log-path", out / "logs", "--no-populate-cache", "compile",
        "--no-introspect", "--project-dir", HERE, "--profiles-dir", profiles,
        "--target-path", out / "target", env=env)
    return out / "target/compiled/qualified_demo/models/inventory_total.sql"


def make_ledger(path):
    with duckdb.connect(str(path)) as db:
        db.execute("""
            CREATE TABLE fact_history(id INT, sku INT, qty INT, event_at TIMESTAMPTZ,
                revision INT, available_at TIMESTAMPTZ, deleted BOOLEAN);
            INSERT INTO fact_history VALUES
                (1, 1, 30, '2025-02-02 08:00:00+00', 1, '2025-02-02 08:15:00+00', false),
                (2, 1, 16, '2025-02-02 08:20:00+00', 1, '2025-02-02 11:40:00+00', false);
            CREATE TABLE dim_history(sku INT, multiplier INT, revision INT,
                available_at TIMESTAMPTZ, deleted BOOLEAN);
            INSERT INTO dim_history VALUES
                (1, 1, 1, '2025-02-02 07:00:00+00', false),
                (1, 2, 2, '2025-02-02 10:10:00+00', false);
        """)


def manual(sql, quantities, multiplier):
    # These literal independent snapshots do not use ledger-selection code.
    with duckdb.connect(config={"enable_external_access": False, "autoinstall_known_extensions": False,
                                "autoload_known_extensions": False}) as db:
        db.execute("ATTACH ':memory:' AS warehouse")
        db.execute("CREATE SCHEMA warehouse.facts")
        db.execute("CREATE SCHEMA warehouse.dims")
        db.execute("CREATE TABLE warehouse.facts.inventory(sku INT, qty INT)")
        db.execute("CREATE TABLE warehouse.dims.inventory(sku INT, multiplier INT)")
        db.executemany("INSERT INTO warehouse.facts.inventory VALUES (1, ?)", [(qty,) for qty in quantities])
        db.execute("INSERT INTO warehouse.dims.inventory VALUES (1, ?)", [multiplier])
        return [list(row) for row in db.execute(sql).fetchall()]


def prepare(out):
    database = out / "history.duckdb"
    make_ledger(database)
    manifest = {"sources": [
        {"name": "facts_inventory", "ledger": "fact_history", "keys": ["id"],
         "columns": ["id", "sku", "qty", "event_at"], "relation": ["warehouse", "facts", "inventory"], **BOUNDS},
        {"name": "dims_inventory", "ledger": "dim_history", "keys": ["sku"],
         "columns": ["sku", "multiplier"], "relation": ["warehouse", "dims", "inventory"], **BOUNDS},
    ]}
    write_json(out / "manifest.json", manifest)
    return database, manifest


def verify(out, compiled):
    database, manifest = prepare(out)
    sql_bytes = compiled.read_bytes()
    sql = sql_bytes.decode("utf-8")
    digest = hashlib.sha256(sql_bytes).hexdigest()
    controls = {
        "cutoff": manual(sql, [30], 1), "audit": manual(sql, [30, 16], 2),
        "revert_fact": manual(sql, [30], 2), "revert_dimension": manual(sql, [30, 16], 1),
    }
    assert [controls[k] for k in controls] == [[[30]], [[92]], [[60]], [[46]]]
    write_json(out / "manual.json", controls)
    write_json(out / "reference.json", {"rows": controls["cutoff"]})
    original_hash = hashlib.sha256(database.read_bytes()).hexdigest()
    args = ("-m", "known_at_sql", "audit", "--db", database, "--sql", compiled,
            "--cutoff", CUTOFF, "--as-of", AUDIT, "--reference", out / "reference.json",
            "--trust-local-inputs")
    output = out / "evidence.json"
    run(*args, "--manifest", out / "manifest.json", "--out", output, expected=1)
    report = json.loads(output.read_bytes())
    assert report["sql_sha256"] == digest
    assert report["cutoff_result"]["rows"] == controls["cutoff"]
    assert report["audit_result"]["rows"] == controls["audit"]
    assert report["reference"]["matches_cutoff"]
    fact, dim = report["changes"]
    assert fact["source"] == "facts_inventory" and fact["audit_revision"]["available_at"] == "2025-02-02T11:40:00+00:00"
    assert dim["source"] == "dims_inventory" and dim["audit_revision"]["revision"] == 2
    assert fact["witness_delta"]["added_sample"] == controls["revert_fact"]
    assert dim["witness_delta"]["added_sample"] == controls["revert_dimension"]
    # Re-run without mappings to demonstrate the original binding gap.
    without_mapping = {"sources": [{k: v for k, v in source.items() if k != "relation"}
                                    for source in manifest["sources"]]}
    write_json(out / "unmapped.json", without_mapping)
    run(*args, "--manifest", out / "unmapped.json", "--out", out / "unmapped-evidence.json", expected=3)
    manifest["sources"][1]["retained_from"] = "2025-02-02T10:00:00Z"
    write_json(out / "incomplete.json", manifest)
    run(*args, "--manifest", out / "incomplete.json", "--out", out / "incomplete-evidence.json", expected=2)
    incomplete = json.loads((out / "incomplete-evidence.json").read_bytes())
    assert incomplete["status"] == "indeterminate" and "cutoff_result" not in incomplete
    assert compiled.read_bytes() == sql_bytes
    assert hashlib.sha256(database.read_bytes()).hexdigest() == original_hash
    print(f"Compiled SQL SHA-256 {digest}")
    print("Cutoff 30; audit 92; revert fact 60; revert dimension 46; missing history indeterminate")
    print(f"Audit evidence {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new output directory")
    args = parser.parse_args()
    output = args.out.resolve()
    output.mkdir(parents=True)
    verify(output, compile_model(output))
