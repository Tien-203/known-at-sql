"""Generate deterministic, fictional point-in-time incidents for the auditor."""

import argparse
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path

import duckdb


START = "2025-02-01T00:00:00+00:00"
END = "2025-02-03T00:00:00+00:00"
EARLY = "2025-02-02T07:30:00+00:00"
LATE = "2025-02-02T11:40:00+00:00"
CUTOFF = "2025-02-02T09:00:00+00:00"
AS_OF = "2025-02-02T12:00:00+00:00"
EVENT = "2025-02-02T07:00:00+00:00"

FEATURE_SQL = """WITH activity AS (
    SELECT o.customer_id, SUM(o.amount_cents) AS revenue
    FROM orders o
    WHERE o.paid
      AND o.event_at >= TIMESTAMPTZ '2025-02-02 00:00:00+00'
      AND o.event_at < TIMESTAMPTZ '2025-02-02 08:00:00+00'
    GROUP BY o.customer_id
), weighted AS (
    SELECT a.customer_id, a.revenue * w.weight AS weighted_revenue
    FROM activity a
    JOIN memberships m ON a.customer_id = m.customer_id
    JOIN tier_weights w ON m.tier = w.tier
)
SELECT customer_id, weighted_revenue AS feature_value
FROM weighted
WHERE customer_id = 'demo_customer'
"""

SOURCES = {
    "orders": {
        "key": "order_id",
        "schema": (
            ("order_id", "VARCHAR"),
            ("customer_id", "VARCHAR"),
            ("event_at", "TIMESTAMPTZ"),
            ("amount_cents", "INTEGER"),
            ("paid", "BOOLEAN"),
        ),
    },
    "memberships": {
        "key": "customer_id",
        "schema": (("customer_id", "VARCHAR"), ("tier", "VARCHAR")),
    },
}


def order(key, amount, revision=1, available=EARLY, deleted=False, paid=True):
    return (key, "demo_customer", EVENT, amount, paid, revision, available, deleted)


REGULAR = ("demo_customer", "regular", 1, EARLY, False)
PREMIUM = ("demo_customer", "premium", 2, LATE, False)


@dataclass(frozen=True)
class Incident:
    orders: tuple
    expected: tuple
    explanation: str
    memberships: tuple = (REGULAR,)
    cutoff: str = CUTOFF
    retain_from: str = START
    evidence: tuple = ()
    status: str = "changed"


def witness(source, key, before, after):
    """Encode independent expectations for selected revisions and availability."""
    return (source, key, before, after)


INCIDENTS = {
    "late_insert": Incident(
        (order("base", 30), order("late", 16, available=LATE)),
        (30, 46),
        "A prior event first became available at 11:40 and adds 16 to the aggregate.",
        evidence=(witness("orders", "late", None, (1, LATE, False)),),
    ),
    "late_correction": Incident(
        (order("base", 30), order("base", 46, 2, LATE)),
        (30, 46),
        "A same-event-time revision corrects the amount after cutoff.",
        evidence=(witness("orders", "base", (1, EARLY, False), (2, LATE, False)),),
    ),
    "late_delete": Incident(
        (order("base", 30), order("removed", 16), order("removed", 16, 2, LATE, True)),
        (46, 30),
        "A newly available tombstone removes an earlier order from the aggregate.",
        evidence=(witness("orders", "removed", (1, EARLY, False), (2, LATE, True)),),
    ),
    "equal_availability": Incident(
        (order("base", 30), order("base", 40, 2, LATE), order("base", 46, 3, LATE)),
        (30, 46),
        "Two revisions share availability, and the larger revision must win the tie.",
        evidence=(witness("orders", "base", (1, EARLY, False), (3, LATE, False)),),
    ),
    "offset_boundary": Incident(
        (
            order("base", 30, available="2025-02-02T03:00:00-05:00"),
            order("later", 16, available="2025-02-02T03:00:01-05:00"),
        ),
        (30, 46),
        "The first timestamp equals the offset cutoff and the second exceeds it by one second.",
        cutoff="2025-02-02T09:00:00+01:00",
        evidence=(witness("orders", "later", None, (1, "2025-02-02T08:00:01+00:00", False)),),
    ),
    "joined_changes": Incident(
        (order("base", 30), order("base", 46, 2, LATE)),
        (30, 92),
        "An order correction and a membership change both affect the joined weighted sum.",
        memberships=(REGULAR, PREMIUM),
        evidence=(
            witness("orders", "base", (1, EARLY, False), (2, LATE, False)),
            witness("memberships", "demo_customer", (1, EARLY, False), (2, LATE, False)),
        ),
    ),
    "offsetting_changes": Incident(
        (order("a", 14), order("b", 16), order("a", 18, 2, LATE), order("b", 12, 2, LATE)),
        (30, 30),
        "Two visible row changes cancel in the sum.",
        evidence=(
            witness("orders", "a", (1, EARLY, False), (2, LATE, False)),
            witness("orders", "b", (1, EARLY, False), (2, LATE, False)),
        ),
        status="unchanged",
    ),
    "irrelevant_late_row": Incident(
        (order("base", 30), order("unpaid", 16, available=LATE, paid=False)),
        (30, 30),
        "The unpaid row is visible at audit time but filtered out by the feature SQL.",
        evidence=(witness("orders", "unpaid", None, (1, LATE, False)),),
        status="unchanged",
    ),
    "stable": Incident(
        (order("base", 30),),
        (30, 30),
        "No revision affecting the snapshots is present.",
        status="unchanged",
    ),
    "incomplete_history": Incident(
        (order("base", 46, 2, LATE),),
        (30, None),
        "The older source revision is absent and the orders retention begins after cutoff.",
        retain_from="2025-02-02T10:00:00+00:00",
        status="indeterminate",
    ),
}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def create_incident(folder, incident, seed, background):
    folder.mkdir()
    manifest = {"sources": [], "static_tables": ["tier_weights"]}
    with duckdb.connect(str(folder / "incident.duckdb")) as db:
        db.execute("SET TimeZone = 'UTC'")
        db.execute("BEGIN TRANSACTION")
        db.execute("CREATE TABLE tier_weights (tier VARCHAR, weight INTEGER)")
        db.execute("INSERT INTO tier_weights VALUES ('regular', 1), ('premium', 2)")
        for logical, spec in SOURCES.items():
            schema = spec["schema"]
            ledger = f"{logical}_ledger"
            fields = ", ".join(f"{name} {kind}" for name, kind in schema)
            db.execute(f"""CREATE TABLE {ledger} ({fields},
                revision BIGINT, available_at TIMESTAMPTZ, deleted BOOLEAN)""")
            rows = list(getattr(incident, logical))
            for index in range(background):
                customer = f"background_{index:05d}"
                if logical == "orders":
                    first_amount = 1 + ((seed * 101 + index * 11) % 997)
                    rows.append((f"order_{index:05d}", customer, EVENT, first_amount,
                                 index % 7 != 0, 1, EARLY, False))
                else:
                    tier = "premium" if (seed + index) % 3 == 0 else "regular"
                    rows.append((customer, tier, 1, EARLY, False))
            placeholders = ", ".join(["?"] * len(rows[0]))
            db.executemany(f"INSERT INTO {ledger} VALUES ({placeholders})", rows)
            manifest["sources"].append({
                "name": logical,
                "ledger": ledger,
                "keys": [spec["key"]],
                "columns": [column for column, _ in schema],
                "retained_from": incident.retain_from if logical == "orders" else START,
                "retained_through": END,
            })
        db.execute("COMMIT")

    (folder / "feature.sql").write_bytes(FEATURE_SQL.encode("utf-8"))
    write_json(folder / "manifest.json", manifest)
    write_json(folder / "reference.json", {"rows": [["demo_customer", incident.expected[0]]]})
    write_json(folder / "truth.json", {
        "explanation": incident.explanation,
        "cutoff": incident.cutoff,
        "as_of": AS_OF,
        "status": incident.status,
        "cutoff_feature": incident.expected[0],
        "audit_feature": incident.expected[1],
        "evidence": incident.evidence,
        "seed": seed,
        "background_customers": background,
    })


def generate(out, seed=13, background=128):
    """Populate a new directory. Existing evidence and databases stay untouched."""
    if background < 0:
        raise ValueError("background must be nonnegative")
    out.mkdir(parents=True)
    for name, incident in INCIDENTS.items():
        create_incident(out / name, incident, seed, background)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new output directory")
    parser.add_argument("--seed", type=int, default=13)
    parser.add_argument("--background", type=int, default=128, help="background customers per incident")
    args = parser.parse_args()
    try:
        generate(args.out, args.seed, args.background)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(f"Generated {len(INCIDENTS)} incidents in {args.out}")


if __name__ == "__main__":
    main()
