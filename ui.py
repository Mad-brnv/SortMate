from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Callable, Any

from PySide6.QtCore import Qt, QTimer, QTime
from PySide6.QtGui import QAction, QCloseEvent, QIcon, QPainter, QPixmap, QColor
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPushButton, QPlainTextEdit, QScrollArea, QSpinBox, QSystemTrayIcon, QTabWidget,
    QTimeEdit, QVBoxLayout, QWidget,
)

from autostart import set_autostart
from config import APP_NAME, DEFAULT_PROMPT, LOG_PATH, SettingsStore, StateStore
from github_sync import GitHubSync
from organizer import FileOrganizer
from secret_store import get_github_token, get_profile_key, set_profile_key, set_secret
from worker import TaskWorker


class ApiProfileWidgets:
    def __init__(self):
        self.enabled = QCheckBox("Использовать этот профиль")
        self.name = QLineEdit()
        self.protocol = QComboBox()
        self.protocol.addItems(["OpenAI-compatible", "Gemini REST", "Anthropic Messages"])
        self.base_url = QLineEdit()
        self.base_url.setPlaceholderText("https://api.example.com/v1")
        self.model = QLineEdit()
        self.model.setPlaceholderText("ID модели, например gemini-... или gpt-...")
        self.thinking = QComboBox()
        self.thinking.addItem("По умолчанию (не передавать параметр)", "default")
        self.thinking.addItem("Низкий", "low")
        self.thinking.addItem("Средний", "medium")
        self.thinking.addItem("Высокий", "high")
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("API-ключ (для локального OpenAI-compatible может быть пустым)")
        self.saved_key = False
        self.remove_key = QCheckBox("Удалить сохранённый ключ")


class MainWindow(QMainWindow):
    def __init__(self, settings: SettingsStore, state: StateStore):
        super().__init__()
        self.settings, self.state = settings, state
        self.worker: TaskWorker | None = None
        self.current_task = ""
        self._allow_close = False
        self.setWindowTitle("SortMate — файловый архивариус")
        self.resize(1000, 800)
        self.setMinimumSize(850, 680)
        self._build_ui()
        self._load_settings()
        self._load_log()
        self._build_tray()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._check_schedule)
        self.timer.start(20_000)
        self._check_schedule()
        self._append_log("SortMate v1.2 запущен. Системные папки .obsidian, .trash, .stfolder и .git защищены программно.")

    # ---------- UI construction ----------
    def _build_ui(self) -> None:
        central = QWidget()
        outer = QVBoxLayout(central)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)

        # Work tab
        work = QWidget()
        work_layout = QVBoxLayout(work)
        root_group = QGroupBox("Корневая папка хранилища")
        root_form = QFormLayout(root_group)
        row = QHBoxLayout()
        self.root_edit = QLineEdit()
        self.root_edit.setReadOnly(True)
        self.root_edit.setPlaceholderText("Выбери одну папку, которую SortMate сможет обрабатывать")
        choose = QPushButton("Выбрать…")
        choose.clicked.connect(self._choose_root)
        row.addWidget(self.root_edit, 1)
        row.addWidget(choose)
        root_form.addRow("Корень:", row)
        work_layout.addWidget(root_group)

        self.scope_note = QLabel(
            "SortMate работает только внутри выбранного корня. Системные папки .obsidian, .trash, .stfolder, .git "
            "всегда защищены. Обычный запуск проверяет только новые/изменённые файлы; полная пересортировка "
            "заново анализирует все файлы, не попавшие в исключения."
        )
        self.scope_note.setWordWrap(True)
        self.scope_note.setStyleSheet("color: #777; padding: 5px;")
        work_layout.addWidget(self.scope_note)

        action_group = QGroupBox("Операции")
        action_layout = QVBoxLayout(action_group)
        row1 = QHBoxLayout()
        self.scan_btn = QPushButton("Проверить изменённые файлы")
        self.scan_btn.clicked.connect(self._manual_scan)
        self.full_btn = QPushButton("Сортировать ВСЕ файлы")
        self.full_btn.clicked.connect(self._manual_full_sort)
        row1.addWidget(self.scan_btn)
        row1.addWidget(self.full_btn)
        action_layout.addLayout(row1)
        row2 = QHBoxLayout()
        self.sync_btn = QPushButton("Загрузить в GitHub")
        self.sync_btn.clicked.connect(self._manual_sync)
        self.cycle_btn = QPushButton("Полный цикл: сортировка + GitHub")
        self.cycle_btn.clicked.connect(self._manual_cycle)
        self.stop_btn = QPushButton("Остановить задачу")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_task)
        row2.addWidget(self.sync_btn)
        row2.addWidget(self.cycle_btn)
        row2.addWidget(self.stop_btn)
        action_layout.addLayout(row2)
        work_layout.addWidget(action_group)

        self.status_label = QLabel("Состояние: ожидание")
        self.status_label.setStyleSheet("font-weight: 600; padding: 4px;")
        work_layout.addWidget(self.status_label)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(8000)
        self.log_view.setPlaceholderText("Программный журнал SortMate. Текст файлов и секреты сюда не записываются.")
        work_layout.addWidget(self.log_view, 1)
        self.tabs.addTab(work, "Работа и журнал")

        # Sorting rules
        sorting = QWidget()
        sorting_form = QFormLayout(sorting)
        self.sort_include = QPlainTextEdit()
        self.sort_include.setMaximumHeight(80)
        self.sort_exclude = QPlainTextEdit()
        self.sort_exclude.setMaximumHeight(150)
        self.sort_extensions = QPlainTextEdit()
        self.sort_extensions.setMaximumHeight(110)
        self.allow_file_trash = QCheckBox("Разрешить ИИ предлагать перенос ненужных файлов в .trash/SortMate/Files")
        self.allow_folder_trash = QCheckBox("Разрешить ИИ предлагать перенос ненужных пустых папок в .trash/SortMate/Folders")
        self.allow_new_roots = QCheckBox("Разрешить ИИ создавать новые папки в корне (по умолчанию запрещено)")
        self.max_read_mb = QSpinBox()
        self.max_read_mb.setRange(1, 50)
        self.max_read_mb.setSuffix(" МБ на файл для чтения")
        self.batch_size = QSpinBox()
        self.batch_size.setRange(1, 20)
        self.batch_size.setSuffix(" файлов в запросе")
        sorting_form.addRow("Обрабатывать только эти папки (пусто = все):", self.sort_include)
        sorting_form.addRow("Не трогать эти папки (по одной на строку):", self.sort_exclude)
        sorting_form.addRow("Не трогать эти расширения:", self.sort_extensions)
        sorting_form.addRow(self.allow_file_trash)
        sorting_form.addRow(self.allow_folder_trash)
        sorting_form.addRow(self.allow_new_roots)
        sorting_form.addRow("Лимит чтения содержимого:", self.max_read_mb)
        sorting_form.addRow("Размер пакета для ИИ:", self.batch_size)
        sorting_note = QLabel(
            "Фильтры здесь действуют на саму сортировку — исключённые файлы не читаются и не отправляются ИИ. "
            "Каждое правило — с новой строки; поддерживаются маски * и ?. Примеры: .obsidian, .trash, "
            "*backup*, *.env. Системные каталоги .obsidian, .trash, .stfolder, .git и .sortmate_trash "
            "защищены дополнительно и не могут быть включены в обработку. Файлы, помеченные ИИ как ненужные, "
            "не удаляются: они перемещаются в .trash/SortMate/Files с сохранением исходного пути."
        )
        sorting_note.setWordWrap(True)
        sorting_note.setStyleSheet("color: #777; padding: 8px;")
        sorting_form.addRow(sorting_note)
        self.tabs.addTab(sorting, "Правила сортировки")

        # API Profiles
        api_page = QWidget()
        api_layout = QVBoxLayout(api_page)
        api_note = QLabel(
            "Пять независимых профилей работают по порядку сверху вниз. Каждый профиль имеет собственные протокол, "
            "host, модель, уровень reasoning и API-ключ. Ошибка переключает на следующий профиль без задержки; "
            "после последнего — ожидание 15 секунд и новый круг. Поддерживаются OpenAI-compatible, Gemini REST "
            "и Anthropic Messages. Для локальных Ollama/LM Studio OpenAI-compatible ключ можно оставить пустым. Примеры Base URL: https://api.openai.com/v1; "
            "https://generativelanguage.googleapis.com/v1beta; https://api.anthropic.com. "
            "Другие сервисы подключаются, когда их API совместим с OpenAI Chat Completions. Уровень reasoning "
            "зависит от поддержки конкретной модели; при ошибке параметра выбери «По умолчанию»."
        )
        api_note.setWordWrap(True)
        api_note.setStyleSheet("color: #777; padding: 6px;")
        api_layout.addWidget(api_note)
        self.profile_widgets: list[ApiProfileWidgets] = []
        for i in range(5):
            profile = ApiProfileWidgets()
            self.profile_widgets.append(profile)
            group = QGroupBox(f"API-профиль №{i + 1}")
            form = QFormLayout(group)
            form.addRow(profile.enabled)
            form.addRow("Название:", profile.name)
            form.addRow("Протокол:", profile.protocol)
            form.addRow("Host / Base URL:", profile.base_url)
            form.addRow("Модель:", profile.model)
            form.addRow("Уровень рассуждения:", profile.thinking)
            form.addRow("API-ключ:", profile.key)
            form.addRow(profile.remove_key)
            api_layout.addWidget(group)
        api_layout.addStretch(1)
        api_scroll = QScrollArea()
        api_scroll.setWidgetResizable(True)
        api_scroll.setWidget(api_page)
        self.tabs.addTab(api_scroll, "ИИ и API")

        # Prompt
        prompt_page = QWidget()
        prompt_layout = QVBoxLayout(prompt_page)
        prompt_hint = QLabel("Промпт загружается перед каждым анализом. Встроенные программные проверки безопасности нельзя отменить промптом.")
        prompt_hint.setWordWrap(True)
        prompt_layout.addWidget(prompt_hint)
        prompt_buttons = QHBoxLayout()
        reset_prompt = QPushButton("Вернуть рекомендуемый промпт SortMate")
        reset_prompt.clicked.connect(lambda: self.prompt_edit.setPlainText(DEFAULT_PROMPT))
        prompt_buttons.addWidget(reset_prompt)
        prompt_buttons.addStretch(1)
        prompt_layout.addLayout(prompt_buttons)
        self.prompt_edit = QPlainTextEdit()
        prompt_layout.addWidget(self.prompt_edit, 1)
        self.tabs.addTab(prompt_page, "Системный промпт")

        # Schedule
        schedule = QWidget()
        schedule_form = QFormLayout(schedule)
        self.schedule_enabled = QCheckBox("Включить ежедневный плановый запуск")
        self.schedule_time = QTimeEdit(QTime(22, 0))
        self.schedule_time.setDisplayFormat("HH:mm")
        self.autostart = QCheckBox("Запускать SortMate при входе в Windows (без окна)")
        schedule_form.addRow(self.schedule_enabled)
        schedule_form.addRow("Время:", self.schedule_time)
        schedule_form.addRow(self.autostart)
        sched_note = QLabel("Плановый запуск сортирует только изменённые файлы, затем при включённой интеграции синхронизирует GitHub. Если ПК был выключен, пропущенная проверка запускается после следующего старта приложения.")
        sched_note.setWordWrap(True)
        sched_note.setStyleSheet("color: #777; padding: 8px;")
        schedule_form.addRow(sched_note)
        self.tabs.addTab(schedule, "Расписание")

        # GitHub
        github = QWidget()
        github_form = QFormLayout(github)
        self.github_enabled = QCheckBox("Включить синхронизацию с GitHub")
        self.github_owner = QLineEdit()
        self.github_repo = QLineEdit()
        self.github_branch = QLineEdit()
        self.github_token = QLineEdit()
        self.github_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.github_token.setPlaceholderText("Fine-grained PAT")
        self.github_saved = bool(get_github_token())
        self.github_token.setPlaceholderText("Токен сохранён — оставь пустым, чтобы не менять" if self.github_saved else "Fine-grained PAT")
        self.github_remove = QCheckBox("Удалить сохранённый GitHub-токен")
        self.github_include = QPlainTextEdit(); self.github_include.setMaximumHeight(70)
        self.github_exclude = QPlainTextEdit(); self.github_exclude.setMaximumHeight(130)
        self.github_extensions = QPlainTextEdit(); self.github_extensions.setMaximumHeight(100)
        self.github_max_mb = QSpinBox(); self.github_max_mb.setRange(1, 100); self.github_max_mb.setSuffix(" МБ на файл")
        github_form.addRow(self.github_enabled)
        github_form.addRow("Владелец:", self.github_owner)
        github_form.addRow("Репозиторий:", self.github_repo)
        github_form.addRow("Ветка:", self.github_branch)
        github_form.addRow("Fine-grained PAT:", self.github_token)
        github_form.addRow(self.github_remove)
        github_form.addRow("Включать только эти папки (пусто = все):", self.github_include)
        github_form.addRow("Исключить папки:", self.github_exclude)
        github_form.addRow("Исключить расширения:", self.github_extensions)
        github_form.addRow("Максимальный размер файла:", self.github_max_mb)
        github_note = QLabel("Фильтры GitHub независимы от фильтров сортировки. Исключённые здесь файлы не отправляются в репозиторий. Указанный репозиторий должен быть Private. PAT: Contents Read and write + Metadata Read-only.")
        github_note.setWordWrap(True); github_note.setStyleSheet("color: #777; padding: 8px;")
        github_form.addRow(github_note)
        github_scroll = QScrollArea()
        github_scroll.setWidgetResizable(True)
        github_scroll.setWidget(github)
        self.tabs.addTab(github_scroll, "GitHub")

        footer = QHBoxLayout()
        self.save_btn = QPushButton("Сохранить настройки")
        self.save_btn.clicked.connect(self._save_settings_dialog)
        self.hide_btn = QPushButton("Свернуть в трей")
        self.hide_btn.clicked.connect(self.hide)
        footer.addStretch(1); footer.addWidget(self.save_btn); footer.addWidget(self.hide_btn)
        outer.addLayout(footer)
        self.setCentralWidget(central)

    # ---------- loading and saving ----------
    def _load_settings(self) -> None:
        d = self.settings.data
        self.root_edit.setText(str(d.get("root_folder", "")))
        self.sort_include.setPlainText(str(d.get("sort_include_folders", "")))
        self.sort_exclude.setPlainText(str(d.get("sort_exclude_folders", "")))
        self.sort_extensions.setPlainText(str(d.get("sort_exclude_extensions", "")))
        self.allow_file_trash.setChecked(bool(d.get("allow_ai_file_trash", True)))
        self.allow_folder_trash.setChecked(bool(d.get("allow_ai_empty_folder_trash", True)))
        self.allow_new_roots.setChecked(bool(d.get("allow_new_top_level_folders", False)))
        self.max_read_mb.setValue(int(d.get("max_file_mb", 4)))
        self.batch_size.setValue(int(d.get("batch_size", 8)))
        self.prompt_edit.setPlainText(str(d.get("system_prompt", "")))
        self.schedule_enabled.setChecked(bool(d.get("schedule_enabled", True)))
        tm = QTime.fromString(str(d.get("schedule_time", "22:00")), "HH:mm")
        self.schedule_time.setTime(tm if tm.isValid() else QTime(22, 0))
        self.autostart.setChecked(bool(d.get("autostart", False)))
        for i, w in enumerate(self.profile_widgets):
            p = d.get("api_profiles", [])[i]
            w.enabled.setChecked(bool(p.get("enabled", False)))
            w.name.setText(str(p.get("name", f"API {i+1}")))
            idx = w.protocol.findText(str(p.get("protocol", "OpenAI-compatible")))
            w.protocol.setCurrentIndex(max(0, idx))
            w.base_url.setText(str(p.get("base_url", "")))
            w.model.setText(str(p.get("model", "")))
            j = w.thinking.findData(str(p.get("thinking", "default")))
            w.thinking.setCurrentIndex(max(0, j))
            w.saved_key = bool(get_profile_key(i, legacy_fallback=(w.protocol.currentText() == "Gemini REST")))
            w.key.setPlaceholderText("Ключ сохранён — оставь поле пустым" if w.saved_key else "API-ключ")
        self.github_enabled.setChecked(bool(d.get("github_enabled", False)))
        self.github_owner.setText(str(d.get("github_owner", "")))
        self.github_repo.setText(str(d.get("github_repo", "")))
        self.github_branch.setText(str(d.get("github_branch", "main")))
        self.github_include.setPlainText(str(d.get("github_include_folders", "")))
        self.github_exclude.setPlainText(str(d.get("github_exclude_folders", "")))
        self.github_extensions.setPlainText(str(d.get("github_exclude_extensions", "")))
        self.github_max_mb.setValue(int(d.get("github_max_file_mb", 20)))

    def _collect_form_data(self) -> dict[str, Any]:
        return {
            "root_folder": self.root_edit.text().strip(),
            "sort_include_folders": self.sort_include.toPlainText(),
            "sort_exclude_folders": self.sort_exclude.toPlainText(),
            "sort_exclude_extensions": self.sort_extensions.toPlainText(),
            "allow_ai_file_trash": self.allow_file_trash.isChecked(),
            "allow_ai_empty_folder_trash": self.allow_folder_trash.isChecked(),
            "allow_new_top_level_folders": self.allow_new_roots.isChecked(),
            "max_file_mb": self.max_read_mb.value(),
            "batch_size": self.batch_size.value(),
            "system_prompt": self.prompt_edit.toPlainText().strip(),
            "schedule_enabled": self.schedule_enabled.isChecked(),
            "schedule_time": self.schedule_time.time().toString("HH:mm"),
            "autostart": self.autostart.isChecked(),
            "github_enabled": self.github_enabled.isChecked(),
            "github_owner": self.github_owner.text().strip(),
            "github_repo": self.github_repo.text().strip(),
            "github_branch": self.github_branch.text().strip() or "main",
            "github_include_folders": self.github_include.toPlainText(),
            "github_exclude_folders": self.github_exclude.toPlainText(),
            "github_exclude_extensions": self.github_extensions.toPlainText(),
            "github_max_file_mb": self.github_max_mb.value(),
            "api_profiles": [
                {
                    "enabled": w.enabled.isChecked(), "name": w.name.text().strip() or f"API {i+1}",
                    "protocol": w.protocol.currentText(), "base_url": w.base_url.text().strip(),
                    "model": w.model.text().strip(), "thinking": w.thinking.currentData(),
                } for i, w in enumerate(self.profile_widgets)
            ],
        }

    def _save_all(self, show_message: bool = False) -> bool:
        old_autostart = bool(self.settings.data.get("autostart", False))
        new_data = self._collect_form_data()
        try:
            if old_autostart != new_data["autostart"]:
                set_autostart(new_data["autostart"])
            for i, w in enumerate(self.profile_widgets):
                if w.remove_key.isChecked():
                    set_profile_key(i, "")
                    w.saved_key = False
                    w.remove_key.setChecked(False)
                if w.key.text().strip():
                    set_profile_key(i, w.key.text().strip())
                    w.key.clear(); w.saved_key = True
                w.key.setPlaceholderText("Ключ сохранён — оставь поле пустым" if w.saved_key else "API-ключ (для локального OpenAI-compatible может быть пустым)")
            if self.github_remove.isChecked():
                set_secret("github_token", "")
                self.github_remove.setChecked(False)
                self.github_saved = False
            if self.github_token.text().strip():
                set_secret("github_token", self.github_token.text().strip())
                self.github_token.clear()
                self.github_saved = True
            self.github_token.setPlaceholderText("Токен сохранён — оставь пустым, чтобы не менять" if self.github_saved else "Fine-grained PAT")
            self.settings.data.update(new_data)
            self.settings.save()
            self._append_log("Настройки сохранены.")
            if show_message:
                QMessageBox.information(self, "SortMate", "Настройки сохранены.")
            return True
        except Exception as exc:
            QMessageBox.warning(self, "Ошибка сохранения", str(exc))
            return False

    def _save_settings_dialog(self) -> None:
        self._save_all(True)

    # ---------- tray ----------
    def _build_tray(self) -> None:
        pixmap = QPixmap(64, 64); pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap); painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QColor("#2476D2")); painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(4, 4, 56, 56, 12, 12)
        painter.setPen(QColor("white")); painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "S")
        painter.end()
        self.tray = QSystemTrayIcon(QIcon(pixmap), self)
        self.tray.setToolTip("SortMate — файловый архивариус")
        menu = QMenu()
        open_action = QAction("Открыть SortMate", self); open_action.triggered.connect(self.show_window)
        scan_action = QAction("Проверить изменённые файлы", self); scan_action.triggered.connect(self._manual_scan)
        full_action = QAction("Сортировать все файлы", self); full_action.triggered.connect(self._manual_full_sort)
        sync_action = QAction("Загрузить в GitHub", self); sync_action.triggered.connect(self._manual_sync)
        cycle_action = QAction("Полный цикл", self); cycle_action.triggered.connect(self._manual_cycle)
        stop_action = QAction("Остановить задачу", self); stop_action.triggered.connect(self._stop_task)
        quit_action = QAction("Выход", self); quit_action.triggered.connect(self.quit_app)
        for item in (open_action,): menu.addAction(item)
        menu.addSeparator()
        for item in (scan_action, full_action, sync_action, cycle_action, stop_action): menu.addAction(item)
        menu.addSeparator(); menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._tray_activated)
        self.tray.show()

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in {QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick}:
            self.show_window()

    def show_window(self) -> None:
        self.show(); self.raise_(); self.activateWindow()

    # ---------- file and task operations ----------
    def _choose_root(self) -> None:
        picked = QFileDialog.getExistingDirectory(self, "Выбери корень", self.root_edit.text() or str(Path.home()))
        if picked:
            self.root_edit.setText(picked)

    def _start_task(self, name: str, task: Callable[[Callable[[str], None], threading.Event], object],
                    on_success: Callable[[object], None] | None = None) -> None:
        if self.worker is not None and self.worker.isRunning():
            self.tray.showMessage("SortMate", "Другая задача уже выполняется.", QSystemTrayIcon.MessageIcon.Information, 3500)
            return
        if not self._save_all(False):
            return
        self.current_task = name
        self._append_log(f"Старт задачи: {name}.")
        self._set_busy(True, f"Состояние: {name}…")
        self.worker = TaskWorker(task)
        self.worker.progress.connect(self._append_log)
        self.worker.succeeded.connect(lambda result: self._task_success(result, on_success))
        self.worker.failed.connect(self._task_error)
        self.worker.finished.connect(self.worker.deleteLater)
        self.worker.start()

    def _set_busy(self, busy: bool, status: str = "") -> None:
        for button in (self.scan_btn, self.full_btn, self.sync_btn, self.cycle_btn, self.save_btn):
            button.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)
        if status:
            self.status_label.setText(status)

    def _stop_task(self) -> None:
        if self.worker is not None and self.worker.isRunning():
            self._append_log("Получена команда остановки. Текущий HTTP-запрос может закончиться по сетевому тайм-ауту.")
            self.worker.cancel()
            self.status_label.setText("Состояние: остановка…")

    def _task_success(self, result: object, callback: Callable[[object], None] | None) -> None:
        name = self.current_task
        self.worker = None
        self._set_busy(False, f"Состояние: {name} завершено")
        self._append_log(f"Задача «{name}» завершена успешно.")
        if callback:
            callback(result)
        else:
            self.tray.showMessage("SortMate", f"Задача «{name}» завершена.", QSystemTrayIcon.MessageIcon.Information, 4000)

    def _task_error(self, message: str) -> None:
        name = self.current_task
        self.worker = None
        self._set_busy(False, f"Состояние: ошибка — {name}")
        self._append_log(f"Задача «{name}» завершилась с ошибкой: {message}")
        if name == "плановый запуск":
            today = datetime.now().astimezone().date().isoformat()
            if "остановлена пользователем" in message.lower():
                self.state.data["scheduled_attempt_date"] = today
            else:
                self.state.data["scheduled_attempt_date"] = ""
            self.state.save()
        self.tray.showMessage("SortMate — ошибка", message[:250], QSystemTrayIcon.MessageIcon.Warning, 7000)
        if self.isVisible():
            QMessageBox.warning(self, "Ошибка SortMate", message)

    def _after_manual_sort(self, result: object) -> None:
        today = datetime.now().astimezone().date().isoformat()
        if not self.settings.data.get("schedule_enabled") or self.state.data.get("scheduled_success_date") == today:
            return
        time_text = str(self.settings.data.get("schedule_time", "22:00"))
        answer = QMessageBox.question(
            self, "Плановая проверка на сегодня",
            f"Оставить ли плановую проверку ещё и на сегодня в {time_text}?\n\n"
            "Да — выполнить по расписанию. Нет — пропустить до завтра.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer == QMessageBox.StandardButton.No:
            self.state.data["scheduled_attempt_date"] = today
            self.state.save()
            self._append_log("Плановый запуск на сегодня пропущен по выбору пользователя.")
        else:
            self._append_log(f"Плановая проверка оставлена в расписании на {time_text}.")

    def _manual_scan(self) -> None:
        self._start_task("проверка изменённых файлов", lambda log, stop: FileOrganizer(self.settings, self.state, log, stop).scan_and_organize(), self._after_manual_sort)

    def _manual_full_sort(self) -> None:
        answer = QMessageBox.warning(
            self, "Полная пересортировка",
            "Будут повторно проанализированы ВСЕ файлы, не попавшие в исключения. Некоторые файлы могут быть перемещены в другие существующие папки или в .trash/SortMate/Files. Продолжить?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_task("полная пересортировка всех файлов", lambda log, stop: FileOrganizer(self.settings, self.state, log, stop).scan_and_organize(force_full=True), self._after_manual_sort)

    def _manual_sync(self) -> None:
        self._start_task("синхронизация GitHub", lambda log, stop: GitHubSync(self.settings, self.state, log, stop).sync())

    def _manual_cycle(self) -> None:
        def task(log: Callable[[str], None], stop: threading.Event) -> object:
            sort_result = FileOrganizer(self.settings, self.state, log, stop).scan_and_organize()
            git_result = None
            if self.settings.data.get("github_enabled"):
                git_result = GitHubSync(self.settings, self.state, log, stop).sync()
            else:
                log("GitHub выключен; цикл завершён после сортировки.")
            return {"sort": sort_result, "github": git_result}
        self._start_task("полный цикл", task)

    # ---------- schedule ----------
    def _check_schedule(self) -> None:
        if not self.settings.data.get("schedule_enabled") or not self.settings.data.get("root_folder"):
            return
        today = datetime.now().astimezone().date().isoformat()
        if self.state.data.get("scheduled_attempt_date") == today:
            return
        tm = str(self.settings.data.get("schedule_time", "22:00"))
        try: hour, minute = map(int, tm.split(":"))
        except Exception: hour, minute = 22, 0
        now = datetime.now().astimezone()
        if (now.hour, now.minute) < (hour, minute) or (self.worker is not None and self.worker.isRunning()):
            return
        self.state.data["scheduled_attempt_date"] = today
        self.state.save()
        self._append_log(f"Наступило плановое время {tm}; запускаю инкрементальную сортировку.")
        def task(log: Callable[[str], None], stop: threading.Event) -> object:
            sort_result = FileOrganizer(self.settings, self.state, log, stop).scan_and_organize()
            git_result = None
            if self.settings.data.get("github_enabled"):
                git_result = GitHubSync(self.settings, self.state, log, stop).sync()
            self.state.data["scheduled_success_date"] = today
            self.state.save()
            return {"sort": sort_result, "github": git_result}
        self._start_task("плановый запуск", task)

    # ---------- journal ----------
    def _load_log(self) -> None:
        try:
            if LOG_PATH.exists():
                self.log_view.setPlainText("\n".join(LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()[-8000:]))
        except Exception:
            pass

    def _append_log(self, message: str) -> None:
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {message}"
        self.log_view.appendPlainText(line)
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size >= 5 * 1024 * 1024:
                for n in (3, 2, 1):
                    src = LOG_PATH if n == 1 else LOG_PATH.with_suffix(f".{n-1}.log")
                    dst = LOG_PATH.with_suffix(f".{n}.log")
                    if src.exists():
                        if dst.exists():
                            dst.unlink()
                        src.replace(dst)
            with LOG_PATH.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def quit_app(self) -> None:
        if self.worker is not None and self.worker.isRunning():
            self.tray.showMessage("SortMate", "Сначала останови текущую задачу.", QSystemTrayIcon.MessageIcon.Warning, 4000)
            return
        self._allow_close = True
        self.tray.hide()
        QApplication.quit()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._allow_close:
            event.accept()
        else:
            event.ignore()
            self.hide()
            self.tray.showMessage("SortMate", "Приложение продолжает работать в системном трее.", QSystemTrayIcon.MessageIcon.Information, 3000)
