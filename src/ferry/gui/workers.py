"""Run engine calls off the UI thread."""

from __future__ import annotations

import threading
import traceback

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from ..events import Events


class Signals(QObject):
    done = Signal(object)
    error = Signal(str)
    trust = Signal(object)                   # a TrustError: ask the user, then retry
    log = Signal(str, str)
    stage = Signal(str)
    progress = Signal(str, object, object)   # object: byte counts exceed 32-bit ints


def tell(signal, *args) -> bool:
    """Emit, unless the window that listens is gone (the app was closed while a job was still waiting on a
    server). A job must never fail, or roll a change back, because nobody is left to hear its progress."""
    try:
        signal.emit(*args)
        return True
    except RuntimeError:                     # "Signal source has been deleted"
        return False


class QtEvents(Events):
    def __init__(self, signals: Signals):
        self.s = signals
        self.cancel_flag = threading.Event()

    def log(self, message, level="info"):
        tell(self.s.log, message, level)

    def stage(self, text):
        tell(self.s.stage, text)

    def progress(self, label, done, total):
        tell(self.s.progress, label, done, total)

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
        from ..trust import TrustError

        try:
            res = self.fn(*self.args, events=self.events) if self.events else self.fn(*self.args)
            tell(self.signals.done, res)
        except TrustError as e:
            tell(self.signals.trust, e)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            tell(self.signals.error, f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
        finally:
            Task._alive.discard(self)

    def cancel(self):
        if self.events:
            self.events.cancel_flag.set()


def safe(cb):
    """Wrap a callback so a result arriving after its window was closed is dropped quietly."""
    if cb is None:
        return None

    def run(*a):
        try:
            cb(*a)
        except RuntimeError as e:
            if "already deleted" not in str(e):
                raise

    return run


def ask_trust(err) -> bool:
    """Show a host's fingerprint and ask whether to trust it. Saves the answer when yes."""
    from PySide6.QtWidgets import QApplication, QMessageBox

    from ..trust import accept

    what = "certificate" if err.kind == "tls" else "SSH host key"
    where = ("Proxmox: Datacenter → node → System → Certificates (SHA-256 fingerprint)" if err.kind == "tls" else
             "on the server run: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub  (or the _rsa_ key)")
    box = QMessageBox(QApplication.activeWindow())
    if err.changed:
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Server identity changed")
        box.setText(f"<b>The {what} of {err.host}:{err.port} has changed.</b>")
        box.setInformativeText(
            f"Before: {err.old}\nNow:    {err.fingerprint}\n\nThis happens when a server is reinstalled or gets a new "
            "certificate, but it can also mean someone is intercepting the connection. Only continue if you know why "
            f"it changed. To check it, {where}.")
        yes = box.addButton("Trust the new one", QMessageBox.AcceptRole)
    else:
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("First connection")
        box.setText(f"<b>First connection to {err.host}:{err.port}.</b> Is this the right server?")
        box.setInformativeText(
            f"{what.capitalize()} fingerprint:\n{err.fingerprint}\n\nFerry will remember it and warn you if it ever "
            f"changes. To compare it, {where}.")
        yes = box.addButton("Trust and continue", QMessageBox.AcceptRole)
    box.addButton(QMessageBox.Cancel)
    box.exec()
    if box.clickedButton() is yes:
        accept(err)
        return True
    return False


def start(fn, *args, on_done=None, on_error=None, with_events=False) -> Task:
    t = Task(fn, *args, with_events=with_events)
    if on_done:
        t.signals.done.connect(safe(on_done))
    err_cb = safe(on_error) if on_error else None
    if err_cb:
        t.signals.error.connect(err_cb)

    def on_trust(e):
        if not with_events:
            if ask_trust(e):
                start(fn, *args, on_done=on_done, on_error=on_error)   # same job again, now trusted
            elif err_cb:
                err_cb(f"Not trusted: {e}")
            return
        # a job with live progress stops before it changes anything when it meets an unknown host:
        # ask now, and let the user start it again (its progress view belongs to the first run)
        trusted = ask_trust(e)
        if err_cb:
            err_cb(f"{e.host} is now trusted. Nothing was changed yet: start the step again to continue."
                   if trusted else f"Not trusted: {e}")

    t.signals.trust.connect(on_trust)
    Task._alive.add(t)
    QThreadPool.globalInstance().start(t)
    return t
