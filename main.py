from __future__ import annotations
import argparse
import sys
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon
from config import APP_NAME, VERSION, SettingsStore, StateStore
from ui import MainWindow


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    app = QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    if not QSystemTrayIcon.isSystemTrayAvailable():
        QMessageBox.critical(None, APP_NAME, "Системный трей недоступен.")
        return 2
    window = MainWindow(SettingsStore(), StateStore())
    if args.show:
        window.show_window()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
