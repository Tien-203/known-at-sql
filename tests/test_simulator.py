"""Run the installed entry point on the known-truth synthetic suite."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import duckdb

from simulator.generate import INCIDENTS, generate
from simulator.manual import manual_audit


EXIT = {"unchanged": 0, "changed": 1, "indeterminate": 2, "unsupported": 3}


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def audit_command(folder, truth, report, reference=True):
    command = [
        sys.executable, "-m", "known_at_sql", "audit",
        "--db", str(folder / "incident.duckdb"),
        "--manifest", str(folder / "manifest.json"),
        "--sql", str(folder / "feature.sql"),
        "--cutoff", truth["cutoff"], "--as-of", truth["as_of"],
        "--out", str(report), "--trust-local-inputs",
    ]
    if reference:
        command.extend(["--reference", str(folder / "reference.json")])
    return command


def changes_with_keys(changes):
    return {(change["source"], tuple(change["key"].values())): change for change in changes}


def logical_contents(folder):
    with duckdb.connect(str(folder / "incident.duckdb"), read_only=True) as db:
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
            for table in ("orders_ledger", "memberships_ledger", "tier_weights")
        }


def metadata(revision):
    if revision is None:
        return None
    return [revision[name] for name in ("revision", "available_at", "deleted")]


class SyntheticEvaluation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        cls.fixtures = cls.root / "incidents"
        # Check fixture generation through the public demo entry point.
        completed = subprocess.run(
            [sys.executable, "-m", "simulator", "--out", str(cls.fixtures), "--seed", "13"],
            capture_output=True, text=True, timeout=60, check=False,
        )
        if completed.returncode:
            raise RuntimeError(completed.stdout + completed.stderr)

    def test_same_feature_sql_in_every_fixture(self):
        digests = {
            hashlib.sha256((self.fixtures / name / "feature.sql").read_bytes()).hexdigest()
            for name in INCIDENTS
        }
        self.assertEqual(len(digests), 1)

    def test_audit_against_fixed_truth_and_manual_baseline(self):
        for name in INCIDENTS:
            with self.subTest(incident=name):
                folder = self.fixtures / name
                truth = load_json(folder / "truth.json")
                baseline = manual_audit(folder)
                report_path = self.root / f"{name}.json"
                completed = subprocess.run(
                    audit_command(folder, truth, report_path),
                    capture_output=True, text=True, timeout=60, check=False,
                )
                self.assertEqual(completed.returncode, EXIT[truth["status"]], completed.stdout + completed.stderr)
                report = load_json(report_path)
                self.assertEqual(report["status"], truth["status"])
                self.assertEqual(baseline["status"], truth["status"])
                if truth["status"] == "indeterminate":
                    continue
                for point in ("cutoff", "audit"):
                    expected = [["demo_customer", truth[f"{point}_feature"]]]
                    self.assertEqual(report[f"{point}_result"]["columns"], ["customer_id", "feature_value"])
                    self.assertEqual(report[f"{point}_result"]["rows"], expected)
                    self.assertEqual(baseline[f"{point}_rows"], expected)
                self.assertTrue(report["reference"]["matches_cutoff"])
                self.assertEqual(
                    report["reference"]["matches_audit"], truth["status"] == "unchanged",
                )
                expected_changes = {
                    (source, (key,)): (before, after)
                    for source, key, before, after in truth["evidence"]
                }
                actual_changes = changes_with_keys(report["changes"])
                baseline_changes = changes_with_keys(baseline["changes"])
                self.assertEqual(actual_changes.keys(), expected_changes.keys())
                self.assertEqual(baseline_changes.keys(), expected_changes.keys())
                for key, (before, after) in expected_changes.items():
                    actual = actual_changes[key]
                    self.assertEqual(metadata(actual["cutoff_revision"]), before)
                    self.assertEqual(metadata(actual["audit_revision"]), after)
                    for field in ("cutoff_revision", "audit_revision"):
                        self.assertEqual(actual[field], baseline_changes[key][field])
                if name in {"late_insert", "late_correction", "late_delete", "equal_availability",
                            "offset_boundary", "joined_changes", "offsetting_changes"}:
                    self.assertTrue(all(row["witness_changes_output"] for row in actual_changes.values()))
                if name == "irrelevant_late_row":
                    self.assertFalse(actual_changes[("orders", ("unpaid",))]["witness_changes_output"])

    def test_reference_is_optional(self):
        folder = self.fixtures / "late_insert"
        truth = load_json(folder / "truth.json")
        report_path = self.root / "no-reference.json"
        completed = subprocess.run(
            audit_command(folder, truth, report_path, reference=False),
            capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(completed.returncode, 1, completed.stdout + completed.stderr)
        report = load_json(report_path)
        self.assertIsNone(report["reference"])
        self.assertEqual(report["cutoff_result"]["rows"], [["demo_customer", 30]])
        self.assertEqual(report["audit_result"]["rows"], [["demo_customer", 46]])

    def test_seed_reproduces_data_and_evidence(self):
        roots = [self.root / "seed-a", self.root / "seed-b"]
        for root in roots:
            generate(root, seed=82, background=3)
        for name in INCIDENTS:
            first, second = (root / name for root in roots)
            for filename in ("feature.sql", "manifest.json", "reference.json", "truth.json"):
                self.assertEqual((first / filename).read_bytes(), (second / filename).read_bytes())
            self.assertEqual(logical_contents(first), logical_contents(second))
            self.assertEqual(manual_audit(first), manual_audit(second))


if __name__ == "__main__":
    unittest.main()
