"""Run engine calls off the UI thread."""

from __future__ import annotations

import threading
import traceback

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from ..events import Events


class Signals(QObject):
    done = Signal(object)
    error = Signal(str)
    log = Signal(str, str)
    stage = Signal(str)
    progress = Signal(str, object, object)   # object: byte counts exceed 32-bit ints


class QtEvents(Events):
    def __init__(self, signals: Signals):
        self.s = signals
        self.cancel_flag = threading.Event()

    def log(self, message, level="info"):
        self.s.log.emit(message, level)

    def stage(self, text):
        self.s.stage.emit(text)

    def progress(self, label, done, total):
        self.s.progress.emit(label, done, total)

    def is_cancelled(self):
        return self.cancel_flag.is_set()


class Task(QRunnable):
    """Run fn(*args) in the thread pool. If with_events, fn also receives events=QtEvents."""

    _alive: set["Task"] = set()   # keep Python objects alive until finished

    def __init__(self, fn, *args, with_events: bool = False):
        super().__init__()
        self.setAutoDelete(False)
        self.fn, self.args = fn, args
        self.signals = Signals()
        self.events = QtEvents(self.signals) if with_events else None

    def run(self):
        try:
            res = self.fn(*self.args, events=self.events) if self.events else self.fn(*self.args)
            self.signals.done.emit(res)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self.signals.error.emit(f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
        finally:
            Task._alive.discard(self)

    def cancel(self):
        if self.events:
            self.events.cancel_flag.set()


def start(fn, *args, on_done=None, on_error=None, with_events=False) -> Task:
    t = Task(fn, *args, with_events=with_events)
    if on_done:
        t.signals.done.connect(on_done)
    if on_error:
        t.signals.error.connect(on_error)
    Task._alive.add(t)
    QThreadPool.globalInstance().start(t)
    return t
