"""The question before the window closes.

A click on the window's X is held back and the page is asked: it knows what is open —
the setup's unsaved changes, pages edited in the PDF module, a run that is still going.
With nothing to lose it lets the window go at once; otherwise it shows what would be
lost and offers to save. Three rules keep it from ever trapping anybody in the window:

* the page has ACK_SECONDS to answer. If it can't (still loading, or stuck), Windows'
  own message box asks instead, and a second click on the X closes;
* when Windows is shutting down or signing out, the window goes without a question
  (autosave has the setup);
* closing stops the worker process and ends the program, so no invisible ColSift is
  left finishing a run nobody is waiting for.
"""

from __future__ import annotations

import sys
import threading
import time

ACK_SECONDS = 4.0
# the jobs that write files; the others (Count, Find, dashboards…) only read, and can
# simply be stopped
WRITES = {"run": "A run", "run_setup": "A run", "convert": "Convert to Parquet", "data_combine": "Combine",
          "data_export": "An export", "data_compare": "Compare", "data_sql": "A SQL query", "find_export": "A bulk search export"}


def shutting_down() -> bool:
    """Is Windows closing everything (shut down, restart, sign out)?"""
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        return bool(ctypes.windll.user32.GetSystemMetrics(0x2000))      # SM_SHUTTINGDOWN
    except Exception:  # noqa: BLE001
        return False


def ask_natively() -> bool:
    """Windows' own yes/no box, for when the page can't show one. True: close."""
    if not sys.platform.startswith("win"):
        return True
    try:
        import ctypes
        # yes/no, warning icon, "No" is the default, on top
        got = ctypes.windll.user32.MessageBoxW(
            None, "ColSift is not answering, so it can't say whether something is unsaved.\n\nClose it anyway?",
            "Close ColSift", 0x4 | 0x30 | 0x100 | 0x40000)
        return got == 6
    except Exception:  # noqa: BLE001
        return True


class CloseGuard:
    """Holds the window's closing until the page (or the person) says so.

    ask(payload)  shows the question in the page; may block, so it runs on a thread
    destroy()     closes the window for good
    stop_work()   stops whatever is running
    work()        the kind of the running job, or ""
    """

    def __init__(self, ask, destroy, stop_work=lambda: None, work=lambda: "", log=lambda s: None,
                 fallback=ask_natively, ending=shutting_down, ack_seconds: float = ACK_SECONDS):
        self.ask, self.destroy, self.stop_work, self.work, self.log = ask, destroy, stop_work, work, log
        self.fallback, self.ending, self.ack_seconds = fallback, ending, ack_seconds
        self.sure = False             # the answer was "close"
        self.waiting = 0.0            # when the page was last asked, 0 when it has answered
        self.boxed = False            # the native box is up
        self._n = 0
        self._lock = threading.Lock()

    def on_closing(self) -> bool:
        """pywebview's closing event: False keeps the window open. It runs on the window's
        own thread, so nothing here may wait for the page."""
        if self.sure or self.ending():
            self.sure = True
            return True
        with self._lock:
            if self.waiting and time.monotonic() - self.waiting > self.ack_seconds / 2 and not self.boxed:
                self.sure = True      # asked again while the page stays silent: let go
                self.log("close: the page did not answer, closed on the second request")
                return True
            self.waiting = time.monotonic()
            self._n += 1
            n = self._n
        threading.Thread(target=self._ask, args=(n,), daemon=True).start()
        threading.Thread(target=self._watch, args=(n,), daemon=True).start()
        return False

    def _ask(self, n: int) -> None:
        kind = self.work()
        self.ask({"n": n, "work": WRITES.get(kind, ""), "kind": kind})

    def _watch(self, n: int) -> None:
        time.sleep(self.ack_seconds)
        with self._lock:
            if not self.waiting or n != self._n or self.sure:
                return
            self.boxed = True
        try:
            yes = self.fallback()
        finally:
            with self._lock:
                self.boxed, self.waiting = False, 0.0
        if yes:
            self.log("close: the page did not answer, closed after the native question")
            self.close()

    def heard(self) -> None:
        """The page has the question (it is showing it, or is about to say close)."""
        with self._lock:
            self.waiting = 0.0

    def close(self) -> None:
        self.heard()
        self.sure = True
        try:
            self.stop_work()
        finally:
            # not on the thread the page is waiting on: its answer should still get back
            threading.Thread(target=self._destroy, daemon=True).start()

    def _destroy(self) -> None:
        time.sleep(0.05)
        self.destroy()
