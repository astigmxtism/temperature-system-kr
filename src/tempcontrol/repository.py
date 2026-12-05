from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, tzinfo
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Numeric,
    Select,
    String,
    UniqueConstraint,
    create_engine,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .domain import InputError, Period, Profile, Status

DB_NAME = "temperature_control"
DB_HOST = "127.0.0.1"


class Base(DeclarativeBase):
    pass


class Room(Base):
    __tablename__ = "rooms"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(150), nullable=False, unique=True)
    __table_args__ = (CheckConstraint("length(btrim(name)) > 0", name="room_has_name"),)


class Settings(Base):
    __tablename__ = "settings"
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id"), primary_key=True)
    threshold: Mapped[Decimal] = mapped_column(Numeric)
    lower_bound: Mapped[Decimal] = mapped_column("min_temperature", Numeric, server_default=text("-50"))
    upper_bound: Mapped[Decimal] = mapped_column("max_temperature", Numeric, server_default=text("50"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp(), onupdate=func.clock_timestamp(),
    )
    __table_args__ = (
        CheckConstraint(
            "min_temperature > '-Infinity'::numeric AND max_temperature < 'Infinity'::numeric "
            "AND min_temperature < max_temperature AND threshold BETWEEN min_temperature AND max_temperature",
            name="settings_valid_range_and_threshold",
        ),
    )


class ExceedanceCase(Base):
    __tablename__ = "exceedance_cases"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("id", "room_id", name="case_room_identity"),
        CheckConstraint("ended_at IS NULL OR ended_at >= started_at", name="case_time_order"),
        Index("one_open_case_per_room", "room_id", unique=True, postgresql_where=text("ended_at IS NULL")),
        Index("cases_room_start", "room_id", "started_at"),
    )


class Reading(Base):
    __tablename__ = "readings"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("rooms.id"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    temperature: Mapped[Decimal] = mapped_column(Numeric)
    threshold_snapshot: Mapped[Decimal] = mapped_column(Numeric)
    status: Mapped[str] = mapped_column(String(10))
    case_id: Mapped[int | None] = mapped_column(BigInteger)
    __table_args__ = (
        ForeignKeyConstraint(("case_id", "room_id"), ("exceedance_cases.id", "exceedance_cases.room_id"),
                             name="reading_case_same_room"),
        CheckConstraint(
            "temperature > '-Infinity'::numeric AND temperature < 'Infinity'::numeric "
            "AND threshold_snapshot > '-Infinity'::numeric AND threshold_snapshot < 'Infinity'::numeric",
            name="reading_finite_values",
        ),
        CheckConstraint(
            "(status = 'NORMAL' AND temperature <= threshold_snapshot AND case_id IS NULL) OR "
            "(status = 'EXCEEDED' AND temperature > threshold_snapshot AND case_id IS NOT NULL)",
            name="reading_consistent_status",
        ),
        Index("readings_recorded", "recorded_at", "id"),
        Index("readings_room_recorded", "room_id", "recorded_at", "id"),
    )


@dataclass(frozen=True)
class ReadingRow:
    id: int
    room: str
    recorded_at: datetime
    temperature: Decimal
    threshold_snapshot: Decimal
    status: str
    case_id: int | None


@dataclass(frozen=True)
class CaseRow:
    id: int
    room: str
    started_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True)
class Access:
    operator: bool
    reporter: bool
    admin: bool


@dataclass(frozen=True)
class Account:
    username: str
    profile: str
    enabled: bool


def connect(username: str, password: str | None, port: int, database: str = DB_NAME) -> Engine:
    url = URL.create("postgresql+psycopg", username=username, password=password,
                     host=DB_HOST, port=port, database=database)
    return create_engine(url, pool_pre_ping=True, hide_parameters=True, connect_args={"connect_timeout": 4})


class Repository:
    def __init__(self, engine: Engine, zone: tzinfo) -> None:
        self.engine = engine
        self.zone = zone

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        with Session(self.engine, expire_on_commit=False) as session, session.begin():
            yield session

    @staticmethod
    def lock_room(session: Session, room_id: int) -> None:
        room = session.scalar(select(Room.id).where(Room.id == room_id).with_for_update())
        if room is None:
            raise InputError("Помещение не найдено. Обновите список помещений.")

    @staticmethod
    def clock(session: Session) -> datetime:
        return session.scalar(select(func.clock_timestamp()))

    @staticmethod
    def open_case(session: Session, room_id: int) -> ExceedanceCase | None:
        return session.scalar(select(ExceedanceCase).where(
            ExceedanceCase.room_id == room_id, ExceedanceCase.ended_at.is_(None),
        ))

    def access(self) -> Access:
        with self.engine.connect() as conn:
            if not conn.connection.driver_connection.pgconn.used_password:
                raise InputError("Для входа настройте парольную аутентификацию PostgreSQL (scram-sha-256).")
            flags = conn.execute(text("""
                SELECT pg_has_role(current_user, 'tempcontrol_operator', 'USAGE'),
                       pg_has_role(current_user, 'tempcontrol_reporter', 'USAGE'),
                       pg_has_role(current_user, 'tempcontrol_admin', 'USAGE')
            """)).one()
        result = Access(*flags)
        if not any(flags):
            raise InputError("У этой учётной записи нет доступа к системе.")
        return result

    def rooms(self) -> list[Room]:
        with self.transaction() as session:
            return list(session.scalars(select(Room).order_by(Room.name, Room.id)))

    def add_room(self, name: str) -> Room:
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 150:
            raise InputError("Введите название помещения длиной от 1 до 150 символов.")
        with self.transaction() as session:
            room = Room(name=cleaned)
            session.add(room)
        return room

    def settings(self, room_id: int) -> Settings | None:
        with self.transaction() as session:
            return session.get(Settings, room_id)

    def history(self, *, room_id: int | None = None, period: Period | None = None,
                temperature: Decimal | None = None, status: Status | None = None) -> list[ReadingRow]:
        stmt = self._reading_query(room_id, period)
        if temperature is not None:
            stmt = stmt.where(Reading.temperature == temperature)
        if status is not None:
            stmt = stmt.where(Reading.status == status.value)
        with self.engine.connect() as conn:
            return [ReadingRow(*row) for row in conn.execute(stmt)]

    def cases(self, room_id: int | None = None) -> list[CaseRow]:
        stmt = self._case_query(room_id)
        with self.engine.connect() as conn:
            return [CaseRow(*row) for row in conn.execute(stmt)]

    def report_rows(self, period: Period, room_id: int | None) -> tuple[list[ReadingRow], list[CaseRow], str]:
        start, end = period.bounds(self.zone)
        cases = self._case_query(room_id).where(
            ExceedanceCase.started_at < end,
            or_(ExceedanceCase.ended_at.is_(None), ExceedanceCase.ended_at > start,
                ExceedanceCase.started_at >= start),
        )
        with self.engine.connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True,
        ) as conn, conn.begin():
            room_name = "Все помещения"
            if room_id is not None:
                room_name = conn.scalar(select(Room.name).where(Room.id == room_id))
                if room_name is None:
                    raise InputError("Помещение не найдено. Обновите список помещений.")
            readings = [ReadingRow(*row) for row in conn.execute(self._reading_query(room_id, period))]
            matched_cases = [CaseRow(*row) for row in conn.execute(cases)]
        return readings, matched_cases, room_name

    def accounts(self) -> list[Account]:
        with self.engine.connect() as conn:
            return [Account(*row) for row in conn.execute(text("SELECT * FROM tc_security.accounts()"))]

    def save_account(self, username: str, profile: Profile, enabled: bool, password: str | None,
                     *, create: bool) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text("SELECT tc_security.save_account(:name, :profile, :enabled, :password, :create)"),
                {"name": username, "profile": profile.value, "enabled": enabled, "password": password, "create": create},
            )

    def _reading_query(self, room_id: int | None, period: Period | None) -> Select:
        stmt = select(Reading.id, Room.name, Reading.recorded_at, Reading.temperature,
                      Reading.threshold_snapshot, Reading.status, Reading.case_id).join(Room)
        if room_id is not None:
            stmt = stmt.where(Reading.room_id == room_id)
        if period is not None:
            start, end = period.bounds(self.zone)
            stmt = stmt.where(Reading.recorded_at >= start, Reading.recorded_at < end)
        return stmt.order_by(Reading.recorded_at.desc(), Reading.id.desc())

    @staticmethod
    def _case_query(room_id: int | None) -> Select:
        stmt = select(ExceedanceCase.id, Room.name, ExceedanceCase.started_at, ExceedanceCase.ended_at).join(Room)
        if room_id is not None:
            stmt = stmt.where(ExceedanceCase.room_id == room_id)
        return stmt.order_by(ExceedanceCase.started_at.desc(), ExceedanceCase.id.desc())
