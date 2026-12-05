from dataclasses import dataclass
from datetime import datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .domain import InputError, Period, Status
from .repository import CaseRow, ReadingRow, Repository


def local_time(value: datetime, zone: tzinfo) -> datetime:
    return value.astimezone(zone).replace(tzinfo=None)


def excel_number(value: Decimal) -> Decimal | str:
    # Excel owns 15 significant digits; retain greater PostgreSQL precision as text.
    if not value:
        return Decimal(0)
    digits = len(''.join(map(str, value.as_tuple().digits)).rstrip('0'))
    if digits <= 15 and -307 <= value.adjusted() <= 307:
        return value
    return str(value)


@dataclass(frozen=True)
class Report:
    period: Period
    room: str
    readings: tuple[ReadingRow, ...]
    cases: tuple[CaseRow, ...]
    zone: tzinfo

    @property
    def readings_count(self) -> int:
        return len(self.readings)

    @property
    def cases_count(self) -> int:
        return len(self.cases)


class Reporting:
    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def build_report(self, period: Period, room_id: int | None = None) -> Report:
        readings, cases, name = self.repository.report_rows(period, room_id)
        return Report(period, name, tuple(readings), tuple(cases), self.repository.zone)

    @staticmethod
    def export_xlsx(report: Report, destination: Path) -> Path:
        if destination.suffix.lower() != ".xlsx":
            raise InputError("Укажите имя файла с расширением .xlsx.")
        book = Workbook()
        book.active.title = "Итоги"
        summary = book.active
        _headers(summary, ("Отчёт о температурном режиме", "Значение"), (36, 42))
        for row in (
            ("Помещение", report.room),
            ("Начало периода", report.period.first),
            ("Окончание периода (включительно)", report.period.last),
            ("Часовой пояс", str(report.zone)),
            ("Количество показаний", report.readings_count),
            ("Количество случаев превышения", report.cases_count),
        ):
            _row(summary, row)
        for address in ("B3", "B4"):
            summary[address].number_format = "dd.mm.yyyy"

        readings = book.create_sheet("Показания")
        _headers(readings, ("№", "Помещение", "Дата", "Время", "Температура, °C", "Порог, °C", "Статус", "№ случая"),
                 (12, 32, 16, 14, 20, 17, 20, 14))
        for reading in report.readings:
            at = local_time(reading.recorded_at, report.zone)
            _row(readings, (reading.id, reading.room, at.date(), at.time(), excel_number(reading.temperature),
                            excel_number(reading.threshold_snapshot), Status(reading.status).label, reading.case_id))
            readings.cell(readings.max_row, 3).number_format = "dd.mm.yyyy"
            readings.cell(readings.max_row, 4).number_format = "hh:mm:ss"
        readings.auto_filter.ref = readings.dimensions

        cases = book.create_sheet("Случаи превышения")
        _headers(cases, ("№ случая", "Помещение", "Начало", "Окончание", "Состояние"), (14, 32, 24, 24, 18))
        for case in report.cases:
            ended = local_time(case.ended_at, report.zone) if case.ended_at is not None else None
            _row(cases, (case.id, case.room, local_time(case.started_at, report.zone), ended,
                         "Закрыт" if ended is not None else "Открыт"))
            for col in (3, 4):
                cases.cell(cases.max_row, col).number_format = "dd.mm.yyyy hh:mm:ss"
        cases.auto_filter.ref = cases.dimensions

        with NamedTemporaryFile(dir=destination.parent, prefix=".tempcontrol-", suffix=".xlsx", delete=False) as file:
            temporary = Path(file.name)
        try:
            book.save(temporary)
            temporary.replace(destination)
        finally:
            book.close()
            temporary.unlink(missing_ok=True)
        return destination


def _row(sheet: Worksheet, values: tuple) -> None:
    sheet.append(values)
    # Room names are data and may begin with '='.
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"


def _headers(sheet: Worksheet, headers: tuple, widths: tuple) -> None:
    _row(sheet, headers)
    for cell, width in zip(sheet[1], widths, strict=True):
        cell.fill = PatternFill("solid", fgColor="244966")
        cell.font = Font(bold=True, color="FFFFFF")
        sheet.column_dimensions[get_column_letter(cell.column)].width = width
    sheet.freeze_panes = "A2"
