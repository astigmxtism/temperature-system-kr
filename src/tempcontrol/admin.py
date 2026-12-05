import os
import re
import shutil
import subprocess
from getpass import getpass
from importlib.resources import files
from pathlib import Path
from tempfile import NamedTemporaryFile

import psycopg
from psycopg import sql
from sqlalchemy import text

from .domain import InputError
from .repository import DB_HOST, DB_NAME, Base, connect

ACCOUNT_NAME = re.compile(r"tc_[a-z][a-z0-9_]{0,26}")
ADMIN_NAME = "tc_admin"


def check_account_name(username: str) -> None:
    if not ACCOUNT_NAME.fullmatch(username) or username == ADMIN_NAME:
        raise InputError("Логин: tc_ и от 1 до 27 латинских строчных букв, цифр или _. Начните с буквы после tc_.")


def check_password(password: str) -> None:
    if not 8 <= len(password) <= 128 or "\0" in password:
        raise InputError("Пароль должен содержать от 8 до 128 символов.")
    if password.startswith("SCRAM-SHA-256$") or re.fullmatch(r"md5[0-9a-f]{32}", password):
        raise InputError("Введите пароль, а не его зашифрованное представление.")


def initialize(port: int, owner: str, password: str | None, admin_password: str | None = None) -> None:
    with psycopg.connect(dbname="postgres", user=owner, password=password, host=DB_HOST, port=port,
                         autocommit=True, connect_timeout=4) as conn:
        if conn.info.server_version // 10_000 != 16:
            raise InputError("Для установки требуется PostgreSQL 16.")
        if not conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            raise InputError("Для первичной установки войдите под администратором PostgreSQL.")
        if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,)).fetchone() is None:
            conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(sql.Identifier(DB_NAME)))

    engine = connect(owner, password, port)
    try:
        with engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(284193161)"))
            conn.execute(text("SET LOCAL search_path = public"))
            Base.metadata.create_all(conn)
            script = files("tempcontrol").joinpath("roles.sql").read_text(encoding="utf-8")
            with conn.connection.driver_connection.cursor() as cursor:
                cursor.execute(script)
                cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ADMIN_NAME,))
                if cursor.fetchone() is None:
                    new_password = admin_password if admin_password is not None else _ask_admin_password()
                    check_password(new_password)
                    cursor.execute("SET LOCAL password_encryption = 'scram-sha-256'")
                    cursor.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                        sql.Identifier(ADMIN_NAME), sql.Literal(new_password),
                    ))
                    cursor.execute(sql.SQL("GRANT tempcontrol_admin TO {}").format(sql.Identifier(ADMIN_NAME)))
                else:
                    cursor.execute("SELECT pg_has_role(%s, 'tempcontrol_admin', 'MEMBER')", (ADMIN_NAME,))
                    if not cursor.fetchone()[0]:
                        raise InputError(f"Роль {ADMIN_NAME} уже существует и не принадлежит этой системе.")
    finally:
        engine.dispose()


def _ask_admin_password() -> str:
    first = getpass(f"Новый пароль администратора {ADMIN_NAME}: ")
    if first != getpass("Повторите пароль: "):
        raise InputError("Пароли не совпадают.")
    return first


def _pg_dump() -> str:
    configured = os.environ.get("TEMPCTRL_PG_DUMP")
    if configured:
        return configured
    bundled = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "PostgreSQL/16/bin/pg_dump.exe"
    if bundled.is_file():
        return str(bundled)
    found = shutil.which("pg_dump")
    if found is None:
        raise InputError("Не найден pg_dump. Укажите путь к pg_dump PostgreSQL 16 в TEMPCTRL_PG_DUMP.")
    return found


def backup(destination: Path, username: str, password: str | None, port: int) -> Path:
    environment = os.environ.copy()
    if password is not None:
        environment["PGPASSWORD"] = password
    command = [_pg_dump(), "--no-password", "--host", DB_HOST, "--port", str(port), "--username", username,
               "--format=custom", DB_NAME]
    with NamedTemporaryFile(dir=destination.parent, prefix=".tempcontrol-", suffix=".dump", delete=False) as file:
        temporary = Path(file.name)
    try:
        with temporary.open("wb") as stream:
            result = subprocess.run(command, env=environment, stdout=stream, stderr=subprocess.PIPE, check=False,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if result.returncode or temporary.stat().st_size == 0:
            raise InputError("Копирование не удалось. Проверьте подключение, права и версию pg_dump.")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination
