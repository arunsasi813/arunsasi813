"""The question before the window closes: held back, asked, answered — and never a trap."""

import threading
import time

import closing
import prefs


class Win:
    def __init__(self, page="silent", box=True, kind="", ending=False):
        self.asked, self.log, self.boxes, self.gone, self.stopped = [], [], 0, threading.Event(), 0
        self.page, self.box = page, box
        self.g = closing.CloseGuard(self.ask, self.destroy, stop_work=self.stop, work=lambda: kind, log=self.log.append,
                                    fallback=self.native, ending=lambda: ending, ack_seconds=0.4)

    def ask(self, p):
        self.asked.append(p)
        if self.page == "stuck":
            time.sleep(30)
        elif self.page == "asks":
            self.g.heard()
        elif self.page == "nothing to lose":
            self.g.heard()
            self.g.close()

    def native(self):
        self.boxes += 1
        return self.box

    def stop(self):
        self.stopped += 1

    def destroy(self):               # as pywebview does it: the closing event comes round again
        if self.g.on_closing():
            self.gone.set()


def test_nothing_to_lose_closes_at_once():
    w = Win("nothing to lose")
    assert w.g.on_closing() is False
    assert w.gone.wait(1) and w.stopped == 1 and w.boxes == 0


def test_the_question_keeps_the_window_until_answered():
    w = Win("asks", kind="convert")
    assert w.g.on_closing() is False
    time.sleep(0.7)                  # longer than the page gets to answer: it did answer
    assert not w.gone.is_set() and w.boxes == 0 and w.stopped == 0
    assert w.asked[0]["work"] == "Convert to Parquet"
    assert w.g.on_closing() is False, "a second X asks again, it does not close"
    w.g.close()
    assert w.gone.wait(1)


def test_reading_jobs_are_not_something_to_lose():
    w = Win("asks", kind="count")
    w.g.on_closing()
    time.sleep(0.05)
    assert w.asked[0]["work"] == ""


def test_a_stuck_page_gets_the_native_question():
    yes, no = Win("stuck", box=True), Win("stuck", box=False)
    assert yes.g.on_closing() is False and no.g.on_closing() is False
    assert yes.gone.wait(2) and yes.boxes == 1
    time.sleep(0.1)
    assert no.boxes == 1 and not no.gone.is_set()
    assert no.g.on_closing() is False, "No keeps it open, and the next X asks again"


def test_a_second_x_on_a_stuck_page_closes():
    w = Win("stuck")
    assert w.g.on_closing() is False
    time.sleep(0.25)
    assert w.g.on_closing() is True and w.log


def test_shutting_down_is_not_held_up():
    w = Win("asks", ending=True)
    assert w.g.on_closing() is True and not w.asked


def test_the_setting(tmp_path, monkeypatch):
    assert prefs.clean({})["confirm_close"] == "unsaved"
    assert prefs.clean({"confirm_close": "never"})["confirm_close"] == "never"
    assert prefs.clean({"confirm_close": "?"})["confirm_close"] == "unsaved"


def test_the_app_closes_its_window_and_stops_the_worker(monkeypatch):
    import app

    class Proc:
        alive = True

        def join(self, timeout=None):
            pass

        def is_alive(self):
            return self.alive

        def terminate(self):
            self.alive = False

    class Window:
        gone = threading.Event()

        def destroy(self):
            assert app._closer().on_closing() is True
            self.gone.set()

    p = Proc()
    monkeypatch.setattr(app, "_CLOSER", None)
    monkeypatch.setattr(app, "_WINDOW", Window())
    monkeypatch.setitem(app._CHILD, "proc", p)
    try:
        assert app.Api().close_now()["ok"] is True
        assert Window.gone.wait(2) and not p.alive and app._CANCEL.is_set()
    finally:
        app._CANCEL.clear()
