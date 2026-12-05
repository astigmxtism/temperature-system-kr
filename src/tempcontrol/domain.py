import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
from enum import StrEnum


class InputError(ValueError):
    """Сообщение, которое можно показать сотруднику."""


class Status(StrEnum):
    NORMAL = "NORMAL"
    EXCEEDED = "EXCEEDED"

    @property
    def label(self) -> str:
        return "Норма" if self == self.NORMAL else "Превышение"


class Profile(StrEnum):
    OPERATOR = "operator"
    REPORTER = "reporter"

    @property
    def label(self) -> str:
        return "Оператор" if self == self.OPERATOR else "Пользователь отчётов"


class PeriodKind(StrEnum):
    DAY = "День"
    WEEK = "Неделя"
    MONTH = "Месяц"
    CUSTOM = "Произвольный интервал"


@dataclass(frozen=True)
class Period:
    first: date
    last: date

    def __post_init__(self) -> None:
        if self.last < self.first:
            raise InputError("Дата окончания не может быть раньше даты начала.")
        if self.last == date.max:
            raise InputError("Выберите более раннюю дату окончания.")

    @classmethod
    def select(cls, kind: PeriodKind, anchor: date, last: date | None = None) -> "Period":
        if kind == PeriodKind.DAY:
            return cls(anchor, anchor)
        if kind == PeriodKind.WEEK:
            start = anchor - timedelta(days=anchor.weekday())
            return cls(start, start + timedelta(days=6))
        if kind == PeriodKind.MONTH:
            return cls(anchor.replace(day=1), anchor.replace(day=monthrange(anchor.year, anchor.month)[1]))
        if last is None:
            raise InputError("Укажите дату окончания.")
        return cls(anchor, last)

    def bounds(self, zone: tzinfo) -> tuple[datetime, datetime]:
        return (
            datetime.combine(self.first, time.min, tzinfo=zone),
            datetime.combine(self.last + timedelta(days=1), time.min, tzinfo=zone),
        )


NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:[.,][0-9]*)?|[.,][0-9]+)(?:[eE][+-]?[0-9]+)?")


def parse_number(value: str, field: str) -> Decimal:
    text = value.strip().replace("−", "-")
    if not NUMBER.fullmatch(text):
        raise InputError(f"{field}: введите конечное число (например, 25,5).")
    try:
        result = Decimal(text.replace(",", "."))
    except InvalidOperation as exc:
        raise InputError(f"{field}: некорректное число.") from exc
    if not result:
        return Decimal(0)
    if result.adjusted() >= 131_072 or result.as_tuple().exponent < -16_383:
        raise InputError(f"{field}: число превышает пределы точности PostgreSQL.")
    return result


def show_number(value: Decimal) -> str:
    if abs(value.adjusted()) > 100:
        return str(value).replace(".", ",")
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",")
