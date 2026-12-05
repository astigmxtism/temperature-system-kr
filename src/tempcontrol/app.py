import argparse
import os
import sys
from getpass import getpass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from tzlocal import get_localzone

from .admin import initialize
from .domain import InputError
from .reports import Reporting
from .temperature import TemperatureControl


def error_text(error: Exception, *, login: bool = False) -> str:
    if isinstance(error, InputError):
        return str(error)
    if isinstance(error, (DBAPIError, psycopg.Error)):
        driver_error = getattr(error, "orig", error)
        state = getattr(driver_error, "sqlstate", None)
        if state in {"42P01", "42704", "42883", "3F000", "3D000"}:
            return "База системы не подготовлена. Выполните первичную установку."
        if state == "42501":
            return "У учётной записи нет прав для этой операции."
        if state in {"23505", "42710"}:
            return "Запись с таким названием или логином уже существует."
        if state == "22023":
            return "Проверьте данные учётной записи и обновите список пользователей."
        if isinstance(error, (OperationalError, InterfaceError, psycopg.OperationalError)):
            if login:
                return "Вход не выполнен. Проверьте логин, пароль и работу PostgreSQL на этом компьютере."
            return "Связь с PostgreSQL прервана. Проверьте работу сервера, обновите данные и проверьте результат операции."
        return "СУБД не завершила операцию. Обновите данные и проверьте результат перед повторной попыткой."
    if isinstance(error, OSError):
        return "Не удалось записать файл или запустить программу копирования. Проверьте папку, права и доступное место."
    return "Операция не выполнена из-за ошибки приложения."


def main() -> int:
    parser = argparse.ArgumentParser(description="Система учёта сигналов о превышении температуры")
    parser.add_argument("--init", action="store_true", help="подготовить базу данных и первую учётную запись")
    parser.add_argument("--port", type=int, default=os.environ.get("TEMPCTRL_DB_PORT", "5432"))
    parser.add_argument("--db-owner", default="postgres", help="учётная запись администратора при --init")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Укажите порт от 1 до 65535.")
    if args.init:
        try:
            password = getpass(f"Пароль PostgreSQL для {args.db_owner}: ")
            initialize(args.port, args.db_owner, password or None)
        except (InputError, DBAPIError, psycopg.Error, OSError) as exc:
            print(error_text(exc, login=True), file=sys.stderr)
            return 1
        print("База temperature_control готова. Запустите приложение и войдите как tc_admin.")
        return 0

    from PySide6.QtCore import QLocale
    from PySide6.QtWidgets import QApplication, QMessageBox

    from .ui import LoginDialog, MainWindow

    app = QApplication(sys.argv[:1])
    app.setApplicationName("Учёт сигналов о превышении температуры")
    QLocale.setDefault(QLocale(QLocale.Language.Russian, QLocale.Territory.Russia))
    try:
        configured = os.environ.get("TEMPCTRL_TIMEZONE")
        zone = ZoneInfo(configured) if configured else get_localzone()
    except (ZoneInfoNotFoundError, OSError, ValueError):
        QMessageBox.critical(None, "Часовой пояс", "Не удалось определить часовой пояс. Задайте TEMPCTRL_TIMEZONE.")
        return 1

    dialog = LoginDialog(args.port, zone, error_text)
    if not dialog.exec():
        return 0
    repo = dialog.repository
    try:
        window = MainWindow(repo, TemperatureControl(repo), Reporting(repo), dialog.access,
                            dialog.username, dialog.password, args.port, error_text)
        window.show()
        window.refresh_rooms()
        return app.exec()
    finally:
        repo.engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
