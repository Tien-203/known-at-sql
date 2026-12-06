"""Exercise the documented CLI trust and input boundary."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from simulator.generate import generate


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        generate(cls.root / "cases", background=0)
        cls.case = cls.root / "cases" / "late_insert"
        cls.truth = json.loads((cls.case / "truth.json").read_bytes())

    def audit(self, name, text, *, trust=True, cutoff=None):
        query = self.root / f"{name}.sql"
        output = self.root / f"{name}.json"
        query.write_text(text, encoding="utf-8")
        command = [
            sys.executable, "-B", "-m", "known_at_sql", "audit",
            "--db", str(self.case / "incident.duckdb"),
            "--manifest", str(self.case / "manifest.json"),
            "--sql", str(query), "--out", str(output),
            "--cutoff", cutoff or self.truth["cutoff"], "--as-of", self.truth["as_of"],
        ]
        if trust:
            command.append("--trust-local-inputs")
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=30)
        return result, json.loads(output.read_bytes()) if output.is_file() else None

    def test_trust_flag_is_required(self):
        result, report = self.audit("untrusted", "SELECT 1", trust=False)
        self.assertEqual(result.returncode, 3)
        self.assertIsNone(report)

    def test_non_select_and_multiple_statements_are_rejected(self):
        for name, query in (("mutation", "CREATE TABLE unused (x INTEGER)"),
                            ("multiple", "SELECT 1; SELECT 2")):
            with self.subTest(name=name):
                result, report = self.audit(name, query)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(report["status"], "unsupported")

    def test_session_settings(self):
        query = """SELECT current_setting('enable_external_access'),
                         current_setting('autoinstall_known_extensions'),
                         current_setting('autoload_known_extensions'),
                         current_setting('lock_configuration'),
                         current_setting('TimeZone')"""
        result, report = self.audit("session_settings", query)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["cutoff_result"]["rows"], [[False, False, False, True, "UTC"]])

    def test_excess_fraction_is_rejected(self):
        result, report = self.audit("fraction", "SELECT 1", cutoff="2025-02-02T09:00:00.0000001Z")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(report["status"], "unsupported")


class JsonHandling(unittest.TestCase):
    def test_decoder_recursion_maps_to_unsupported(self):
        from unittest.mock import patch

        from known_at_sql.__main__ import read_json
        from known_at_sql.engine import Unsupported

        with TemporaryDirectory() as directory:
            data = Path(directory) / "input.json"
            data.write_text("{}", encoding="utf-8")
            with patch("known_at_sql.__main__.json.loads", side_effect=RecursionError):
                with self.assertRaisesRegex(Unsupported, "JSON nesting is too deep"):
                    read_json(data)
