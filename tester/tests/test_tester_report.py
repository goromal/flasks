import datetime
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

import tester_report


def _store(db_path, *taken_at):
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE IF NOT EXISTS results (id INTEGER PRIMARY KEY,"
               " exam_id INTEGER, taken_at TEXT, score REAL, details TEXT)")
    db.executemany("INSERT INTO results (exam_id, taken_at, score, details)"
                   " VALUES (1, ?, 0.5, '[]')", [(t,) for t in taken_at])
    db.commit()
    db.close()


class TesterReport(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "tester.db")

    def tearDown(self):
        if self._tz is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = self._tz
        time.tzset()
        self._tmp.cleanup()

    def run_main(self, *argv):
        with mock.patch.object(sys, "argv", ["tester-report", "--db-path", self.db, *argv]), \
             mock.patch.object(tester_report, "_submit", mock.AsyncMock(return_value=True)) as submit:
            tester_report.main()
        return submit

    def test_counts_by_local_day(self):
        # PST is UTC-8: 2026-12-01 local spans 08:00 UTC Dec 1 to 08:00 UTC Dec 2.
        _store(self.db,
               "2026-12-01 07:59:59 UTC",  # Nov 30 local
               "2026-12-01 08:00:00 UTC",
               "2026-12-02 07:59:59 UTC",
               "2026-12-02 08:00:00 UTC")  # Dec 2 local
        day = datetime.date(2026, 12, 1)
        self.assertEqual(tester_report._count_results_on(self.db, day), 2)

    def test_completed_exam_submits_full_credit(self):
        _store(self.db, "2026-12-01 20:00:00 UTC")
        submit = self.run_main("--report-date", "2026-12-01")
        submit.assert_awaited_once_with(60060, datetime.date(2026, 12, 1))

    def test_idle_day_submits_nothing(self):
        _store(self.db, "2026-11-01 20:00:00 UTC")
        submit = self.run_main("--report-date", "2026-12-01")
        submit.assert_not_awaited()

    def test_dry_run_submits_nothing(self):
        _store(self.db, "2026-12-01 20:00:00 UTC")
        submit = self.run_main("--report-date", "2026-12-01", "--dry-run")
        submit.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
