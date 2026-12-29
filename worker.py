from __future__ import annotations
import threading
from typing import Callable
from PySide6.QtCore import QThread, Signal


class TaskWorker(QThread):
    progress = Signal(str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, task: Callable[[Callable[[str], None], threading.Event], object]):
        super().__init__()
        self.task = task
        self.stop_event = threading.Event()

    def cancel(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            result = self.task(self.progress.emit, self.stop_event)
            if self.stop_event.is_set():
                self.progress.emit("Задача завершилась после получения команды остановки.")
            self.succeeded.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))
