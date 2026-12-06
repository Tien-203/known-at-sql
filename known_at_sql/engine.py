"""Cutoff and audit replay for declared DuckDB revision ledgers."""

import hashlib
import json
import math
import re
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from itertools import combinations

import duckdb


MAX_TABLES = 12
MAX_REPLAY_CATALOGS = 4
MAX_REPLAY_SCHEMAS = 8
MAX_TABLE_ROWS = 25_000
MAX_OUTPUT_ROWS = 10_000
MAX_CHANGES = 100
MAX_GROUP_BUDGET = 64
MAX_GROUP_SIZE = 4
MAX_CELL_BYTES = 64 * 1024
MAX_ROW_BYTES = 256 * 1024
MAX_CHANGE_BYTES = 6 * 1024 * 1024
MAX_INPUT_ROW_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_ROW_BYTES = 4 * 1024 * 1024
WITNESS_SAMPLE_ROWS = 3
INSTANT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\Z"
)
UNSUPPORTED_DDL = re.compile(r"\b(?:COLLATE|GENERATED\s+ALWAYS)\b", re.IGNORECASE)
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,62}\Z")
SCALAR_TYPE = re.compile(
    r"(?:BOOLEAN|U?TINYINT|U?SMALLINT|U?INTEGER|U?BIGINT|U?HUGEINT|"
    r"FLOAT|DOUBLE|VARCHAR|DATE|TIMESTAMP(?:_S|_MS| WITH TIME ZONE)?|"
    r"DECIMAL\([0-9]{1,2},[0-9]{1,2}\))\Z"
)
METADATA = ("revision", "available_at", "deleted")
CONFIG = {
    "enable_external_access": False,
    "autoload_known_extensions": False,
    "autoinstall_known_extensions": False,
    "allow_unsigned_extensions": False,
    "memory_limit": "256MB",
    "max_temp_directory_size": "0B",
    "threads": 1,
}


class Unsupported(ValueError):
    """An input lies outside the replay contract."""


class Indeterminate(ValueError):
    """The available evidence cannot establish a verdict."""


@contextmanager
def connection(*args, **kwargs):
    with duckdb.connect(*args, config=CONFIG, **kwargs) as session:
        session.execute("SET TimeZone = 'UTC'")
        session.execute("SET lock_configuration = true")
        yield session


def identifier(name):
    if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
        raise Unsupported("Expected a simple ASCII SQL identifier")
    return '"' + name + '"'


def names(items):
    if not isinstance(items, list):
        raise Unsupported("Expected a list of SQL identifiers")
    for item in items:
        identifier(item)
    if len({item.lower() for item in items}) != len(items):
        raise Unsupported("Repeated identifier")
    return items


def utc(value):
    if not isinstance(value, str) or not INSTANT.fullmatch(value):
        raise Unsupported("Expected an ISO timestamp with a UTC offset")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise Unsupported("Expected an ISO timestamp with a UTC offset")
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError as exc:
        raise Unsupported("Timestamp exceeds the supported UTC range") from exc


def replay_relation(source):
    if "relation" in source:
        return tuple(source["relation"])
    return (source["name"],)


def qualified(relation):
    return ".".join(map(identifier, relation))


def mapped_schemas(sources):
    # DuckDB matches identifiers case-insensitively, even when quoted.
    catalogs = {}
    schemas = {}
    targets = set()
    for source in sources:
        if "relation" not in source:
            continue
        relation = source["relation"]
        if not isinstance(relation, list) or len(relation) != 3:
            raise Unsupported("Relation must be [catalog, schema, table]")
        for part in relation:
            identifier(part)
        catalog, schema, table = relation
        key = tuple(part.lower() for part in relation)
        if key[0] in {"memory", "system", "temp"} or key[1] in {"information_schema", "pg_catalog"}:
            raise Unsupported("Relation names a reserved replay namespace")
        if key in targets:
            raise Unsupported("Duplicate replay relation")
        targets.add(key)
        catalogs.setdefault(key[0], catalog)
        schemas.setdefault(key[:2], (catalog, schema))
    if len(catalogs) > MAX_REPLAY_CATALOGS or len(schemas) > MAX_REPLAY_SCHEMAS:
        raise Unsupported(f"At most {MAX_REPLAY_CATALOGS} catalogs and {MAX_REPLAY_SCHEMAS} schemas are supported")
    return catalogs.values(), schemas.values()


def parse_manifest(manifest):
    if not isinstance(manifest, dict) or set(manifest) - {"sources", "static_tables"}:
        raise Unsupported("Expected a manifest with sources and optional static_tables")
    sources = manifest.get("sources")
    static = names(manifest.get("static_tables", []))
    if not isinstance(sources, list) or not sources:
        raise Unsupported("Expected at least one revision source")
    if len(sources) + len(static) > MAX_TABLES:
        raise Unsupported(f"At most {MAX_TABLES} tables are supported")
    required = {"name", "ledger", "keys", "columns", "retained_from", "retained_through"}
    for source in sources:
        if not isinstance(source, dict) or not required <= set(source) <= required | {"relation"}:
            raise Unsupported("Each source needs name, ledger, keys, columns and retention bounds")
        identifier(source["name"])
        identifier(source["ledger"])
        keys = names(source["keys"])
        columns = names(source["columns"])
        if not keys or not set(keys) <= set(columns):
            raise Unsupported("Keys must be a nonempty subset of projected columns")
        if set(METADATA) & {column.lower() for column in columns}:
            raise Unsupported("Projected columns cannot include revision metadata")
        if utc(source["retained_from"]) > utc(source["retained_through"]):
            raise Unsupported("Reversed source retention bounds")
    names([source["name"] for source in sources] + static)
    names([source["ledger"] for source in sources] + static)
    return sources, static


def portable(value):
    if isinstance(value, datetime):
        if value.replace(tzinfo=None) in (datetime.min, datetime.max):
            raise Unsupported("Infinite timestamps and Python datetime endpoints are unsupported")
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.isoformat()
    if isinstance(value, date):
        if value in (date.min, date.max):
            raise Unsupported("Infinite dates and Python date endpoints are unsupported")
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, str):
        if len(value.encode("utf-8")) > MAX_CELL_BYTES:
            raise Unsupported(f"Text cell exceeds the {MAX_CELL_BYTES}-byte limit")
        return value
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value if value else 0.0
    raise Unsupported("Only finite, portable SQL scalar values are supported")


def canonical(value):
    return json.dumps(value, allow_nan=False, ensure_ascii=True, separators=(",", ":"))


def bounded_rows(cursor, max_rows, max_bytes, label, *, raw=False):
    collected = []
    total_bytes = 0
    dates = [i for i, col in enumerate(cursor.description) if str(col[1]) == "DATE"]
    timestamps = [i for i, col in enumerate(cursor.description) if str(col[1]).startswith("TIMESTAMP")]
    while batch := cursor.fetchmany(128):
        for row in batch:
            if (any(row[i] is not None and type(row[i]) is not date for i in dates)
                    or any(row[i] is not None and type(row[i]) is not datetime for i in timestamps)):
                raise Unsupported(f"Out-of-range temporal value in {label}")
            values = [portable(value) for value in row]
            size = len(canonical(values))
            if size > MAX_ROW_BYTES:
                raise Unsupported(f"Row in {label} exceeds the {MAX_ROW_BYTES}-byte encoded limit")
            total_bytes += size
            if total_bytes > max_bytes:
                raise Unsupported(f"{label} exceeds the {max_bytes}-byte encoded row limit")
            collected.append(row if raw else values)
        if len(collected) > max_rows:
            raise Unsupported(f"{label} exceeds the {max_rows}-row limit")
    return collected


def read_table(connection, table, requested=None):
    base_table = connection.execute(
        "SELECT sql FROM duckdb_tables() WHERE schema_name = 'main' "
        "AND database_name = current_database() AND NOT internal AND lower(table_name) = lower(?)",
        [table],
    ).fetchone()
    if base_table is None:
        raise Unsupported(f"{table} must be a base table in the source database's main schema")
    if UNSUPPORTED_DDL.search(base_table[0] or ""):
        raise Unsupported(f"Generated columns and column collations are unsupported in {table}")
    projection = ", ".join(map(identifier, requested)) if requested else "*"
    cursor = connection.execute(
        f"SELECT {projection} FROM main.{identifier(table)} LIMIT {MAX_TABLE_ROWS + 1}"
    )
    schema = [(col[0], str(col[1])) for col in cursor.description]
    for name, sql_type in schema:
        identifier(name)
        if not SCALAR_TYPE.fullmatch(sql_type) or sql_type.endswith("HUGEINT"):
            raise Unsupported(f"Unsupported input type {sql_type} in {table}.{name}")
    return schema, bounded_rows(cursor, MAX_TABLE_ROWS, MAX_INPUT_ROW_BYTES, table, raw=True)


def load_source(connection, source, cutoff, as_of):
    columns = source["columns"]
    schema, rows = read_table(connection, source["ledger"], columns + list(METADATA))
    if not re.fullmatch(r"(?:TINYINT|SMALLINT|INTEGER|BIGINT)", schema[-3][1]):
        raise Unsupported("revision must be a signed integer column")
    if (schema[-2][1], schema[-1][1]) != ("TIMESTAMP WITH TIME ZONE", "BOOLEAN"):
        raise Unsupported("available_at must be TIMESTAMPTZ and deleted must be BOOLEAN")
    indexes = [columns.index(key) for key in source["keys"]]
    before = {}
    after = {}
    seen = set()
    for row in rows:
        key = tuple(row[index] for index in indexes)
        revision, availability, deleted = row[-3:]
        if None in (*key, revision, availability, deleted):
            raise Indeterminate(f"Null key or revision metadata in {source['ledger']}")
        if availability.utcoffset() is None:
            raise Indeterminate(f"Missing availability offset in {source['ledger']}")
        if (key, revision) in seen:
            raise Indeterminate(f"Duplicate key and revision in {source['ledger']}")
        seen.add((key, revision))
        for instant, snapshot in ((cutoff, before), (as_of, after)):
            current = snapshot.get(key)
            if availability <= instant and (current is None or (availability, revision) > (current[-2], current[-3])):
                snapshot[key] = row
    return schema[:-3], before, after


def insert(connection, relation, width, rows):
    if rows:
        placeholders = ", ".join("?" for _ in range(width))
        connection.executemany(f"INSERT INTO {qualified(relation)} VALUES ({placeholders})", rows)


def materialize(connection, relation, schema, rows):
    definitions = ", ".join(f"{identifier(column)} {sql_type}" for column, sql_type in schema)
    connection.execute(f"CREATE TABLE {qualified(relation)} ({definitions})")
    insert(connection, relation, len(schema), rows)


def snapshot_rows(snapshot):
    ordered = sorted(snapshot, key=lambda key: canonical([portable(value) for value in key]))
    return [snapshot[key][:-3] for key in ordered if not snapshot[key][-1]]


def verify_statement(connection, query):
    statements = connection.extract_statements(query)
    if (len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT
            or statements[0].named_parameters):
        raise Unsupported("SQL must contain one unparameterized read-only SELECT")


def execute_query(connection, query):
    cursor = connection.execute(query)
    columns = [col[0] for col in cursor.description]
    types = [str(col[1]) for col in cursor.description]
    if not all(SCALAR_TYPE.fullmatch(sql_type) for sql_type in types):
        raise Unsupported("SELECT must return supported scalar columns")
    rows = bounded_rows(cursor, MAX_OUTPUT_ROWS, MAX_OUTPUT_ROW_BYTES, "SELECT output")
    return {"columns": columns, "types": types, "rows": sorted(rows, key=canonical)}


def stable_result(connection, query):
    first = execute_query(connection, query)
    if canonical(first) != canonical(execute_query(connection, query)):
        raise Unsupported("SELECT output varied across repeats on the same snapshot")
    return first


def match_schema(left, right):
    if left["columns"] != right["columns"] or left["types"] != right["types"]:
        raise Unsupported("SELECT output column names and types must be stable across snapshots")


def witness_delta(audit_result, witness):
    match_schema(audit_result, witness)
    audit_rows = Counter(map(canonical, audit_result["rows"]))
    witness_rows = Counter(map(canonical, witness["rows"]))
    removed = audit_rows - witness_rows
    added = witness_rows - audit_rows
    if not removed and not added:
        return None
    return {
        "removed_count": sum(removed.values()),
        "added_count": sum(added.values()),
        "removed_sample": _sample(removed),
        "added_sample": _sample(added),
    }


def _sample(counter):
    sample = []
    for row, count in counter.items():
        remaining = WITNESS_SAMPLE_ROWS - len(sample)
        if remaining == 0:
            break
        sample.extend(json.loads(row) for _ in range(min(remaining, count)))
    return sample


def describe_revision(row, columns):
    if row is None:
        return None
    revision, availability, deleted = row[-3:]
    return {
        "revision": revision,
        "available_at": portable(availability),
        "deleted": deleted,
        "values": dict(zip(columns, map(portable, row[:-3]))),
    }


def revert(connection, source, key, wanted):
    relation = replay_relation(source)
    table = qualified(relation)
    condition = " AND ".join(f"{identifier(column)} = ?" for column in source["keys"])
    connection.execute(f"DELETE FROM {table} WHERE {condition}", key)
    if wanted is not None and not wanted[-1]:
        insert(connection, relation, len(source["columns"]), [wanted[:-3]])


def evaluate_reversion(replay, query, revisions):
    replay.execute("BEGIN TRANSACTION")
    try:
        for source, key, old, _ in revisions:
            revert(replay, source, key, old)
        return stable_result(replay, query)
    finally:
        replay.execute("ROLLBACK")


def group_search(replay, query, audit_result, pending, changes, budget, max_size, change_bytes):
    # Any superset of a known witness is nonminimal, independently of its result.
    remaining = [
        index for index, change in enumerate(changes) if not change["witness_changes_output"]
    ]
    sizes = range(2, max_size + 1)
    total = sum(math.comb(len(pending), size) for size in sizes)
    singleton_pruned = total - sum(math.comb(len(remaining), size) for size in sizes)
    # DuckDB only supports writing to one attached catalog in a transaction.
    # All trials must still roll back to the same audit snapshot.
    by_catalog = {}
    for index in remaining:
        relation = replay_relation(pending[index][0])
        catalog = relation[0].lower() if len(relation) == 3 else "memory"
        by_catalog.setdefault(catalog, []).append(index)
    searchable = sum(math.comb(len(indices), size) for indices in by_catalog.values() for size in sizes)
    skipped = total - singleton_pruned - searchable
    report = {
        "budget": budget, "max_size": max_size, "tested": 0, "pruned": singleton_pruned,
        "total_candidates": total, "complete": skipped == 0, "witnesses": [],
    }
    if skipped:
        report["skipped_cross_catalog"] = skipped
    proven = set()
    for size in sizes:
        candidates = (group for indices in by_catalog.values() for group in combinations(indices, size))
        for indices in candidates:
            if any(subset in proven for smaller in range(2, size)
                   for subset in combinations(indices, smaller)):
                report["pruned"] += 1
                continue
            if report["tested"] == budget:
                report["complete"] = False
                return report
            witness = evaluate_reversion(replay, query, (pending[index] for index in indices))
            report["tested"] += 1
            delta = witness_delta(audit_result, witness)
            if delta is not None:
                record = {"change_indices": list(indices), "witness_delta": delta}
                change_bytes += len(canonical(record))
                if change_bytes > MAX_CHANGE_BYTES:
                    raise Unsupported(
                        f"Revision and witness evidence exceeds the {MAX_CHANGE_BYTES}-byte limit"
                    )
                proven.add(indices)
                report["witnesses"].append(record)
    return report


def reference_match(reference, cutoff, audit):
    if reference is None:
        return None
    if not isinstance(reference, dict) or set(reference) != {"rows"}:
        raise Unsupported('Reference must be a JSON object containing only "rows"')
    rows = reference["rows"]
    if not isinstance(rows, list) or len(rows) > MAX_OUTPUT_ROWS:
        raise Unsupported("Reference rows must be a bounded array")
    if any(not isinstance(row, list) or len(row) != len(cutoff["columns"]) for row in rows):
        raise Unsupported("Reference rows must match SELECT column count")
    normalized = sorted(([portable(value) for value in row] for row in rows), key=canonical)
    return {
        "matches_cutoff": canonical(normalized) == canonical(cutoff["rows"]),
        "matches_audit": canonical(normalized) == canonical(audit["rows"]),
    }


def audit(db_path, manifest, sql_bytes, cutoff, as_of, reference=None, *,
          group_budget=0, group_max_size=3):
    if type(group_budget) is not int or not 0 <= group_budget <= MAX_GROUP_BUDGET:
        raise Unsupported(f"Group budget must be between 0 and {MAX_GROUP_BUDGET}")
    if type(group_max_size) is not int or not 2 <= group_max_size <= MAX_GROUP_SIZE:
        raise Unsupported(f"Group max size must be between 2 and {MAX_GROUP_SIZE}")
    cutoff, as_of = utc(cutoff), utc(as_of)
    if cutoff > as_of:
        raise Unsupported("Cutoff must be at or before audit time")
    sources, static = parse_manifest(manifest)
    catalogs, schemas = mapped_schemas(sources)
    bounds = [
        {"source": source["name"], "retained_from": portable(utc(source["retained_from"])),
         "retained_through": portable(utc(source["retained_through"])),
         **({"relation": source["relation"]} if "relation" in source else {})}
        for source in sources
    ]
    report = {
        "format_version": 1,
        "cutoff": portable(cutoff),
        "as_of": portable(as_of),
        "sql_sha256": hashlib.sha256(sql_bytes).hexdigest(),
        "retention": bounds,
        "static_tables": static,
    }
    for source in sources:
        if not utc(source["retained_from"]) <= cutoff <= as_of <= utc(source["retained_through"]):
            return dict(report, status="indeterminate",
                        reason=f"Declared retention does not cover both instants for {source['name']}")
    query = sql_bytes.decode("utf-8")
    with (connection(str(db_path.resolve()), read_only=True) as original,
          connection() as replay):
        verify_statement(replay, query)
        for catalog in catalogs:
            replay.execute(f"ATTACH ':memory:' AS {identifier(catalog)}")
        for catalog, schema in schemas:
            replay.execute(f"CREATE SCHEMA IF NOT EXISTS {qualified((catalog, schema))}")
        original.execute("BEGIN TRANSACTION")
        for table in static:
            schema, rows = read_table(original, table)
            materialize(replay, (table,), schema, rows)
        snapshots = []
        pending = []
        for source in sources:
            schema, before, after = load_source(original, source, cutoff, as_of)
            relation = replay_relation(source)
            materialize(replay, relation, schema, snapshot_rows(before))
            snapshots.append((relation, schema, after))
            keys = sorted(before.keys() | after.keys(),
                          key=lambda key: canonical([portable(value) for value in key]))
            for key in keys:
                old, new = before.get(key), after.get(key)
                if old != new:
                    pending.append((source, key, old, new))
                    if len(pending) > MAX_CHANGES:
                        raise Unsupported(f"Found more than {MAX_CHANGES} changed keys")
        original.execute("COMMIT")
        cutoff_result = stable_result(replay, query)
        for relation, schema, snapshot in snapshots:
            replay.execute(f"DELETE FROM {qualified(relation)}")
            insert(replay, relation, len(schema), snapshot_rows(snapshot))
        audit_result = stable_result(replay, query)
        match_schema(cutoff_result, audit_result)
        changes = []
        change_bytes = 0
        for source, key, old, new in pending:
            witness = evaluate_reversion(replay, query, [(source, key, old, new)])
            delta = witness_delta(audit_result, witness)
            change = {
                "source": source["name"],
                "key": dict(zip(source["keys"], map(portable, key))),
                "cutoff_revision": describe_revision(old, source["columns"]),
                "audit_revision": describe_revision(new, source["columns"]),
                "witness_changes_output": delta is not None,
                "witness_delta": delta,
            }
            change_bytes += len(canonical(change))
            if change_bytes > MAX_CHANGE_BYTES:
                raise Unsupported(f"Revision and witness evidence exceeds the {MAX_CHANGE_BYTES}-byte limit")
            changes.append(change)
        if group_budget:
            report["group_search"] = group_search(
                replay, query, audit_result, pending, changes,
                group_budget, group_max_size, change_bytes,
            )
    changed = canonical(cutoff_result) != canonical(audit_result)
    matched = reference_match(reference, cutoff_result, audit_result)
    report.update(status="changed" if changed else "unchanged", cutoff_result=cutoff_result,
                  audit_result=audit_result, changes=changes, reference=matched)
    if matched is not None and not matched["matches_cutoff"]:
        report.update(status="indeterminate", reason="Independent reference disagrees with cutoff replay")
    return report
