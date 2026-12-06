import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from examples.dbt_duckdb.demo import AUDIT, CUTOFF, prepare
from known_at_sql.engine import Unsupported, audit, mapped_schemas


SQL = (b'SELECT sum(f.qty * d.multiplier) FROM "warehouse"."facts"."inventory" f '
       b'JOIN "warehouse"."dims"."inventory" d USING (sku)')


class QualifiedReplay(unittest.TestCase):
    def test_qualified_snapshots_and_locked_settings(self):
        sql = (SQL.replace(b" FROM ", b", current_setting('enable_external_access'), "
                          b"current_setting('autoinstall_known_extensions'), "
                          b"current_setting('autoload_known_extensions'), "
                          b"current_setting('lock_configuration') FROM "))
        with TemporaryDirectory() as directory:
            database, manifest = prepare(Path(directory))
            before = database.read_bytes()
            report = audit(database, manifest, sql, CUTOFF, AUDIT)
            self.assertEqual(report["status"], "changed")
            self.assertEqual(report["sql_sha256"], hashlib.sha256(sql).hexdigest())
            self.assertEqual(report["cutoff_result"]["rows"], [[30, False, False, False, True]])
            self.assertEqual(report["audit_result"]["rows"], [[92, False, False, False, True]])
            self.assertEqual(database.read_bytes(), before)
            manifest["sources"][1]["retained_from"] = "2025-02-02T10:00:00Z"
            report = audit(database, manifest, sql, CUTOFF, AUDIT)
            self.assertEqual(report["status"], "indeterminate")
            self.assertNotIn("cutoff_result", report)

    def test_case_insensitive_collisions_and_reserved_catalogs(self):
        with self.assertRaisesRegex(Unsupported, "Duplicate replay relation"):
            mapped_schemas([{"relation": ["warehouse", "facts", "inventory"]},
                            {"relation": ["Warehouse", "FACTS", "Inventory"]}])
        for relation in (["memory", "main", "inventory"], ["warehouse", "pg_catalog", "inventory"],
                         "warehouse.facts.inventory", ["warehouse", "facts"]):
            with self.subTest(relation=relation), self.assertRaises(Unsupported):
                mapped_schemas([{"relation": relation}])

    def test_namespace_caps(self):
        catalogs = [{"relation": [f"catalog_{i}", "facts", "inventory"]} for i in range(5)]
        schemas = [{"relation": ["warehouse", f"schema_{i}", "inventory"]} for i in range(9)]
        for sources in (catalogs, schemas):
            with self.subTest(count=len(sources)), self.assertRaisesRegex(Unsupported, "catalogs and"):
                mapped_schemas(sources)
