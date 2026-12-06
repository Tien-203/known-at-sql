"""Prepared manual audit of the generated synthetic fixtures."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

import duckdb

from .generate import FEATURE_SQL, SOURCES


def parse_timestamp(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def ledger_rows(db, ledger):
    result = db.execute(f"SELECT * FROM {ledger}")
    columns = [desc[0] for desc in result.description]
    return [dict(zip(columns, row)) for row in result.fetchall()]


def select_revisions(rows, key, instant):
    selected = {}
    for row in rows:
        if row["available_at"] > instant:
            continue
        identity = row[key]
        previous = selected.get(identity)
        if previous is None or (row["available_at"], row["revision"]) > (
            previous["available_at"], previous["revision"]
        ):
            selected[identity] = row
    return selected


def replay(db, versions, sql):
    for source, rows in versions.items():
        db.execute(f"DELETE FROM {source}")
        live_rows = [tuple(row[column] for column in rows["columns"])
                     for row in rows["selected"].values() if not row["deleted"]]
        if live_rows:
            parameters = ", ".join(["?"] * len(rows["columns"]))
            db.executemany(f"INSERT INTO {source} VALUES ({parameters})", live_rows)
    return db.execute(sql).fetchall()


def capture(row, columns):
    if row is None:
        return None
    values = {column: row[column] for column in columns}
    for column, value in values.items():
        if isinstance(value, datetime):
            values[column] = value.astimezone(timezone.utc).isoformat()
    return {
        "revision": row["revision"],
        "available_at": row["available_at"].astimezone(timezone.utc).isoformat(),
        "deleted": row["deleted"],
        "values": values,
    }


def manual_audit(folder):
    """Select versions in Python, materialize snapshots, and run the original SQL."""
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    truth = json.loads((folder / "truth.json").read_text(encoding="utf-8"))
    cutoff = parse_timestamp(truth["cutoff"])
    audit = parse_timestamp(truth["as_of"])
    sql = (folder / "feature.sql").read_bytes().decode("utf-8")
    if sql != FEATURE_SQL:
        raise ValueError("The manual baseline accepts only the bundled feature SQL")
    with duckdb.connect(
        str(folder / "incident.duckdb"),
        read_only=True,
        config={"enable_external_access": "false", "autoinstall_known_extensions": "false",
                "autoload_known_extensions": "false"},
    ) as db:
        db.execute("SET TimeZone = 'UTC'")
        before, after, changes = {}, {}, []
        for source in manifest["sources"]:
            if cutoff < parse_timestamp(source["retained_from"]) or audit > parse_timestamp(source["retained_through"]):
                return {"status": "indeterminate"}
            name = source["name"]
            columns = source["columns"]
            ledger = source["ledger"]
            key = source["keys"][0]
            if name not in SOURCES or ledger != f"{name}_ledger" or key != SOURCES[name]["key"]:
                raise ValueError("The manual baseline accepts only bundled ledger names and keys")
            if columns != [column for column, _ in SOURCES[name]["schema"]]:
                raise ValueError("The manual baseline accepts only bundled ledger columns")
            rows = ledger_rows(db, ledger)
            db.execute(f"CREATE TEMP TABLE {name} AS SELECT {', '.join(columns)} FROM {ledger} WHERE FALSE")
            first = select_revisions(rows, key, cutoff)
            second = select_revisions(rows, key, audit)
            before[name] = {"columns": columns, "selected": first}
            after[name] = {"columns": columns, "selected": second}
            for identity in sorted(first.keys() | second.keys()):
                old, new = first.get(identity), second.get(identity)
                if old != new:
                    changes.append({
                        "source": name,
                        "key": {key: identity},
                        "cutoff_revision": capture(old, columns),
                        "audit_revision": capture(new, columns),
                    })
        first_result = replay(db, before, sql)
        second_result = replay(db, after, sql)
    return {
        "status": "changed" if first_result != second_result else "unchanged",
        "cutoff_rows": [list(row) for row in first_result],
        "audit_rows": [list(row) for row in second_result],
        "changes": changes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--trust-local-inputs", required=True, action="store_true")
    args = parser.parse_args()
    print(json.dumps(manual_audit(args.fixture), indent=2))


if __name__ == "__main__":
    main()
