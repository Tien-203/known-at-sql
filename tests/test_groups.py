"""CLI checks for bounded, audit-context group attribution."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import duckdb


CUTOFF = "2025-02-02T09:00:00Z"
AUDIT = "2025-02-02T12:00:00Z"
LATE = "2025-02-02T11:40:00Z"
PAIR = "SELECT CASE WHEN a.value + b.value = 0 THEN 30 ELSE 46 END AS feature FROM a JOIN b USING (id)"
NON_MONOTONE = """
SELECT CASE WHEN a.value + b.value + c.value = 1 THEN 10 ELSE 0 END AS feature
FROM a JOIN b USING (id) JOIN c USING (id)
"""
OFFSETS = "SELECT a.value - b.value AS feature FROM a JOIN b USING (id)"


class Groups(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.database = cls.root / "sources.duckdb"
        with duckdb.connect(str(cls.database)) as db:
            for name in "abc":
                db.execute(
                    f"CREATE TABLE {name}_history (id INTEGER, value INTEGER, revision INTEGER, "
                    "available_at TIMESTAMPTZ, deleted BOOLEAN)"
                )
                db.execute(f"INSERT INTO {name}_history VALUES (1, 0, 1, ?, false), (1, 1, 2, ?, false)",
                           [CUTOFF, LATE])

    def run_audit(self, sql, *, source_names="ab", options=(), expected=1, label="audit", relations=None):
        manifest = self.root / f"{label}-manifest.json"
        manifest.write_text(json.dumps({
            "sources": [{"name": name, "ledger": f"{name}_history", "keys": ["id"], "columns": ["id", "value"],
                         "retained_from": CUTOFF, "retained_through": AUDIT,
                         **({"relation": relations[name]} if relations else {})} for name in source_names],
            "static_tables": [],
        }), encoding="utf-8")
        query = self.root / f"{label}.sql"
        query.write_bytes(sql.replace("\n", "\r\n").encode("utf-8"))
        output = self.root / f"{label}-evidence.json"
        process = subprocess.run(
            [sys.executable, "-B", "-m", "known_at_sql", "audit", "--db", str(self.database),
             "--manifest", str(manifest), "--sql", str(query), "--cutoff", CUTOFF, "--as-of", AUDIT,
             "--out", str(output), "--trust-local-inputs", *options],
            capture_output=True, text=True, check=False, timeout=45,
        )
        self.assertEqual(process.returncode, expected, process.stdout + process.stderr)
        raw = output.read_bytes()
        report = json.loads(raw)
        self.assertEqual(report["sql_sha256"], hashlib.sha256(query.read_bytes()).hexdigest())
        return report, raw

    def test_default_off_keeps_legacy_report_and_group_proves_interaction(self):
        old, _ = self.run_audit(PAIR, label="legacy")
        self.assertNotIn("group_search", old)
        self.assertEqual(old["cutoff_result"]["rows"], [[30]])
        self.assertEqual(old["audit_result"]["rows"], [[46]])
        self.assertEqual([row["witness_changes_output"] for row in old["changes"]], [False, False])
        report, bytes_before = self.run_audit(PAIR, options=("--group-budget", "1", "--group-max-size", "2"))
        search = report.pop("group_search")
        self.assertEqual(report, old)
        self.assertEqual((search["tested"], search["pruned"], search["total_candidates"]), (1, 0, 1))
        self.assertTrue(search["complete"])
        witness, = search["witnesses"]
        members = [report["changes"][i] for i in witness["change_indices"]]
        self.assertEqual([member["source"] for member in members], ["a", "b"])
        self.assertEqual([member["audit_revision"]["revision"] for member in members], [2, 2])
        self.assertEqual([member["audit_revision"]["available_at"] for member in members],
                         ["2025-02-02T11:40:00+00:00"] * 2)
        self.assertEqual(witness["witness_delta"]["added_sample"], [[30]])
        self.assertEqual(witness["witness_delta"]["removed_sample"], [[46]])
        _, bytes_after = self.run_audit(PAIR, options=("--group-budget", "1", "--group-max-size", "2"))
        self.assertEqual(bytes_after, bytes_before)

    def test_budget_and_non_monotonicity(self):
        partial, _ = self.run_audit(
            NON_MONOTONE, source_names="abc", options=("--group-budget", "1"), expected=0, label="partial",
        )
        complete, _ = self.run_audit(
            NON_MONOTONE, source_names="abc", options=("--group-budget", "3"), expected=0, label="complete",
        )
        first = partial["group_search"]
        full = complete["group_search"]
        self.assertFalse(first["complete"])
        self.assertEqual((first["tested"], first["total_candidates"]), (1, 4))
        self.assertEqual(first["witnesses"][0]["change_indices"], [0, 1])
        self.assertTrue(full["complete"])
        self.assertEqual((full["tested"], full["pruned"], full["total_candidates"]), (3, 1, 4))
        self.assertEqual([w["change_indices"] for w in full["witnesses"]], [[0, 1], [0, 2], [1, 2]])
        self.assertEqual(complete["cutoff_result"]["rows"], [[0]])
        self.assertEqual(complete["audit_result"]["rows"], [[0]])
        self.assertTrue(all(w["witness_delta"]["added_sample"] == [[10]] for w in full["witnesses"]))

    def test_offsetting_single_witnesses_make_pair_nonminimal(self):
        report, _ = self.run_audit(OFFSETS, options=("--group-budget", "1"), expected=0, label="offsets")
        self.assertEqual(report["cutoff_result"]["rows"], [[0]])
        self.assertEqual(report["audit_result"]["rows"], [[0]])
        self.assertTrue(all(change["witness_changes_output"] for change in report["changes"]))
        search = report["group_search"]
        self.assertTrue(search["complete"])
        self.assertEqual((search["tested"], search["pruned"], search["total_candidates"]), (0, 1, 1))
        self.assertEqual(search["witnesses"], [])

    def test_qualified_groups_keep_rollback_and_report_cross_catalog_skips(self):
        for second_catalog in ("warehouse", "secondary"):
            with self.subTest(second_catalog=second_catalog):
                names = {"a": ["warehouse", "facts", "inventory"],
                         "b": [second_catalog, "dims", "inventory"]}
                sql = PAIR.replace("FROM a JOIN b", f"FROM warehouse.facts.inventory a "
                                   f"JOIN {second_catalog}.dims.inventory b")
                report, _ = self.run_audit(sql, relations=names, options=("--group-budget", "1"),
                                           label=second_catalog)
                self.assertEqual(report["cutoff_result"]["rows"], [[30]])
                self.assertEqual(report["audit_result"]["rows"], [[46]])
                search = report["group_search"]
                if second_catalog == "warehouse":
                    self.assertTrue(search["complete"])
                    self.assertEqual(search["tested"], 1)
                    self.assertEqual(search["witnesses"][0]["change_indices"], [0, 1])
                    self.assertEqual(search["witnesses"][0]["witness_delta"]["added_sample"], [[30]])
                else:
                    self.assertFalse(search["complete"])
                    self.assertEqual(search["tested"], 0)
                    self.assertEqual(search["skipped_cross_catalog"], 1)
                    self.assertEqual(search["witnesses"], [])
