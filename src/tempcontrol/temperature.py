from decimal import Decimal

from .domain import InputError, Status, parse_number, show_number
from .repository import ExceedanceCase, Reading, Repository, Settings

DEFAULT_LOWER = Decimal(-50)
DEFAULT_UPPER = Decimal(50)


class TemperatureControl:
    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def set_threshold(self, room_id: int, threshold: str) -> Settings:
        value = parse_number(threshold, "Порог")
        return self._save_settings(room_id, threshold=value)

    def set_input_range(self, room_id: int, lower: str, upper: str) -> Settings:
        limits = (parse_number(lower, "Нижняя граница"), parse_number(upper, "Верхняя граница"))
        return self._save_settings(room_id, limits=limits)

    def configure(self, room_id: int, lower: str, upper: str, threshold: str) -> Settings:
        limits = (parse_number(lower, "Нижняя граница"), parse_number(upper, "Верхняя граница"))
        value = parse_number(threshold, "Порог")
        return self._save_settings(room_id, limits=limits, threshold=value)

    def _save_settings(self, room_id: int, *, limits: tuple[Decimal, Decimal] | None = None,
                       threshold: Decimal | None = None) -> Settings:
        with self.repository.transaction() as session:
            self.repository.lock_room(session, room_id)
            settings = session.get(Settings, room_id)
            if settings is None and threshold is None:
                raise InputError("При первичной настройке укажите порог вместе с диапазоном.")

            if limits is not None:
                lower, upper = limits
            elif settings is not None:
                lower, upper = settings.lower_bound, settings.upper_bound
            else:
                lower, upper = DEFAULT_LOWER, DEFAULT_UPPER
            if threshold is None:
                threshold = settings.threshold
            if lower >= upper:
                raise InputError("Нижняя граница должна быть меньше верхней.")
            if not lower <= threshold <= upper:
                raise InputError(f"Порог должен входить в диапазон {show_number(lower)}…{show_number(upper)} °C.")

            if settings is None:
                settings = Settings(room_id=room_id)
                session.add(settings)
            settings.lower_bound, settings.upper_bound, settings.threshold = lower, upper, threshold
        return settings

    def register_reading(self, room_id: int, value: str) -> Reading:
        temperature = parse_number(value, "Температура")
        with self.repository.transaction() as session:
            self.repository.lock_room(session, room_id)
            settings = session.get(Settings, room_id)
            if settings is None:
                raise InputError("Сначала сохраните порог и диапазон для этого помещения.")
            if not settings.lower_bound <= temperature <= settings.upper_bound:
                lower, upper = show_number(settings.lower_bound), show_number(settings.upper_bound)
                raise InputError(f"Температура вне допустимого диапазона {lower}…{upper} °C.")

            active = self.repository.open_case(session, room_id)
            timestamp = self.repository.clock(session)
            if active is not None:
                timestamp = max(timestamp, active.started_at)
            exceeded = temperature > settings.threshold
            if exceeded and active is None:
                active = ExceedanceCase(room_id=room_id, started_at=timestamp)
                session.add(active)
                session.flush()
            if not exceeded and active is not None:
                active.ended_at = timestamp

            reading = Reading(
                room_id=room_id, recorded_at=timestamp, temperature=temperature,
                threshold_snapshot=settings.threshold,
                status=(Status.EXCEEDED if exceeded else Status.NORMAL).value,
                case_id=active.id if exceeded else None,
            )
            session.add(reading)
        return reading
