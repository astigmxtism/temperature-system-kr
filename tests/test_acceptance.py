import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from tempcontrol.admin import backup, initialize
from tempcontrol.domain import (
    InputError,
    Period,
    PeriodKind,
    Profile,
    Status,
    parse_number,
)
from tempcontrol.reports import Reporting
from tempcontrol.repository import Repository, connect
from tempcontrol.temperature import TemperatureControl


class PeriodTests(unittest.TestCase):
    def test_day_week_month_and_arbitrary_dates(self):
        leap = date(2024, 2, 29)
        self.assertEqual(Period.select(PeriodKind.DAY, leap), Period(leap, leap))
        self.assertEqual(Period.select(PeriodKind.WEEK, leap), Period(date(2024, 2, 26), date(2024, 3, 3)))
        self.assertEqual(Period.select(PeriodKind.MONTH, leap), Period(date(2024, 2, 1), leap))
        self.assertEqual(Period.select(PeriodKind.CUSTOM, leap, date(2024, 3, 1)), Period(leap, date(2024, 3, 1)))
        with self.assertRaises(InputError):
            Period.select(PeriodKind.CUSTOM, leap, date(2024, 2, 1))

    def test_bounds_follow_workstation_calendar_across_dst(self):
        day = date(2026, 3, 29)
        a, b = Period(day, day).bounds(ZoneInfo("Europe/Berlin"))
        self.assertEqual(a.date(), day)
        self.assertEqual(b.date(), day + timedelta(days=1))
        self.assertEqual(b.astimezone(UTC) - a.astimezone(UTC), timedelta(hours=23))

    def test_finite_decimal_input(self):
        self.assertEqual(parse_number(" −10,25 ", "value"), Decimal("-10.25"))
        self.assertEqual(parse_number("2.5e1", "value"), Decimal(25))
        for bad in ("", "NaN", "Infinity", "1,2.3", "1e500000", "-1e-500000"):
            with self.subTest(bad=bad), self.assertRaises(InputError):
                parse_number(bad, "value")


@unittest.skipUnless(os.environ.get("TEMPCTRL_TEST_PORT"), "Set TEMPCTRL_TEST_PORT to a separate PostgreSQL 16 instance.")
class PostgresAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.zone = ZoneInfo("Europe/Moscow")
        cls.port = int(os.environ["TEMPCTRL_TEST_PORT"])
        cls.owner = os.environ.get("TEMPCTRL_TEST_DB_USER", "postgres")
        cls.owner_password = os.environ.get("TEMPCTRL_TEST_DB_PASSWORD")
        cls.admin_password = os.environ.get("TEMPCTRL_TEST_ADMIN_PASSWORD", "test-admin-932")
        cls.user_password = "test-user-956"
        initialize(cls.port, cls.owner, cls.owner_password, cls.admin_password)
        cls.admin = cls.open_repository("tc_admin", cls.admin_password)
        token = uuid4().hex[:9]
        cls.operator_name = f"tc_test_op_{token}"
        cls.reporter_name = f"tc_test_rep_{token}"
        cls.admin.save_account(cls.operator_name, Profile.OPERATOR, True, cls.user_password, create=True)
        cls.admin.save_account(cls.reporter_name, Profile.REPORTER, True, cls.user_password, create=True)
        cls.operator = cls.open_repository(cls.operator_name, cls.user_password)
        cls.reporter = cls.open_repository(cls.reporter_name, cls.user_password)
        cls.control = TemperatureControl(cls.operator)
        cls.reporting = Reporting(cls.reporter)

    @classmethod
    def open_repository(cls, name, password):
        engine = connect(name, password, cls.port)
        cls.addClassCleanup(engine.dispose)
        return Repository(engine, cls.zone)

    def room(self, *, configured=True):
        room = self.operator.add_room(f"Склад {uuid4().hex[:12]}")
        if configured:
            self.control.set_threshold(room.id, "25")
        return room

    def test_specification_example_and_excel(self):
        room = self.room()
        existed_before = datetime.now(UTC)
        first, second, third = [self.control.register_reading(room.id, n) for n in ("30", "31", "25")]
        self.assertEqual(len({first.id, second.id, third.id}), 3)
        self.assertEqual([r.status for r in (first, second, third)], ["EXCEEDED", "EXCEEDED", "NORMAL"])
        self.assertEqual(first.case_id, second.case_id)
        self.assertIsNone(third.case_id)
        self.assertGreaterEqual(first.recorded_at, existed_before - timedelta(seconds=1))
        self.assertTrue(all(r.threshold_snapshot == 25 for r in (first, second, third)))
        case, = self.reporter.cases(room.id)
        self.assertEqual((case.started_at, case.ended_at), (first.recorded_at, third.recorded_at))
        day = first.recorded_at.astimezone(self.zone).date()
        last_day = third.recorded_at.astimezone(self.zone).date()
        report = self.reporting.build_report(Period(day, last_day), room.id)
        self.assertEqual((report.readings_count, report.cases_count), (3, 1))
        with TemporaryDirectory() as tmp:
            path = self.reporting.export_xlsx(report, Path(tmp) / "Отчёт.xlsx")
            with path.open("rb") as stream:
                workbook = load_workbook(stream, data_only=True)
                self.assertEqual(workbook.sheetnames, ["Итоги", "Показания", "Случаи превышения"])
                self.assertEqual((workbook["Итоги"]["B6"].value, workbook["Итоги"]["B7"].value), (3, 1))
                values = list(workbook["Показания"].values)
                self.assertEqual([row[4:7] for row in values[1:]], [(25, 25, "Норма"), (31, 25, "Превышение"),
                                                                  (30, 25, "Превышение")])
                self.assertTrue(all(row[2] and row[3] for row in values[1:]))
                workbook.close()

    def test_range_errors_and_historical_threshold(self):
        room = self.room(configured=False)
        with self.assertRaises(InputError):
            self.control.register_reading(room.id, "30")
        with self.assertRaises(InputError):
            self.control.set_threshold(room.id, "51")
        settings = self.control.set_threshold(room.id, "25")
        self.assertEqual((settings.lower_bound, settings.upper_bound), (-50, 50))
        with self.operator.engine.connect() as conn:
            stored = conn.execute(text("SELECT min_temperature, max_temperature, updated_at FROM settings "
                                       "WHERE room_id = :id"), {"id": room.id}).one()
            self.assertEqual(stored, (-50, 50, settings.updated_at))
        self.assertEqual(self.control.register_reading(room.id, "−10").status, Status.NORMAL)
        first = self.control.register_reading(room.id, "30")
        for invalid in ("80", "NaN", "-50,1"):
            with self.subTest(invalid=invalid), self.assertRaises(InputError):
                self.control.register_reading(room.id, invalid)
        self.assertEqual(len(self.operator.history(room_id=room.id)), 2)
        self.assertIsNone(self.operator.cases(room.id)[0].ended_at)
        with self.assertRaises(InputError):
            self.control.set_input_range(room.id, "0", "20")
        self.assertEqual(self.operator.settings(room.id).threshold, 25)
        self.control.configure(room.id, "−20", "70", "35")
        last = self.control.register_reading(room.id, "30")
        new = self.control.register_reading(room.id, "70")
        self.assertEqual((first.threshold_snapshot, last.threshold_snapshot), (25, 35))
        self.assertEqual((last.status, new.status), (Status.NORMAL, Status.EXCEEDED))
        self.assertNotEqual(first.case_id, new.case_id)

    def test_history_filters_and_interval_edges(self):
        room = self.room()
        day = date(2026, 4, 7)
        start, end = Period(day, day).bounds(self.zone)
        timeline = (start - timedelta(minutes=5), start, end - timedelta(seconds=1), end)
        with patch.object(self.operator, "clock", side_effect=timeline):
            a, b, c, d = [self.control.register_reading(room.id, value) for value in ("30", "30", "25", "30")]
        period = Period(day, day)
        self.assertEqual([r.id for r in self.reporter.history(room_id=room.id, period=period)], [c.id, b.id])
        self.assertEqual([r.id for r in self.reporter.history(room_id=room.id, temperature=Decimal(30))], [d.id, b.id, a.id])
        self.assertEqual([r.id for r in self.reporter.history(room_id=room.id, status=Status.NORMAL)], [c.id])
        self.assertEqual([r.id for r in self.reporter.history(room_id=room.id, period=period, temperature=Decimal(30),
                                                             status=Status.EXCEEDED)], [b.id])
        report = self.reporting.build_report(period, room.id)
        self.assertEqual([case.id for case in report.cases], [a.case_id])
        next_report = self.reporting.build_report(Period(day + timedelta(days=1), day + timedelta(days=1)), room.id)
        self.assertEqual((next_report.readings_count, next_report.cases_count), (1, 1))

    def test_open_case_spans_a_period_without_readings(self):
        room = self.room()
        base = datetime(2026, 2, 3, 20, tzinfo=self.zone)
        with patch.object(self.operator, "clock", return_value=base):
            self.control.register_reading(room.id, "35")
        next_day = base.date() + timedelta(days=1)
        report = self.reporting.build_report(Period(next_day, next_day), room.id)
        self.assertEqual((report.readings_count, report.cases_count), (0, 1))
        self.assertIsNone(report.cases[0].ended_at)

    def test_case_closed_at_start_does_not_intersect_period(self):
        room = self.room()
        start = datetime(2026, 2, 3, tzinfo=self.zone)
        with patch.object(self.operator, "clock", side_effect=(start - timedelta(minutes=1), start)):
            self.control.register_reading(room.id, "30")
            self.control.register_reading(room.id, "25")
        report = self.reporting.build_report(Period(start.date(), start.date()), room.id)
        self.assertEqual((report.readings_count, report.cases_count), (1, 0))

    def test_twelve_measurements_create_only_one_case_even_concurrently(self):
        room = self.room()
        with ThreadPoolExecutor(max_workers=6) as executor:
            readings = list(executor.map(lambda _: self.control.register_reading(room.id, "30"), range(12)))
        cases = self.reporter.cases(room.id)
        self.assertEqual(len(cases), 1)
        self.assertEqual({reading.case_id for reading in readings}, {cases[0].id})
        self.assertEqual(len({reading.id for reading in readings}), 12)

    def test_opening_case_rolls_back_if_writing_reading_fails(self):
        room = self.room()

        def fail_reading(_conn, _cursor, stmt, _params, _context, _many):
            if stmt.startswith("INSERT INTO readings"):
                raise RuntimeError("interrupted write")

        event.listen(self.operator.engine, "before_cursor_execute", fail_reading)
        try:
            with self.assertRaisesRegex(RuntimeError, "interrupted write"):
                self.control.register_reading(room.id, "26")
        finally:
            event.remove(self.operator.engine, "before_cursor_execute", fail_reading)
        self.assertEqual(self.reporter.cases(room.id), [])
        self.assertEqual(self.reporter.history(room_id=room.id), [])

    def test_report_consistent_when_measurement_commits_during_build(self):
        room = self.room()
        now = datetime.now(self.zone)
        report_day = Period(now.date(), now.date())

        def write_between_selects(_conn, _cursor, stmt, _params, _context, _many):
            if stmt.startswith("SELECT readings.id"):
                with patch.object(self.operator, "clock", return_value=now):
                    self.control.register_reading(room.id, "38")

        event.listen(self.reporter.engine, "after_cursor_execute", write_between_selects)
        try:
            report = self.reporting.build_report(report_day, room.id)
        finally:
            event.remove(self.reporter.engine, "after_cursor_execute", write_between_selects)
        self.assertEqual((report.readings_count, report.cases_count), (0, 0))
        fresh = self.reporting.build_report(report_day, room.id)
        self.assertEqual((fresh.readings_count, fresh.cases_count), (1, 1))

    def test_database_rejects_inconsistent_reading(self):
        room = self.room()
        with self.assertRaises(DBAPIError) as failure, self.operator.engine.begin() as conn:
            conn.execute(text("INSERT INTO readings (room_id, recorded_at, temperature, threshold_snapshot, status) "
                              "VALUES (:room, clock_timestamp(), 30, 25, 'NORMAL')"), {"room": room.id})
        self.assertEqual(failure.exception.orig.sqlstate, "23514")

    def test_reconnect_reads_persisted_state(self):
        room = self.room()
        reading = self.control.register_reading(room.id, "34,125")
        reopened = self.open_repository(self.operator_name, self.user_password)
        self.assertEqual(reopened.history(room_id=room.id)[0].temperature, Decimal("34.125"))
        self.assertEqual(reopened.cases(room.id)[0].id, reading.case_id)
        self.assertEqual(reopened.settings(room.id).threshold, 25)

    def test_authentication_and_database_permissions(self):
        self.assertTrue(self.admin.access().admin)
        self.assertTrue(self.operator.access().operator)
        self.assertFalse(self.operator.access().reporter)
        self.assertFalse(self.reporter.access().operator)
        wrong = self.open_repository(self.operator_name, "irrelevant-password")
        with self.assertRaises(DBAPIError):
            wrong.access()
        with self.assertRaises(DBAPIError):
            self.reporter.add_room("forbidden")
        with self.assertRaises(DBAPIError):
            self.operator.accounts()

    def test_account_change_and_disable(self):
        username = f"tc_test_edit_{uuid4().hex[:9]}"
        self.admin.save_account(username, Profile.OPERATOR, True, self.user_password, create=True)
        self.admin.save_account(username, Profile.REPORTER, True, "changed-password-64", create=False)
        changed = self.open_repository(username, "changed-password-64")
        self.assertTrue(changed.access().reporter)
        self.assertFalse(changed.access().operator)
        self.admin.save_account(username, Profile.REPORTER, False, None, create=False)
        with self.assertRaises(DBAPIError):
            changed.access()
        account = next(account for account in self.admin.accounts() if account.username == username)
        self.assertEqual((account.profile, account.enabled), ("reporter", False))

    @unittest.skipUnless(os.environ.get("TEMPCTRL_PG_DUMP"), "Provide the PostgreSQL 16 pg_dump path.")
    def test_backup_custom_format(self):
        self.control.register_reading(self.room().id, "17")
        with TemporaryDirectory() as tmp:
            parent = Path(tmp) / "Копии"
            parent.mkdir()
            path = backup(parent / "Склад.dump", "tc_admin", self.admin_password, self.port)
            self.assertTrue(path.read_bytes().startswith(b"PGDMP"))
