import argparse
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("hw6", Path(__file__).resolve().parents[1] / "scripts/run.py")
hw6 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw6)

HEADER = "VendorID,tpep_pickup_datetime,PULocationID,trip_distance,total_amount,note"
ROW = '1,2024-01-01 10:23:15,161.0,2.4,14.31,"comment, quoted\nand multiline"'
ZONE = {"id": "LocationID", "borough": "Borough", "name": "Zone"}


class RunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.csv = self.root / "taxi_small.csv"
        self.csv.write_text(HEADER + "\n" + ROW + "\n", encoding="utf-8")
        self.team = self.root / "team07"
        self.team.mkdir()
        self.args = argparse.Namespace(team="team07", suffix="ivanov", csv=self.csv,
                                       expected_rows=1, columns=None, gpfdist_host="gp.local",
                                       gpfdist_port=8081, db_host=None, replace=False)

    def test_header_and_multiline_csv_count(self):
        fields, core, count = hw6.inspect_csv(self.csv)
        self.assertEqual(len(fields), 6)
        self.assertEqual(core["pickup_zone_id"], "pulocationid")
        self.assertEqual(count, 1)
        self.csv.write_text(ROW, encoding="utf-8")
        self.assertEqual(hw6.inspect_csv(self.csv, HEADER)[2], 1)

    def test_bad_rows_are_rejected(self):
        for row in ("1,2024-01-01,33,12", "1,2024-01-01,161.3,1,1,note"):
            with self.subTest(row=row):
                self.csv.write_text(HEADER + "\n" + row, encoding="utf-8")
                with self.assertRaises(ValueError):
                    hw6.inspect_csv(self.csv)

    def test_rendered_identifiers_and_refresh_scope(self):
        fields, core, count = hw6.inspect_csv(self.csv)
        sql = hw6.render_sql("team07", "ivanov", fields, core, ZONE,
                             "gpfdist://server:8081/team07/file.csv", count, True, True)
        self.assertIn('DROP TABLE IF EXISTS "team07"."team07_ivanov_daily";', sql)
        self.assertIn('CREATE READABLE EXTERNAL TABLE "team07"."team07_ivanov_ext"', sql)
        self.assertIn('z."LocationID"', sql)
        self.assertIn("FORMAT 'CSV' (HEADER)", sql)
        self.assertNotRegex(sql, r"@[A-Z_]+@")
        with self.assertRaises(ValueError):
            hw6.namespace("public", None)

    def test_connection_mismatch_stops(self):
        with patch.object(hw6, "probe", return_value="team99/idp"):
            with self.assertRaises(ValueError):
                hw6.find_connection("team07", None)

    def with_fake_database(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(hw6, "GPFDIST_ROOT", self.root))
        stack.enter_context(patch.object(hw6, "ROOT", self.root))
        stack.enter_context(patch.object(hw6, "find_connection", return_value=["psql"]))
        stack.enter_context(patch.object(hw6, "discover_zone", return_value=ZONE))
        return stack

    def test_successful_run_removes_only_its_csv_and_updates_report(self):
        # Synthetic evidence, not a Cloudberry execution.
        sibling = self.team / "keep.csv"
        sibling.touch()
        with self.csv.open("a", encoding="utf-8") as file:
            file.write(ROW + "\n")
        self.args.expected_rows = 2
        daily = {"pickup_day": "2024-01-01", "trips": 2, "revenue_usd": 28.62, "avg_distance_mi": 2.4}
        results = {
            "SESSION": {"db_user": "team07", "database": "idp"},
            "COUNTS": {"external_rows": 2, "internal_rows": 2},
            "SEGMENTS": [{"segment": 0, "rows": 1}, {"segment": 1, "rows": 1}],
            "JOIN": {"matched": 2, "unmatched": 0},
            "HOURS": [dict(((k, v) for k, v in daily.items() if k != "pickup_day"), pickup_hour=10)],
            "ZONES": [{"borough": "Manhattan", "zone": "Sample", "trips": 2, "revenue_usd": 28.62}],
            "DAILY": [daily], "EXTERNAL": True, "COMMITTED": True,
        }

        def fake_psql(command, prepared, log):
            self.assertEqual(len(list(self.team.glob("team07_hw6_*.csv"))), 1)
            log.write_text("".join(f"HW6_{key} {json.dumps(value, indent=2)}\n" for key, value in results.items()))

        with self.with_fake_database() as stack:
            stack.enter_context(patch.object(hw6, "stream_sql", side_effect=fake_psql))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            hw6.run(self.args)
        self.assertEqual(list(self.team.iterdir()), [sibling])
        self.assertIn("Manhattan", (self.root / "evidence/RESULTS.md").read_text())

    def test_failed_psql_run_removes_staged_csv_and_keeps_previous_report(self):
        previous = self.root / "evidence/RESULTS.md"
        previous.parent.mkdir()
        previous.write_text("old report")
        with self.with_fake_database() as stack:
            stack.enter_context(patch.object(hw6, "stream_sql", side_effect=RuntimeError("test SQL failure")))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            with self.assertRaisesRegex(RuntimeError, "test SQL failure"):
                hw6.run(self.args)
        self.assertEqual(list(self.team.iterdir()), [])
        self.assertTrue(self.csv.exists())
        self.assertEqual(previous.read_text(), "old report")

    def test_log_without_commit_is_rejected(self):
        log = self.root / "psql.log"
        log.write_text("HW6_COUNTS {}\nHW6_EXTERNAL true\n")
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            hw6.read_markers(log)


if __name__ == "__main__":
    unittest.main()
