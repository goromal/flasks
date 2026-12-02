"""CLI client that reports Tester usage to the tactical server.

Counts exam results whose taken_at falls on the report day (yesterday by
default, in local time) and submits the result to the "Lifelong learning"
question of the "Well-Roundedness" survey as full credit. Days without a
completed exam submit nothing, so they keep whatever the manual survey says
(including unanswered). The tactical server keeps the highest result per
day, so a manual survey answer is never lowered by this report.

Stateless: re-running for the same day recomputes and resubmits the same
result, so manual runs cannot mis-credit or consume anything.
"""

import sys
import sqlite3
import asyncio
import argparse
import datetime

from grpc import aio
from aapis.tactical.v1 import tactical_pb2_grpc, tactical_pb2

SURVEY_NAME = "Well-Roundedness"
QUESTION_NAME = "Lifelong learning"

# Matches tester.now_str(); fixed-width, so string comparison orders by time.
TAKEN_AT_FMT = "%Y-%m-%d %H:%M:%S UTC"


def _local_day_utc_bounds(day):
    """Return the UTC bounds [start, end) of a local calendar day, formatted
    like the taken_at strings stored in the results table."""
    start_local = datetime.datetime.combine(day, datetime.time.min).astimezone()
    end_local = start_local + datetime.timedelta(days=1)
    to_utc = lambda dt: dt.astimezone(datetime.timezone.utc).strftime(TAKEN_AT_FMT)
    return to_utc(start_local), to_utc(end_local)


def _count_results_on(db_path, day):
    start, end = _local_day_utc_bounds(day)
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return db.execute(
            "SELECT COUNT(*) FROM results WHERE taken_at >= ? AND taken_at < ?",
            (start, end),
        ).fetchone()[0]
    finally:
        db.close()


async def _submit(port, date):
    async with aio.insecure_channel(f"localhost:{port}") as channel:
        stub = tactical_pb2_grpc.TacticalServiceStub(channel)
        response = await stub.SubmitSurveyResult(
            tactical_pb2.SubmitSurveyResultRequest(
                result=tactical_pb2.SurveyResult(
                    year=date.year,
                    month=date.month,
                    day=date.day,
                    survey_name=SURVEY_NAME,
                    results=[
                        tactical_pb2.SurveyQuestionResult(
                            question_name=QUESTION_NAME,
                            result=tactical_pb2.SurveyQuestionResultType.SURVEY_QUESTION_RESULT_TYPE_FULL_CREDIT,
                        )
                    ],
                )
            )
        )
    return response.success


def main():
    parser = argparse.ArgumentParser(
        description="Report Tester exam activity to the tactical server"
    )
    parser.add_argument("--db-path", type=str, required=True)
    parser.add_argument("--tactical-port", type=int, default=60060)
    parser.add_argument(
        "--report-date",
        type=str,
        default=None,
        help="Local date (YYYY-MM-DD) to report for; defaults to yesterday",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.report_date is not None:
        report_date = datetime.date.fromisoformat(args.report_date)
    else:
        report_date = datetime.date.today() - datetime.timedelta(days=1)

    count = _count_results_on(args.db_path, report_date)
    print(f"{count} exam(s) completed on {report_date.isoformat()}")
    if count == 0:
        print("Nothing to report.")
        return
    print("Reporting full credit.")
    if args.dry_run:
        print("Dry run; not submitting.")
        return

    try:
        success = asyncio.run(_submit(args.tactical_port, report_date))
    except Exception as e:
        print(f"Failed to reach tactical server on port {args.tactical_port}: {e}")
        sys.exit(1)
    if not success:
        print("Tactical server rejected the survey result")
        sys.exit(1)
