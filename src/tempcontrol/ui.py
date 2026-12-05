from collections.abc import Callable, Iterable
from datetime import date, datetime, tzinfo
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QDate,
    QModelIndex,
    QObject,
    QRunnable,
    QSignalBlocker,
    Qt,
    QThreadPool,
    Signal,
    Slot,
)
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from sqlalchemy.exc import SQLAlchemyError

from .admin import backup, check_account_name, check_password
from .domain import (
    InputError,
    Period,
    PeriodKind,
    Profile,
    Status,
    parse_number,
    show_number,
)
from .reports import Report, Reporting, local_time
from .repository import (
    Access,
    Account,
    CaseRow,
    Reading,
    ReadingRow,
    Repository,
    Room,
    Settings,
    connect,
)
from .temperature import DEFAULT_LOWER, DEFAULT_UPPER, TemperatureControl

TITLE = "Система учёта сигналов о превышении температуры"
READING_COLUMNS = ("№", "Помещение", "Дата", "Время", "Температура, °C", "Порог, °C", "Статус", "№ случая")


def message(text: str, *, wrap: bool = False) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    return label


def button(text: str, action: Callable) -> QPushButton:
    widget = QPushButton(text)
    widget.clicked.connect(action)
    return widget


def date_input(today: date) -> QDateEdit:
    widget = QDateEdit(QDate(today.year, today.month, today.day))
    widget.setDateRange(QDate(1900, 1, 1), QDate(9998, 12, 31))
    widget.setDisplayFormat("dd.MM.yyyy")
    widget.setCalendarPopup(True)
    return widget


class TableModel(QAbstractTableModel):
    def __init__(self, headers: tuple[str, ...], parent: QObject) -> None:
        super().__init__(parent)
        self.headers = headers
        self.rows: list[tuple] = []

    def set_rows(self, rows: Iterable[tuple]) -> None:
        values = list(rows)
        self.beginResetModel()
        self.rows = values
        self.endResetModel()

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self.headers)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole) -> Any:
        if index.isValid() and role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            value = self.rows[index.row()][index.column()]
            return "" if value is None else value
        return None

    def headerData(self, section: int, orientation, role=Qt.ItemDataRole.DisplayRole) -> str | None:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return None


def table(layout: QVBoxLayout, headers: tuple[str, ...]) -> tuple[QTableView, TableModel]:
    view = QTableView()
    model = TableModel(headers, view)
    view.setModel(model)
    view.setAlternatingRowColors(True)
    view.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
    view.setSelectionMode(QTableView.SelectionMode.SingleSelection)
    view.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
    view.verticalHeader().hide()
    view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    view.horizontalHeader().setResizeContentsPrecision(80)
    view.horizontalHeader().setStretchLastSection(True)
    layout.addWidget(view, 1)
    return view, model


class LoginDialog(QDialog):
    def __init__(self, port: int, zone: tzinfo, error_text: Callable) -> None:
        super().__init__()
        self.setWindowTitle("Вход — температурный контроль")
        self.port, self.zone, self.error_text = port, zone, error_text
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("tc_…")
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.notice = message("Первый вход после установки — tc_admin.", wrap=True)
        form = QFormLayout(self)
        form.addRow(message(TITLE, wrap=True))
        form.addRow("Логин:", self.name_edit)
        form.addRow("Пароль:", self.password_edit)
        form.addRow(self.notice)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        controls.button(QDialogButtonBox.StandardButton.Ok).setText("Войти")
        controls.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        controls.accepted.connect(self.login)
        controls.rejected.connect(self.reject)
        form.addRow(controls)
        self.setMinimumWidth(410)

    @Slot()
    def login(self) -> None:
        username, password = self.name_edit.text().strip(), self.password_edit.text()
        if not username or not password:
            self.notice.setText("Введите логин и пароль.")
            return
        engine = connect(username, password, self.port)
        repository = Repository(engine, self.zone)
        try:
            access = repository.access()
        except (InputError, SQLAlchemyError) as exc:
            engine.dispose()
            self.notice.setText(self.error_text(exc, login=True))
            self.password_edit.selectAll()
            self.password_edit.setFocus()
            return
        self.username, self.password = username, password
        self.repository, self.access = repository, access
        self.password_edit.clear()
        self.accept()


class AccountDialog(QDialog):
    def __init__(self, parent: QWidget, account: Account | None) -> None:
        super().__init__(parent)
        self.account = account
        self.setWindowTitle("Настройки учётной записи" if account else "Новая учётная запись")
        self.name_edit = QLineEdit(account.username if account else "tc_")
        self.name_edit.setReadOnly(account is not None)
        self.profile_edit = QComboBox()
        for profile in Profile:
            self.profile_edit.addItem(profile.label, profile.value)
        if account:
            self.profile_edit.setCurrentIndex(self.profile_edit.findData(account.profile))
        self.enabled_edit = QCheckBox("Разрешить вход")
        self.enabled_edit.setChecked(account.enabled if account else True)
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText("Оставьте пустым, чтобы не менять" if account else "Не менее 8 символов")
        self.notice = message("", wrap=True)
        form = QFormLayout(self)
        form.addRow("Логин:", self.name_edit)
        form.addRow("Роль:", self.profile_edit)
        form.addRow("Пароль:", self.password_edit)
        form.addRow(self.enabled_edit)
        form.addRow(self.notice)
        controls = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        controls.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить")
        controls.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        controls.accepted.connect(self.validate)
        controls.rejected.connect(self.reject)
        form.addRow(controls)
        self.setMinimumWidth(410)

    @Slot()
    def validate(self) -> None:
        username, password = self.name_edit.text().strip(), self.password_edit.text()
        try:
            check_account_name(username)
            if password or self.account is None:
                check_password(password)
        except InputError as exc:
            self.notice.setText(str(exc))
            return
        self.values = (username, Profile(self.profile_edit.currentData()), self.enabled_edit.isChecked(), password or None)
        self.accept()


class JobSignals(QObject):
    finished = Signal(object)
    failed = Signal(object)


class Job(QRunnable):
    def __init__(self, action: Callable) -> None:
        super().__init__()
        self.action = action
        self.signals = JobSignals()

    @Slot()
    def run(self) -> None:
        try:
            result = self.action()
        except Exception as exc:  # noqa: BLE001 - Send worker failures back to the window.
            self.signals.failed.emit(exc)
        else:
            self.signals.finished.emit(result)


class MainWindow(QMainWindow):
    def __init__(self, repository: Repository, control: TemperatureControl, reporting: Reporting,
                 access: Access, username: str, password: str, port: int, error_text: Callable) -> None:
        super().__init__()
        self.repository, self.control, self.reporting = repository, control, reporting
        self.access, self.username, self.password, self.port = access, username, password, port
        self.error_text = error_text
        self.today = datetime.now(repository.zone).date()
        self.current_report: Report | None = None
        self.account_rows: list[Account] = []
        self.job: Job | None = None
        self.after_job: Callable | None = None
        self.pool = QThreadPool(self)
        self.setWindowTitle(TITLE)
        self.resize(1100, 680)

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        title = message(TITLE, wrap=True)
        title.setStyleSheet("font-size: 19px; font-weight: bold; padding: 4px 0;")
        layout.addWidget(title)
        self.room = QComboBox()
        self.room.addItem("Все помещения", None)
        self.room.currentIndexChanged.connect(self.room_changed)
        header = QHBoxLayout()
        header.addWidget(message("Помещение:"))
        header.addWidget(self.room, 1)
        header.addWidget(button("Обновить", self.refresh_rooms))
        if access.operator:
            header.addWidget(button("Добавить помещение", self.add_room))
        header.addWidget(button("Выйти", self.close))
        layout.addLayout(header)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        role = Profile.OPERATOR.label if access.operator else Profile.REPORTER.label
        if access.admin:
            role = "Администратор"
        self.statusBar().addPermanentWidget(message(f"{username} · {role} · {repository.zone}"))

        self.entry_page = self.make_entry_page() if access.operator else None
        self.history_page = self.make_history_page()
        self.cases_page = self.make_cases_page()
        self.report_page = self.make_report_page() if access.reporter else None
        self.admin_page = self.make_admin_page() if access.admin else None
        self.tabs.currentChanged.connect(self.reload_page)

    def make_entry_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.room_note = message("Выберите помещение для ввода показаний.", wrap=True)
        layout.addWidget(self.room_note)
        self.settings_box = QGroupBox("Порог и допустимый диапазон")
        form = QFormLayout(self.settings_box)
        self.lower, self.upper, self.threshold = QLineEdit(), QLineEdit(), QLineEdit()
        form.addRow("Нижняя граница, °C:", self.lower)
        form.addRow("Верхняя граница, °C:", self.upper)
        form.addRow("Порог превышения, °C:", self.threshold)
        form.addRow(button("Сохранить настройки", self.save_settings))
        layout.addWidget(self.settings_box)

        self.entry_box = QGroupBox("Новое показание")
        form = QFormLayout(self.entry_box)
        self.temperature = QLineEdit()
        self.temperature.setPlaceholderText("Например, 25,5")
        self.temperature.returnPressed.connect(self.register)
        self.feedback = message("Дата и время фиксируются автоматически.", wrap=True)
        form.addRow("Измеренная температура, °C:", self.temperature)
        form.addRow(button("Зарегистрировать показание", self.register))
        form.addRow(self.feedback)
        layout.addWidget(self.entry_box)
        layout.addStretch(1)
        self.tabs.addTab(page, "Ввод и настройки")
        self.fill_settings(None)
        return page

    def make_history_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.filter_by_date = QCheckBox("Дата:")
        self.filter_date = date_input(self.today)
        self.filter_date.setEnabled(False)
        self.filter_by_date.toggled.connect(self.filter_date.setEnabled)
        self.filter_temperature = QLineEdit()
        self.filter_temperature.setPlaceholderText("Точное значение, °C")
        self.filter_temperature.returnPressed.connect(self.load_history)
        self.filter_status = QComboBox()
        self.filter_status.addItem("Все статусы", None)
        for status in Status:
            self.filter_status.addItem(status.label, status.value)
        for widget in (self.filter_by_date, self.filter_date, self.filter_temperature, self.filter_status):
            controls.addWidget(widget)
        controls.addWidget(button("Найти", self.load_history))
        controls.addWidget(button("Сбросить", self.reset_history))
        layout.addLayout(controls)
        self.history_note = message("")
        layout.addWidget(self.history_note)
        _, self.history_model = table(layout, READING_COLUMNS)
        self.tabs.addTab(page, "История показаний")
        return page

    def make_cases_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.cases_note = message("")
        layout.addWidget(self.cases_note)
        _, self.cases_model = table(layout, ("№ случая", "Помещение", "Начало", "Окончание", "Состояние"))
        self.tabs.addTab(page, "Случаи превышения")
        return page

    def make_report_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.report_kind = QComboBox()
        for kind in PeriodKind:
            self.report_kind.addItem(kind.value)
        self.report_date = date_input(self.today)
        self.report_end = date_input(self.today)
        self.report_end_label = message("По:")
        for widget in (self.report_kind, message("Дата / с:"), self.report_date, self.report_end_label, self.report_end):
            controls.addWidget(widget)
        controls.addStretch(1)
        controls.addWidget(button("Сформировать", self.build_report))
        self.export_button = button("Экспорт в Excel", self.export_report)
        controls.addWidget(self.export_button)
        layout.addLayout(controls)
        self.report_note = message("", wrap=True)
        layout.addWidget(self.report_note)
        _, self.report_model = table(layout, READING_COLUMNS)
        self.report_kind.currentIndexChanged.connect(self.invalidate_report)
        self.report_date.dateChanged.connect(self.invalidate_report)
        self.report_end.dateChanged.connect(self.invalidate_report)
        self.tabs.addTab(page, "Отчётность")
        self.invalidate_report()
        return page

    def make_admin_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        controls.addWidget(button("Создать пользователя", self.create_account))
        controls.addWidget(button("Настроить выбранного", self.edit_account))
        controls.addStretch(1)
        controls.addWidget(button("Резервная копия БД", self.backup_database))
        layout.addLayout(controls)
        layout.addWidget(message("Оператор регистрирует показания, пользователь отчётов просматривает историю и экспортирует отчёты.", wrap=True))
        self.accounts_view, self.accounts_model = table(layout, ("Логин", "Роль", "Вход"))
        self.tabs.addTab(page, "Сопровождение")
        return page

    def submit(self, label: str, action: Callable, on_success: Callable) -> None:
        if self.job is not None:
            return
        self.job = Job(action)
        self.after_job = on_success
        self.job.signals.finished.connect(self.job_finished, Qt.ConnectionType.QueuedConnection)
        self.job.signals.failed.connect(self.job_failed, Qt.ConnectionType.QueuedConnection)
        self.statusBar().showMessage(label)
        self.centralWidget().setEnabled(False)
        self.pool.start(self.job)

    def finish_job(self) -> None:
        self.job = None
        self.after_job = None
        self.centralWidget().setEnabled(True)
        self.statusBar().clearMessage()

    @Slot(object)
    def job_finished(self, value: Any) -> None:
        callback = self.after_job
        self.finish_job()
        if callback is not None:
            callback(value)

    @Slot(object)
    def job_failed(self, exc: Exception) -> None:
        self.finish_job()
        self.error(self.error_text(exc))

    def error(self, text: str) -> None:
        self.statusBar().showMessage(text, 10_000)
        QMessageBox.warning(self, "Операция не выполнена", text)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.job is not None:
            event.ignore()
        else:
            self.pool.waitForDone()
            super().closeEvent(event)

    def refresh_rooms(self) -> None:
        selected = self.room.currentData()
        self.submit("Обновление помещений…", self.repository.rooms,
                    lambda rooms: self.fill_rooms(rooms, selected, select_first=selected is None and self.room.count() == 1))

    def fill_rooms(self, rooms: list[Room], selected: int | None, *, select_first: bool = False) -> None:
        with QSignalBlocker(self.room):
            self.room.clear()
            self.room.addItem("Все помещения", None)
            for room in rooms:
                self.room.addItem(room.name, room.id)
            index = self.room.findData(selected)
            if index > 0:
                self.room.setCurrentIndex(index)
            elif select_first and rooms and self.access.operator:
                self.room.setCurrentIndex(1)
        self.room_changed()

    def add_room(self) -> None:
        name, confirmed = QInputDialog.getText(self, "Добавить помещение", "Название помещения:")
        if confirmed:
            def create() -> tuple[list[Room], int]:
                room = self.repository.add_room(name)
                return self.repository.rooms(), room.id

            self.submit("Добавление помещения…", create, lambda data: self.fill_rooms(*data))

    def room_changed(self) -> None:
        if self.entry_page is not None:
            self.temperature.clear()
            self.feedback.setText("Дата и время фиксируются автоматически.")
        if self.report_page is not None:
            self.invalidate_report()
        self.reload_page()

    def reload_page(self) -> None:
        active = self.tabs.currentWidget()
        if active is self.entry_page:
            self.load_settings()
        elif active is self.history_page:
            self.load_history()
        elif active is self.cases_page:
            self.load_cases()
        elif active is self.admin_page:
            self.load_accounts()

    def load_settings(self) -> None:
        room_id = self.room.currentData()
        self.fill_settings(None, loading=room_id is not None)
        if room_id is not None:
            self.submit("Чтение настроек…", lambda: self.repository.settings(room_id), self.fill_settings)

    def fill_settings(self, settings: Settings | None, *, loading: bool = False) -> None:
        selected = self.room.currentData() is not None
        self.settings_box.setEnabled(selected and not loading)
        self.entry_box.setEnabled(settings is not None)
        self.lower.setText(show_number(settings.lower_bound if settings is not None else DEFAULT_LOWER))
        self.upper.setText(show_number(settings.upper_bound if settings is not None else DEFAULT_UPPER))
        self.threshold.setText(show_number(settings.threshold) if settings is not None else "")
        if loading:
            detail = "Загрузка сохранённых настроек…"
        elif not selected:
            detail = "Выберите помещение. Если список пуст, добавьте помещение."
        elif settings is None:
            detail = "Укажите порог и сохраните настройки, чтобы открыть ввод показаний."
        else:
            detail = f"Текущий порог: {show_number(settings.threshold)} °C. Превышение фиксируется строго выше порога."
        self.room_note.setText(detail)

    def save_settings(self) -> None:
        room_id = self.room.currentData()
        if room_id is None:
            return
        values = (self.lower.text(), self.upper.text(), self.threshold.text())

        def saved(settings: Settings) -> None:
            self.fill_settings(settings)
            self.statusBar().showMessage("Настройки сохранены.", 5_000)
            self.temperature.setFocus()

        self.submit("Сохранение диапазона и порога…", lambda: self.control.configure(room_id, *values), saved)

    def register(self) -> None:
        room_id, value = self.room.currentData(), self.temperature.text()
        if room_id is None:
            return

        def saved(reading: Reading) -> None:
            status = Status(reading.status)
            at = local_time(reading.recorded_at, self.repository.zone)
            result = (f"Показание № {reading.id} сохранено: {at:%d.%m.%Y %H:%M:%S}, "
                      f"{show_number(reading.temperature)} °C, порог {show_number(reading.threshold_snapshot)} °C. "
                      f"Статус: {status.label}.")
            if status == Status.EXCEEDED:
                result += f" Случай № {reading.case_id}."
            self.feedback.setText(result)
            self.statusBar().showMessage("Показание сохранено.", 5_000)
            self.temperature.clear()
            self.temperature.setFocus()
            if status == Status.EXCEEDED:
                QMessageBox.warning(self, "Зафиксировано превышение", result)

        self.submit("Регистрация показания…", lambda: self.control.register_reading(room_id, value), saved)

    def reading_values(self, readings: Iterable[ReadingRow]) -> Iterable[tuple]:
        for row in readings:
            at = local_time(row.recorded_at, self.repository.zone)
            yield (row.id, row.room, at.strftime("%d.%m.%Y"), at.strftime("%H:%M:%S"), show_number(row.temperature),
                   show_number(row.threshold_snapshot), Status(row.status).label, row.case_id)

    def load_history(self) -> None:
        room_id, selected = self.room.currentData(), self.filter_status.currentData()
        period = Period.select(PeriodKind.DAY, self.filter_date.date().toPython()) if self.filter_by_date.isChecked() else None
        entered = self.filter_temperature.text()
        try:
            value = parse_number(entered, "Фильтр температуры") if entered.strip() else None
        except InputError as exc:
            self.error(str(exc))
            return

        def loaded(rows: list[ReadingRow]) -> None:
            self.history_model.set_rows(self.reading_values(rows))
            self.history_note.setText(f"Найдено показаний: {len(rows)}" if rows else "Показания не найдены.")

        self.history_model.set_rows(())
        self.history_note.setText("Загрузка показаний…")
        self.submit("Поиск показаний…", lambda: self.repository.history(
            room_id=room_id, period=period, temperature=value, status=Status(selected) if selected else None,
        ), loaded)

    def reset_history(self) -> None:
        self.filter_by_date.setChecked(False)
        self.filter_temperature.clear()
        self.filter_status.setCurrentIndex(0)
        self.load_history()

    def load_cases(self) -> None:
        room_id = self.room.currentData()
        self.cases_model.set_rows(())
        self.cases_note.setText("Загрузка случаев…")

        def format_time(value: datetime | None) -> str:
            return "—" if value is None else local_time(value, self.repository.zone).strftime("%d.%m.%Y %H:%M:%S")

        def loaded(rows: list[CaseRow]) -> None:
            self.cases_model.set_rows((row.id, row.room, format_time(row.started_at), format_time(row.ended_at),
                                       "Открыт" if row.ended_at is None else "Закрыт") for row in rows)
            opened = sum(row.ended_at is None for row in rows)
            self.cases_note.setText(f"Случаев: {len(rows)} · открытых: {opened}")

        self.submit("Чтение зарегистрированных случаев…", lambda: self.repository.cases(room_id), loaded)

    def invalidate_report(self) -> None:
        custom = self.report_kind.currentText() == PeriodKind.CUSTOM.value
        self.report_end.setVisible(custom)
        self.report_end_label.setVisible(custom)
        self.current_report = None
        self.export_button.setEnabled(False)
        self.report_model.set_rows(())
        self.report_note.setText("Выберите период и нажмите «Сформировать». Неделя начинается с понедельника.")

    def build_report(self) -> None:
        room_id = self.room.currentData()
        try:
            period = Period.select(PeriodKind(self.report_kind.currentText()), self.report_date.date().toPython(),
                                   self.report_end.date().toPython())
        except InputError as exc:
            self.error(str(exc))
            return
        self.invalidate_report()

        def loaded(report: Report) -> None:
            self.current_report = report
            self.report_model.set_rows(self.reading_values(report.readings))
            self.report_note.setText(f"{report.room} · {period.first:%d.%m.%Y} — {period.last:%d.%m.%Y} включительно · "
                                     f"Показаний: {report.readings_count} · Случаев превышения: {report.cases_count}")
            self.export_button.setEnabled(True)

        self.submit("Формирование отчёта…", lambda: self.reporting.build_report(period, room_id), loaded)

    def export_report(self) -> None:
        report = self.current_report
        if report is None:
            return
        default_name = f"report_{datetime.now(report.zone):%Y%m%d}.xlsx"
        destination = self.choose_destination("Сохранить отчёт Excel", default_name, "Книга Excel (*.xlsx)")
        if destination is not None:
            self.submit("Запись книги Excel…", lambda: self.reporting.export_xlsx(report, destination),
                        lambda path: self.file_saved("Отчёт сохранён", path))

    def load_accounts(self) -> None:
        def loaded(accounts: list[Account]) -> None:
            self.account_rows = accounts
            self.accounts_model.set_rows((row.username, Profile(row.profile).label, "Разрешён" if row.enabled else "Запрещён")
                                         for row in accounts)

        self.submit("Загрузка пользователей…", self.repository.accounts, loaded)

    def create_account(self) -> None:
        self.open_account(None)

    def edit_account(self) -> None:
        selection = self.accounts_view.currentIndex()
        if not selection.isValid():
            self.error("Выберите учётную запись в таблице.")
            return
        self.open_account(self.account_rows[selection.row()])

    def open_account(self, account: Account | None) -> None:
        dialog = AccountDialog(self, account)
        if dialog.exec():
            values = dialog.values
            self.submit("Сохранение учётной записи…",
                        lambda: self.repository.save_account(*values, create=account is None),
                        lambda _: self.load_accounts())

    def backup_database(self) -> None:
        default_name = f"temperature_control_{datetime.now(self.repository.zone):%Y%m%d}.dump"
        destination = self.choose_destination("Сохранить резервную копию", default_name, "Копия PostgreSQL (*.dump)")
        if destination is not None:
            self.submit("Резервное копирование PostgreSQL…", lambda: backup(destination, self.username, self.password, self.port),
                        lambda path: self.file_saved("Резервная копия сохранена", path))

    def choose_destination(self, title: str, default_name: str, file_filter: str) -> Path | None:
        chosen, _ = QFileDialog.getSaveFileName(self, title, default_name, file_filter)
        if not chosen:
            return None
        destination = Path(chosen)
        if destination.suffix:
            return destination
        destination = destination.with_suffix(Path(default_name).suffix)
        if not destination.exists():
            return destination
        answer = QMessageBox.question(self, "Заменить файл?", f"Файл уже существует: {destination.name}. Заменить его?")
        return destination if answer == QMessageBox.StandardButton.Yes else None

    def file_saved(self, title: str, path: Path) -> None:
        notice = QMessageBox(self)
        notice.setWindowTitle(title)
        notice.setIcon(QMessageBox.Icon.Information)
        notice.setTextFormat(Qt.TextFormat.PlainText)
        notice.setText(title)
        notice.setInformativeText(str(path))
        notice.exec()
