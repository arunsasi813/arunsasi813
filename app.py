"""
ColSift — desktop shell.

    pip install pywebview polars fastexcel
    python app.py

Build a lean Windows exe with build.py (see nuitka-build.txt for the details).
"""

from __future__ import annotations

import faulthandler
import functools
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path


def _webview():
    """pywebview, imported when the window needs it — not at module level: every
    worker process imports this module again, and must not load the GUI with it."""
    import webview
    return webview

# Read-only bundle dir (ui.html travels with the exe); the writable dir is separate —
# under Nuitka onefile they are NOT the same place. engine.py owns the writable rule.
HERE = Path(__file__).resolve().parent
UI = HERE / "ui.html"
STUDIO = HERE / "studio.html"          # Measure Studio, with ColSift's hooks (studio_embed.py)
PDFAPP = HERE / "pdf.html"             # the PDF module; its libraries come from vendor/
VENDOR = HERE / "vendor"

# pywebview walks every PUBLIC attribute of the js_api object to build its JS shim.
# A webview.Window hanging off `self` sends it into the native GUI objects, where the
# EdgeChromium backend dies comparing a .NET Rectangle. So Api holds no state at all —
# the window and the run flag live at module level.
_WINDOW: "webview.Window | None" = None
_BUSY = threading.Event()
_CANCEL = threading.Event()

# polars and the engine take a moment to import. The window opens first; the import
# runs beside it and the first call that needs the engine waits for it.
_MODS: dict = {}
_LOADED = threading.Event()


def _load_modules() -> None:
    try:
        import analysis as A
        import engine as E
        import formula as F
        import datamgr as D
        import workspace as W
        _MODS.update(A=A, E=E, F=F, W=W, D=D)
        try:
            import prefs
            prefs.apply()                  # this PC's performance profile
        except Exception:  # noqa: BLE001 — the defaults are fine
            traceback.print_exc()
    except Exception as exc:  # noqa: BLE001 — reported by the first call that needs it
        _MODS["error"] = exc
        traceback.print_exc()
    finally:
        _LOADED.set()


def _m():
    if not _LOADED.is_set():
        _LOADED.wait()
    if "error" in _MODS:
        raise RuntimeError(f"The engine could not start: {_MODS['error']}")
    return _MODS["E"], _MODS["A"], _MODS["F"], _MODS["W"]


def _dm():
    _m()
    return _MODS["D"]


# files the PDF module streams in and out, a few MB per call
CHUNK = 2 << 20
_SAVES: dict[str, dict] = {}
PDF_EXT = {".pdf"}
IMAGE_EXT = {".png", ".jpg", ".jpeg"}


_OCR: dict = {}
_OCR_LOCK = threading.Lock()


# fonts that have Latin, Greek, Cyrillic, Hebrew and Arabic letters, in the order tried
_FONTS = ["arial.ttf", "segoeui.ttf", "tahoma.ttf", "DejaVuSans.ttf"]
_FONT_DIRS = [Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Fonts",
              Path("/usr/share/fonts/truetype/dejavu"), Path("/Library/Fonts")]


def _unicode_font() -> Path | None:
    for name in _FONTS:
        for d in _FONT_DIRS:
            if (d / name).is_file():
                return d / name
    return None


def _ocr_dir() -> Path:
    import tempfile
    d = Path(tempfile.gettempdir()) / "colsift-ocr"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _win() -> "webview.Window | None":
    if _WINDOW is not None:
        return _WINDOW
    if "webview" not in sys.modules:
        return None
    wv = _webview()
    return wv.windows[0] if getattr(wv, "windows", None) else None


def _js(fn: str, payload) -> None:
    w = _win()
    if not w:
        return
    try:
        w.evaluate_js(f"window.{fn}({json.dumps(payload, default=str)})")
    except Exception:
        pass


# ---- closing the window (closing.py) ----

def _stop_work() -> None:
    """Stop the running job and its worker, so closing the window ends the program."""
    _CANCEL.set()
    p = _CHILD["proc"]
    if p is None:
        return
    p.join(timeout=2.0)              # long enough to reach a point where it cleans up after itself
    try:
        if p.is_alive():
            p.terminate()
    except Exception:  # noqa: BLE001 — it ended by itself meanwhile
        pass


def _destroy_window() -> None:
    w = _win()
    if w is not None:
        w.destroy()


_CLOSER = None


def _closer():
    global _CLOSER
    if _CLOSER is None:
        import closing
        _CLOSER = closing.CloseGuard(ask=lambda p: _js("onCloseAsk", p), destroy=_destroy_window, stop_work=_stop_work,
                                     work=lambda: _CHILD["kind"] or ("run" if _BUSY.is_set() else ""), log=_log)
    return _CLOSER


def _brief(exc: Exception) -> str:
    try:
        return _m()[0].brief(exc)
    except Exception:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"


def guard(fn):
    """Never let an exception cross the JS bridge as a stack trace."""
    @functools.wraps(fn)          # keeps the real signature for pywebview arg binding
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return {"ok": False, "error": _brief(exc)}
    return wrapper


def _dialog(kind: str):
    """pywebview 5 moved the dialog constants into FileDialog; older ones keep the names."""
    wv = _webview()
    fd = getattr(wv, "FileDialog", None)
    if fd is not None:
        return getattr(fd, kind)
    return getattr(wv, f"{kind}_DIALOG")


def _first(res) -> str:
    if not res:
        return ""
    if isinstance(res, (list, tuple)):
        return str(res[0]) if res else ""
    return str(res)


def _background(label: str, work) -> dict:
    """Fire and forget — results land on window.onRunDone()."""
    if _BUSY.is_set():
        return {"ok": False, "error": "A run is already going."}
    _BUSY.set()
    _CANCEL.clear()

    def go():
        try:
            res = work()
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            res = {"ok": False, "error": _brief(exc)}
        finally:
            _BUSY.clear()
        _js("onRunDone", {**res, "kind": label})

    threading.Thread(target=go, daemon=True).start()
    return {"ok": True, "started": True}


# --------------------------------------------------------------------------
# heavy work runs in a worker process (worker.py)
# --------------------------------------------------------------------------
# A run, Count, Find or a dashboard over every file can need more memory than the
# machine has. In this process that ends the window; in a worker it ends the worker,
# and the window says so. Interactive reads (peek, preview, a dashboard on the
# preview) stay here — they are small — but take turns, so two big workbooks are
# never parsed at the same moment.

_HEAVY = threading.Lock()
_READ = threading.RLock()
_CHILD: dict = {"proc": None, "rss": 0, "peak": 0, "kind": ""}
CANCEL_GRACE = 20            # seconds a cancelled worker gets to stop by itself
_LOG: dict = {"path": None, "fh": None}


def _isolation() -> bool:
    return os.environ.get("COLSIFT_INPROCESS", "").lower() not in {"1", "true", "yes"}


def _crash_log() -> Path:
    """colsift.log — on local disk, the same folder engine.log_dir() picks. Worked out
    here without the engine: logging starts before polars has finished importing."""
    if _LOG["path"] is None:
        import tempfile
        local = os.environ.get("LOCALAPPDATA")
        cands = [Path(os.environ["COLSIFT_LOGS"]) if os.environ.get("COLSIFT_LOGS") else None,
                 Path(local) / "ColSift" / "logs" if local else None,
                 Path.home() / ".colsift" / "logs", Path(tempfile.gettempdir()) / "colsift-logs"]
        for d in filter(None, cands):
            try:
                d.mkdir(parents=True, exist_ok=True)
                with open(d / "colsift.log", "a", encoding="utf-8"):
                    pass
                _LOG["path"] = d / "colsift.log"
                break
            except OSError:
                continue
        else:
            _LOG["path"] = Path(tempfile.gettempdir()) / "colsift.log"
    return _LOG["path"]


def _log(text: str) -> None:
    try:
        with open(_crash_log(), "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError:
        pass


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:,.0f} {unit}" if unit in ("B", "KB", "MB") else f"{n:,.1f} {unit}"
        n /= 1024
    return str(n)


_EXIT = {3221225477: "an access violation", 3221226505: "a fatal error in native code",
         3221225495: "no memory left", 3221225725: "a stack overflow", -9: "the system stopped it (memory)",
         -11: "a crash in native code", -6: "a fatal error in native code", 137: "the system stopped it (memory)"}


def _crash_text(code, peak: int) -> str:
    why = _EXIT.get(code if code is None or code < 2 ** 31 else code, None) if code is not None else None
    why = why or (f"exit code {code}" if code is not None else "no answer")
    used = f" after using {_human(peak)} of memory" if peak else ""
    return (f"The work stopped unexpectedly ({why}){used}. The window is fine and nothing else was lost. "
            "This is almost always memory running out: on the Output tab choose “One file at a time”, "
            "tick fewer files, or write CSV instead of Excel. Details are in " + str(_crash_log()))


def _sample_child(p) -> None:
    try:
        got = _m()[0].process_memory(p.pid) if p is not None and p.pid else None
    except Exception:  # noqa: BLE001
        got = None
    if got:
        _CHILD["rss"] = got[0]
        _CHILD["peak"] = max(_CHILD["peak"], got[1] or got[0], got[0])


class _NoWorker(Exception):
    pass


def _guard(p, g: dict, E) -> None:
    """The memory guard: when the PC's free memory stays below the floor for a couple
    of seconds while a worker runs, the worker is stopped — before Windows starts
    swapping everything to disk, or ends the work (or something else) by itself."""
    if not g["on"] or g["hit"] or p is None or not p.is_alive():
        return
    now = time.monotonic()
    if now - g["at"] < 0.25:
        return
    g["at"] = now
    import prefs
    mem = E.system_memory()
    if not mem or not prefs.short_of_memory(*mem):
        g["since"] = None
        return
    g["since"] = g["since"] or now
    if now - g["since"] >= prefs.GUARD_SECONDS:
        _sample_child(p)
        g["hit"] = (mem[1], _CHILD["rss"])
        p.terminate()


def _in_child(kind: str, payload: dict) -> dict:
    import multiprocessing as mp
    import queue

    import worker

    E = _m()[0]
    try:
        ctx = mp.get_context("spawn")
        q, ev = ctx.Queue(), ctx.Event()
        import prefs
        prefs_now = prefs.load()
        settings = {"cache": E.cache_on(), "crash_log": str(_crash_log()),
                    "env": {**{k: v for k, v in os.environ.items() if k.startswith("COLSIFT_")}, **prefs.worker_env(prefs_now)}}
        p = ctx.Process(target=worker.main, args=(kind, payload, q, ev, settings),
                        name=f"colsift-{kind}", daemon=True)
        p.start()
    except Exception as exc:  # noqa: BLE001 — a PC that won't start a second process
        raise _NoWorker(str(exc)) from exc
    _CHILD.update(proc=p, rss=0, peak=0, kind=kind)
    res, last, pending, asked = None, 0.0, None, None
    guard = {"on": prefs_now["memory_guard"], "since": None, "at": 0.0, "hit": None}
    try:
        while True:
            _guard(p, guard, E)
            if _CANCEL.is_set() and asked is None:
                ev.set()
                asked = time.monotonic()
            if asked is not None and time.monotonic() - asked > CANCEL_GRACE and p.is_alive():
                p.terminate()                      # it didn't reach a point where it checks
            try:
                typ, val = q.get(timeout=0.25)
            except queue.Empty:
                _sample_child(p)
                if pending is not None:
                    _js("onProgress", {**pending, "mem": _CHILD["rss"]})
                    pending, last = None, time.monotonic()
                if p.is_alive():
                    continue
                try:                               # it may have finished just now
                    typ, val = q.get(timeout=1.5)
                except queue.Empty:
                    break
            if typ == "done":
                res = val
                break
            if time.monotonic() - last >= 0.2:     # progress at most five times a second
                _js("onProgress", {**val, "mem": _CHILD["rss"]})
                pending, last = None, time.monotonic()
            else:
                pending = val
    finally:
        _sample_child(p)
        p.join(timeout=15)
        if p.is_alive():
            p.kill()
            p.join(timeout=5)
        peak, code = _CHILD["peak"], p.exitcode
        _CHILD.update(proc=None, rss=0, kind="")
    if res is None:
        if guard["hit"]:
            free, used = guard["hit"]
            _log(f"worker {kind} stopped by the memory guard: {_human(free)} free, worker {_human(used)}")
            return {"ok": False, "guarded": True, "peak_memory": peak,
                    "error": f"Stopped before the PC ran out of memory — only {_human(free)} was free and the work was "
                             f"using {_human(used)}. Settings (⚙) → Low memory makes big jobs use less; ticking fewer "
                             "files, “One file at a time” or CSV instead of Excel help too. Nothing finished was replaced."}
        if asked is not None:
            return {"ok": False, "cancelled": True, "error": "Cancelled — the work was stopped.", "peak_memory": peak}
        _log(f"worker {kind} died: exit code {code}, peak {_human(peak)}")
        return {"ok": False, "crashed": True, "error": _crash_text(code, peak), "peak_memory": peak}
    if isinstance(res, dict):
        res["peak_memory"] = peak
    return res


def _heavy(kind: str, payload: dict, here):
    """Run `kind` in a worker process; `here` is the same job in this process, used
    when isolation is off (COLSIFT_INPROCESS=1) or a second process can't start."""
    if not _HEAVY.acquire(blocking=False):
        return {"ok": False, "error": "Something heavy is already running — wait for it, or press Cancel."}
    try:
        _CANCEL.clear()
        if _isolation():
            try:
                return _in_child(kind, payload)
            except _NoWorker as exc:
                _log(f"worker could not start ({exc}) — running {kind} in the window's process")
        return here()
    finally:
        _HEAVY.release()


def _params(fn):
    """Fill in the setup's {PARAMETERS} before the work sees the payload."""
    @functools.wraps(fn)
    def wrapper(self, p, *a, **kw):
        return fn(self, _m()[0].apply_params(p), *a, **kw)
    return wrapper


def _reading(fn):
    """Interactive reads take turns (see above)."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with _READ:
            return fn(*a, **kw)
    return wrapper


def _install_logging() -> None:
    """Crashes leave a trace: Python tracebacks from any thread, and a native crash's
    stack via faulthandler, go to colsift.log in the log folder."""
    try:
        fh = open(_crash_log(), "a", buffering=1, encoding="utf-8")   # noqa: SIM115 — kept open for the session
    except OSError:
        return
    _LOG["fh"] = fh
    fh.write(f"\n=== ColSift started {datetime.now():%Y-%m-%d %H:%M:%S}, pid {os.getpid()} ===\n")
    faulthandler.enable(fh, all_threads=True)
    if sys.stderr is None or getattr(sys, "frozen", False) or "__compiled__" in globals():
        sys.stderr = fh                      # a windowed exe has no console: tracebacks land in the log

    def hook(et, ev, tb):
        traceback.print_exception(et, ev, tb, file=fh)

    sys.excepthook = hook
    threading.excepthook = lambda a: traceback.print_exception(a.exc_type, a.exc_value, a.exc_traceback, file=fh)


class Api:
    """Bridge surface. Methods and nothing else — no instance attributes."""

    # -- shell ------------------------------------------------------------
    @guard
    def pick_folder(self, start: str = "") -> dict:
        w = _win()
        if not w:
            return {"ok": False, "error": "Window is not ready yet."}
        res = w.create_file_dialog(_dialog("FOLDER"), directory=start or str(Path.home()))
        return {"ok": True, "folder": _first(res)}

    @guard
    def save_dialog(self, p: dict) -> dict:
        """Where to save a file: {filename, folder, types: ["PDF (*.pdf)"]}."""
        w = _win()
        if not w:
            return {"ok": False, "error": "Window is not ready yet."}
        res = w.create_file_dialog(_dialog("SAVE"), directory=p.get("folder") or str(Path.home()),
                                   save_filename=p.get("filename") or "",
                                   file_types=tuple(p.get("types") or ("All files (*.*)",)))
        return {"ok": True, "path": _first(res)}

    @guard
    def open_dialog(self, p: dict) -> dict:
        w = _win()
        if not w:
            return {"ok": False, "error": "Window is not ready yet."}
        res = w.create_file_dialog(_dialog("OPEN"), directory=p.get("folder") or str(Path.home()),
                                   allow_multiple=bool(p.get("multiple")),
                                   file_types=tuple(p.get("types") or ("All files (*.*)",)))
        paths = [str(x) for x in (res or [])] if isinstance(res, (list, tuple)) else ([str(res)] if res else [])
        return {"ok": True, "paths": paths}

    @guard
    def open_path(self, path: str) -> dict:
        p = Path(path)
        target = str(p if p.is_dir() else p.parent)
        if sys.platform.startswith("win"):
            os.startfile(target)  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])
        return {"ok": True}

    @guard
    def open_file(self, path: str) -> dict:
        """Open a written file itself (a PDF, a workbook) in its default program."""
        if sys.platform.startswith("win"):
            os.startfile(path)  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return {"ok": True}

    @guard
    def meta(self) -> dict:
        E, A, F, W = _m()
        try:
            import fastexcel  # noqa: F401
            excel_engine = "calamine (fast)"
        except ImportError:
            excel_engine = "openpyxl (slower — pip install fastexcel)"
        return {
            "ok": True,
            "ops": [{"id": o[0], "label": o[1], "needs_value": o[2], "group": o[3]} for o in E.FILTER_OPS],
            "kinds": [{"id": k[0], "label": k[1], "group": k[2]} for k in E.ADD_KINDS],
            "column_compare": sorted(E.COLUMN_COMPARE_OPS),
            "dup_keep": [{"id": i, "label": l} for i, l in E.DUP_KEEP],
            "param_modes": [{"id": i, "label": l, "format": E.PARAM_FORMATS.get(i, "")} for i, l in E.PARAM_MODES],
            "analysis": A.meta(),
            "workspace": W.meta(),
            "delims": E.DELIMS,
            "excel_engine": excel_engine,
            "profiles_dir": str(E.profile_dir()),
            "log": str(_crash_log()),
            "isolated": _isolation(),
            "app_dir": str(E.app_dir()),
            "frozen": E.frozen(),
            "home": str(Path.home()),
        }

    # -- discovery --------------------------------------------------------
    @guard
    def list_files(self, p: dict) -> dict:
        return _m()[0].list_folder(p.get("folder", ""), bool(p.get("recursive")), p.get("pattern", ""))

    @guard
    def list_folders(self, p: dict) -> dict:
        """Several folders at once — the files pane groups them by folder."""
        return _m()[3].list_folders(p.get("folders") or [], p.get("pattern") or "")

    @guard
    @_reading
    def sheets(self, path: str) -> dict:
        return {"ok": True, "sheets": _m()[0].sheet_names(path)}

    @guard
    @_reading
    def peek(self, p: dict) -> dict:
        E = _m()[0]
        r = E.raw_peek(p.get("path", ""), int(p.get("rows") or 40),
                       p.get("encoding") or "utf-8", p.get("sheet") or None)
        if r.get("ok"):
            r["suggested_header"] = E.suggest_header_row(
                r["lines"],
                E.resolve_delim(r["delimiter"]) if r["kind"] == "text" else None,
            )
        return r

    @guard
    @_reading
    def columns(self, source: dict) -> dict:
        return _m()[0].columns_of(source)

    # -- pipeline ---------------------------------------------------------
    @guard
    @_reading
    @_params
    def preview(self, p: dict) -> dict:
        return _m()[0].preview(p.get("job") or {}, int(p.get("rows") or 200), int(p.get("offset") or 0))

    @guard
    @_params
    def count(self, job: dict) -> dict:
        return _heavy("count", {"job": job},
                      lambda: _m()[0].count_rows(job, on_progress=lambda x: _js("onProgress", x)))

    @guard
    @_params
    def find(self, p: dict) -> dict:
        job, params = p.get("job") or {}, p.get("params") or {}
        return _heavy("find", {"job": job, "params": params},
                      lambda: _m()[0].find(job, params, on_progress=lambda x: _js("onProgress", x)))

    @guard
    @_params
    def find_export(self, p: dict) -> dict:
        """Export matches: every matching row (no cap) and the values not found, written
        to the Output tab's folder and format, in a worker."""
        job, params = p.get("job") or {}, p.get("params") or {}
        return _heavy("find_export", {"job": job, "params": params}, lambda: _m()[0].find_export(
            job, params, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))

    @guard
    @_reading
    def key_list(self, p: dict) -> dict:
        """Values to look for, from a column of an Excel / CSV / Parquet file."""
        return _m()[0].key_list(p.get("path") or "", p.get("column") or "", p.get("sheet") or None)

    @guard
    def column_stats(self, p: dict) -> dict:
        """A column's profile: the open file (quick) or every ticked file (in a worker)."""
        job, col, scope = p.get("job") or {}, p.get("column") or "", p.get("scope") or "active"
        E = _m()[0]
        if scope != "all":
            with _READ:
                return E.column_stats(job, col, "active")
        return _heavy("stats", {"job": job, "column": col}, lambda: E.column_stats(job, col, "all"))

    @guard
    def describe_filters(self, spec: dict) -> dict:
        return {"ok": True, "text": _m()[0].describe_filters(spec)}

    @guard
    def cancel(self) -> dict:
        """Stops a run between files or chunks; whatever it had written is removed."""
        _CANCEL.set()
        return {"ok": True}

    @guard
    @_reading
    def peek_all(self, p: dict) -> dict:
        return _m()[0].peek_all(p.get("files") or [], p.get("source") or {}, int(p.get("rows") or 4),
                                p.get("reference") or [])

    @guard
    @_params
    def analyse(self, p: dict) -> dict:
        """The Analysis tab. scope 'active' is the current file (instant on a peek
        sample); 'all' runs the whole batch, like Count."""
        job, scope = p.get("job") or {}, p.get("scope") or "active"
        here = lambda: _m()[0].analyse(job, scope, on_progress=lambda x: _js("onProgress", x))  # noqa: E731
        if scope == "all":
            return _heavy("analyse", {"job": job}, here)
        with _READ:
            return here()

    @guard
    @_params
    def drill(self, p: dict) -> dict:
        """Rows behind a clicked bar, slice or pivot cell. With save (xlsx / csv /
        parquet): every one of them, to a file chosen here."""
        job, scope, filters, limit = p.get("job") or {}, p.get("scope") or "active", p.get("filters") or [], \
            int(p.get("limit") or 500)
        export = None
        if p.get("save"):
            export = p.get("path") or _ask_path(self, f"{_safe_file(p.get('name') or 'rows')}.{p['save']}", p.get("folder"), p["save"])
            if not export:
                return {"ok": False, "cancelled": True, "error": "Not saved."}
        here = lambda: _m()[0].drill(job, scope, filters, limit, export=export)  # noqa: E731
        if scope == "all":
            return _heavy("drill", {"job": job, "filters": filters, "limit": limit, "export": export}, here)
        with _READ:
            return here()

    @guard
    def export_analysis(self, p: dict) -> dict:
        """Write what the Analysis tab shows — dashboard, summaries or both — as PDF,
        Excel or CSV, straight from the computed result (no recomputation)."""
        E, A, _F, _W = _m()
        import pdfout

        res = p.get("result") or {}
        parts = [x for x in (p.get("parts") or ["dashboard", "summaries"]) if x in ("dashboard", "summaries")]
        fmt = (p.get("format") or "pdf").lower()
        path = p.get("path") or ""
        if not path:
            ext = {"pdf": "pdf", "xlsx": "xlsx", "csv": "csv", "parquet": "parquet"}[fmt]
            d = self.save_dialog({"filename": f"{p.get('name') or 'analysis'}.{ext}", "folder": p.get("folder") or "",
                                  "types": [{"pdf": "PDF (*.pdf)", "xlsx": "Excel workbook (*.xlsx)",
                                             "csv": "CSV files (*.csv)", "parquet": "Parquet files (*.parquet)"}[fmt]]})
            path = d.get("path") or ""
            if not path:
                return {"ok": False, "cancelled": True, "error": "Not saved."}
        target = Path(path)
        if target.suffix.lower() != f".{fmt}":
            target = target.with_suffix(f".{fmt}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "pdf":
            pdfout.analysis_pdf(target, res, parts, title=p.get("title") or "ColSift analysis",
                                subtitle=p.get("subtitle") or "", size=p.get("size") or "A4",
                                landscape=(p.get("orientation") or "landscape") == "landscape")
            return {"ok": True, "written": [str(target)]}
        spec = {"analysis": {"export": "dashboard" in parts, "sheet_name": "Dashboard"},
                "summaries": {"export": "summaries" in parts}}
        grids = E.analysis_grids(res, spec)
        if not grids:
            return {"ok": False, "error": "Nothing to export — work the analysis out first."}
        if fmt == "xlsx":
            used: set[str] = set()
            for g in grids:
                g["name"] = A.sheet_name(g["name"], used)
            E.write_xlsx_book(target, grids, {"header": True, "header_style": "bold"})
            return {"ok": True, "written": [str(target)]}
        written = []
        if fmt == "parquet":                   # a file per card and per summary tab, typed
            used: set[str] = set()
            for name, df in E.analysis_frames(res, spec):
                pth = target.with_name(f"{target.stem}_{E._unique(E._safe_name(name, 60), used)}.parquet")
                E.write_parquet(df.lazy(), pth)
                written.append(str(pth))
            return {"ok": True, "written": written}
        for g in grids:
            pth = target.with_name(f"{target.stem}_{E._safe_name(g['name'], 60)}.csv")
            E._write_grid_csv(g["grid"], pth, {"delimiter": "comma", "encoding": "utf-8-sig"})
            written.append(str(pth))
        return {"ok": True, "written": written}

    @guard
    def formula_check(self, p: dict) -> dict:
        return _m()[2].check(p.get("text") or "", p.get("columns") or [])

    @guard
    def formula_reference(self) -> dict:
        return {"ok": True, **_m()[2].reference()}

    # -- workbook cache -----------------------------------------------------
    @guard
    def cache_info(self) -> dict:
        return _m()[0].cache_info()

    @guard
    def cache_clear(self) -> dict:
        return _m()[0].cache_clear()

    @guard
    def set_cache(self, on: bool) -> dict:
        E = _m()[0]
        E.set_cache(bool(on))
        return E.cache_info()

    @guard
    @_params
    def run(self, job: dict) -> dict:
        """One job the 1.x way. The UI now calls run_setup; kept for scripts."""
        E = _m()[0]
        return _background("setup", lambda: _heavy("run", {"job": job}, lambda: E.run(
            job, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL)))

    @guard
    @_params
    def preflight(self, setup: dict) -> dict:
        """Before Run: what would make it fail, or fill the disk — said now, not halfway."""
        return preflight(setup)

    @guard
    @_params
    def run_setup(self, setup: dict) -> dict:
        """The Run button: every group's ColSift work, then the combine steps, then one
        export. A one-group setup is the classic extract. Results land on onRunDone()."""
        W = _m()[3]

        def work() -> dict:
            t0 = datetime.now()
            res = _heavy("run_setup", {"setup": setup}, lambda: W.run_setup(
                setup, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))
            _log_manual_run(setup, res, t0)
            return res
        return _background("setup", work)

    @guard
    @_params
    def ws_dashboards(self, p: dict) -> dict:
        """Run dashboards: every dashboard of the setup (or those in `only`) over every
        file, in a worker. Nothing is written."""
        ws, only = p.get("workspace") or {}, p.get("only")
        return _heavy("dashboards", {"workspace": ws, "only": only}, lambda: _m()[3].run_dashboards(
            ws, "all", on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL, only=only))

    @guard
    def save_html(self, p: dict) -> dict:
        """Save a page the window built (Studio visuals with their numbers) where the
        person chooses."""
        path = p.get("path") or ""
        if not path:
            d = self.save_dialog({"filename": f"{p.get('name') or 'visual'}.html", "folder": p.get("folder") or "",
                                  "types": ["Web page (*.html)"]})
            path = d.get("path") or ""
            if not path:
                return {"ok": False, "cancelled": True, "error": "Not saved."}
        target = Path(path)
        if target.suffix.lower() not in (".html", ".htm"):
            target = target.with_suffix(".html")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(p.get("html") or ""), encoding="utf-8")
        return {"ok": True, "written": [str(target)]}

    @guard
    def studio_html(self) -> dict:
        """Measure Studio's page, for the dashboard's Studio cards (designer and renderer)."""
        if not STUDIO.exists():
            return {"ok": False, "error": f"studio.html is missing (looked in {HERE})"}
        return {"ok": True, "html": STUDIO.read_text(encoding="utf-8")}

    @guard
    @_params
    def convert_parquet(self, job: dict) -> dict:
        """Convert to Parquet: the ticked files as read, one .parquet each, in a worker."""
        E = _m()[0]
        return _heavy("convert", {"job": job}, lambda: E.convert_to_parquet(
            job, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))

    # -- Data module (datamgr.py) --------------------------------------------
    @guard
    @_reading
    def data_schema(self, p: dict) -> dict:
        return _dm().schema(p)

    @guard
    @_reading
    def data_browse(self, p: dict) -> dict:
        """One page of the clicked file through the Data module's view."""
        return _dm().browse(p)

    @guard
    def data_count(self, p: dict) -> dict:
        return _heavy("data_count", {"p": p}, lambda: _dm().count(
            p, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))

    @guard
    def data_combine(self, p: dict) -> dict:
        """The ticked files into one Parquet file, in a worker."""
        return _heavy("data_combine", {"p": p}, lambda: _dm().combine(
            p, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))

    @guard
    def data_export(self, p: dict) -> dict:
        """The view over the ticked files as CSV / TXT / Excel / Parquet, in a worker."""
        return _heavy("data_export", {"p": p}, lambda: _dm().export(
            p, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))

    @guard
    def data_compare(self, p: dict) -> dict:
        """Two files lined up by a key: added, removed, changed — in a worker."""
        return _heavy("data_compare", {"p": p}, lambda: _dm().compare(
            p, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))

    @guard
    @_reading
    def data_tables(self, p: dict) -> dict:
        """The tables a Data module query can name (headers only)."""
        return _dm().tables(p)

    @guard
    def data_sql(self, p: dict) -> dict:
        """A SELECT over the ticked files, in a worker; with a format, every row written."""
        return _heavy("data_sql", {"p": p}, lambda: _dm().sql(
            p, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))

    @guard
    def write_rows(self, p: dict) -> dict:
        """A small table (PDF text, search hits) to CSV / Excel / Parquet; asks where
        unless a path is given."""
        if not p.get("path"):
            name = p.get("filename") or "table.xlsx"
            fmt = (p.get("format") or Path(name).suffix.lstrip(".") or "xlsx").lower()
            path = _ask_path(self, str(Path(name).with_suffix(f".{fmt}")), p.get("folder") or "", fmt)
            if not path:
                return {"ok": False, "cancelled": True}
            p = {**p, "path": path}
        return _dm().write_rows(p)

    # -- PDF module: files in and out, a chunk at a time ------------------------
    @guard
    def pdf_html(self) -> dict:
        """The PDF module's page with pdf.js and pdf-lib written into it."""
        if not PDFAPP.exists():
            return {"ok": False, "error": f"pdf.html is missing (looked in {HERE})"}
        html = PDFAPP.read_text(encoding="utf-8")
        for name in ("pdf-lib.min.js", "fontkit.umd.min.js", "pdf.min.mjs", "pdf.worker.min.mjs"):
            f = VENDOR / name
            if not f.exists():
                return {"ok": False, "error": f"vendor/{name} is missing"}
            code = f.read_text(encoding="utf-8").replace("</script", "<\\/script").replace("<!--", "<\\!--")
            html = html.replace(f"/*@VENDOR:{name}@*/", code, 1)
        app_js = HERE / "pdfapp.js"
        if not app_js.exists():
            return {"ok": False, "error": "pdfapp.js is missing"}
        html = html.replace("/*@APP@*/", app_js.read_text(encoding="utf-8").replace("</script", "<\\/script"), 1)
        return {"ok": True, "html": html}

    @guard
    def pdf_list(self, p: dict) -> dict:
        """PDFs (and images, for Images → PDF) in the open folders."""
        out, seen = [], set()
        want = PDF_EXT | (IMAGE_EXT if p.get("images") else set())
        for f in p.get("folders") or []:
            root = Path(f.get("path") or "")
            if not root.is_dir():
                continue
            it = root.rglob("*") if f.get("recursive") else root.glob("*")
            for x in it:
                try:
                    if x.suffix.lower() in want and x.is_file() and str(x) not in seen:
                        seen.add(str(x))
                        st = x.stat()
                        out.append({"path": str(x), "name": x.name, "size": st.st_size, "mtime": st.st_mtime,
                                    "folder": str(x.parent)})
                except OSError:
                    continue
                if len(out) >= 5000:
                    break
        out.sort(key=lambda r: (r["folder"].lower(), r["name"].lower()))
        return {"ok": True, "files": out}

    # -- settings, autosave, diagnostics (prefs.py) ---------------------------------
    @guard
    def settings_get(self) -> dict:
        import prefs
        E = _m()[0]
        s = prefs.load()
        total, avail = E.system_memory() or (0, 0)
        return {"ok": True, "settings": s, "profile": prefs.profile(s), "auto": prefs.profile({**s, "performance": "auto"}),
                "labels": prefs.LABELS, "cpus": os.cpu_count() or 1, "memory": {"total": total, "available": avail},
                "cache": E.cache_info()}

    @guard
    def settings_save(self, p: dict) -> dict:
        import prefs
        return prefs.save(p or {})

    @guard
    def close_heard(self) -> dict:
        """The page has the question about closing: no need for the native one."""
        _closer().heard()
        return {"ok": True}

    @guard
    def close_now(self) -> dict:
        """Close the window; whatever still runs is stopped."""
        _closer().close()
        return {"ok": True}

    @guard
    def autosave_put(self, p: dict) -> dict:
        import prefs
        return prefs.autosave_put(p or {})

    @guard
    def autosave_get(self) -> dict:
        import prefs
        return prefs.autosave_get()

    @guard
    def autosave_clear(self) -> dict:
        import prefs
        return prefs.autosave_clear()

    @guard
    def diagnostics(self) -> dict:
        """What to send when something goes wrong: versions, the PC, the settings, folders."""
        return diagnostics()

    # -- scheduled runs (schedule.py) ---------------------------------------------
    @guard
    def schedule_list(self) -> dict:
        """The ColSift tasks in Task Scheduler and the runs logged."""
        import scheduling as SC
        r = SC.listing()
        h = SC.history(limit=30)
        return {**r, "tasks": r.get("tasks") or [], "runs": h["runs"], "folder": h["folder"]}

    @guard
    def schedule_create(self, p: dict) -> dict:
        """{setup, kind, time, days, day}: a task that runs the saved setup."""
        import scheduling as SC
        name = str(p.get("setup") or "")
        if not _m()[0].load_profile(name).get("ok"):
            return {"ok": False, "error": f"No saved setup named “{name}” — save it first."}
        return SC.create(p)

    @guard
    def schedule_repair(self, p: dict) -> dict:
        """Point a task at this ColSift.exe — after the exe was moved or replaced elsewhere."""
        import scheduling as SC
        return SC.repair(str(p.get("name") or ""), str(p.get("args") or ""))

    @guard
    def schedule_news(self) -> dict:
        import scheduling as SC
        return SC.news()

    @guard
    def schedule_seen(self, p: dict | None = None) -> dict:
        import scheduling as SC
        return SC.mark_seen((p or {}).get("upto") or None)

    @guard
    def schedule_delete(self, p: dict) -> dict:
        import scheduling as SC
        return SC.delete(str(p.get("name") or ""))

    @guard
    def schedule_run_now(self, p: dict) -> dict:
        """Start the task now — the same headless run the schedule makes."""
        import scheduling as SC
        return SC.run_now(str(p.get("name") or ""))

    # -- OCR with the engine Windows has (ocr.py) --------------------------------
    @guard
    def ocr_info(self) -> dict:
        """Is Windows' OCR engine there, and which languages it reads."""
        if "info" not in _OCR:
            import ocr
            _OCR["info"] = ocr.available()
        return _OCR["info"]

    @guard
    def ocr_read(self, p: dict) -> dict:
        """Read page images: {paths, lang, cleanup} — cleanup deletes images in the OCR folder."""
        import ocr
        paths = [str(x) for x in p.get("paths") or []]
        try:
            with _OCR_LOCK:
                return ocr.read(paths, p.get("lang") or None)
        finally:
            if p.get("cleanup"):
                for x in paths:
                    if Path(x).parent == _ocr_dir():
                        Path(x).unlink(missing_ok=True)

    @guard
    def pdf_font(self) -> dict:
        """The font the PDF module writes non-Latin OCR words with — one Windows already has."""
        f = _unicode_font()
        return {"ok": bool(f), "path": str(f) if f else "", "name": f.name if f else "",
                "error": None if f else "No font with Arabic, Greek and Cyrillic letters was found."}

    @guard
    def file_read(self, p: dict) -> dict:
        """A slice of a PDF or image, base64: {path, offset}. Big files come in several calls.
        {font: true} reads the font pdf_font names, and nothing else outside PDFs and images."""
        import base64
        path = Path(p.get("path") or "")
        if p.get("font"):
            path = _unicode_font()
            if path is None:
                return {"ok": False, "error": "No font with Arabic, Greek and Cyrillic letters was found."}
        elif path.suffix.lower() not in PDF_EXT | IMAGE_EXT:
            return {"ok": False, "error": "Only PDFs and PNG / JPEG images are read here."}
        size = path.stat().st_size
        off = max(0, int(p.get("offset") or 0))
        with open(path, "rb") as fh:
            fh.seek(off)
            data = fh.read(CHUNK)
        return {"ok": True, "b64": base64.b64encode(data).decode("ascii"), "size": size,
                "next": off + len(data), "done": off + len(data) >= size, "name": path.name}

    @guard
    def file_save_begin(self, p: dict) -> dict:
        """Where a PDF / image goes: {path} as given, {folder, filename} straight in, or a
        save dialog. Returns a token for file_save_chunk / file_save_end."""
        import uuid
        if p.get("temp"):                     # a page image for OCR
            target = _ocr_dir() / Path(p.get("filename") or f"{uuid.uuid4().hex}.png").name
        elif p.get("path"):
            target = Path(p["path"])
        elif p.get("folder") and p.get("filename") and not p.get("ask"):
            target = Path(p["folder"]) / p["filename"]
        else:
            got = self.save_dialog({"filename": p.get("filename") or "document.pdf", "folder": p.get("folder") or "",
                                    "types": tuple(p.get("types") or ("PDF (*.pdf)",))})
            if not got.get("path"):
                return {"ok": False, "cancelled": True}
            target = Path(got["path"])
        if target.suffix.lower() not in PDF_EXT | IMAGE_EXT | {".txt"}:
            return {"ok": False, "error": "Only PDFs, images and text files are saved here."}
        if target.exists() and p.get("overwrite") is False:
            stem, i = target.stem, 1
            while target.exists():
                target = target.with_name(f"{stem} ({i}){target.suffix}")
                i += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        tok = uuid.uuid4().hex
        tmp = target.with_name(target.name + ".part")
        _SAVES[tok] = {"path": target, "tmp": tmp, "fh": open(tmp, "wb")}   # noqa: SIM115 — closed in _end
        return {"ok": True, "token": tok, "path": str(target)}

    @guard
    def file_save_chunk(self, p: dict) -> dict:
        import base64
        s = _SAVES.get(p.get("token") or "")
        if not s:
            return {"ok": False, "error": "That save was not started."}
        s["fh"].write(base64.b64decode(p.get("b64") or ""))
        return {"ok": True}

    @guard
    def file_save_end(self, p: dict) -> dict:
        s = _SAVES.pop(p.get("token") or "", None)
        if not s:
            return {"ok": False, "error": "That save was not started."}
        s["fh"].close()
        if p.get("abort"):
            s["tmp"].unlink(missing_ok=True)
            return {"ok": True, "aborted": True}
        os.replace(s["tmp"], s["path"])
        return {"ok": True, "path": str(s["path"]), "size": s["path"].stat().st_size}

    @guard
    @_params
    def ws_checks(self, p: dict) -> dict:
        """Check now: the setup's checks over every file (scope "all", in a worker) or
        the preview's sample. Nothing is written."""
        ws, scope = p.get("workspace") or {}, p.get("scope") or "all"
        if scope != "all":
            with _READ:
                return _m()[3].test_checks(ws, scope)
        return _heavy("checks", {"workspace": ws}, lambda: _m()[3].test_checks(
            ws, "all", on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL))

    @guard
    def param_values(self, p: dict) -> dict:
        """What each {PARAMETER} stands for right now."""
        return {"ok": True, "values": _m()[0].param_values(p, p.get("given") or None)}

    @guard
    def memory(self) -> dict:
        """The status bar's meter: this window, the worker if one is running, the machine."""
        E = _m()[0]
        me, mach = E.process_memory() or (0, 0), E.system_memory() or (0, 0)
        live = _CHILD["proc"] is not None
        return {"ok": True, "app": me[0], "app_peak": me[1], "worker": _CHILD["rss"] if live else 0,
                "worker_kind": _CHILD["kind"] if live else "", "worker_peak": _CHILD["peak"],
                "total": mach[0], "available": mach[1], "log": str(_crash_log())}

    # -- profiles ---------------------------------------------------------
    @guard
    def save_profile(self, p: dict) -> dict:
        return _m()[0].save_profile(p.get("name", ""), p.get("job") or {})

    @guard
    def profiles(self) -> dict:
        return {"ok": True, "profiles": _m()[0].list_profiles()}

    @guard
    def load_profile(self, name: str) -> dict:
        return _m()[0].load_profile(name)

    @guard
    def delete_profile(self, name: str) -> dict:
        return _m()[0].delete_profile(name)

    @guard
    def export_profile(self, p: dict) -> dict:
        """One setup (or, with names / workspaces, a bundle) to a file you pick."""
        E = _m()[0]
        names = p.get("names") or ([p["name"]] if p.get("name") else [])
        spaces = p.get("workspaces") or []
        path = p.get("path") or ""
        if not path:
            one = len(names) == 1 and not spaces
            only_ws = len(spaces) == 1 and not names
            d = self.save_dialog({"filename": f"{names[0] if one else spaces[0] if only_ws else 'colsift-setups'}.json",
                                  "types": ["ColSift setup (*.json)"]})
            path = d.get("path") or ""
            if not path:
                return {"ok": False, "cancelled": True, "error": "Not exported."}
        if not path.lower().endswith(".json"):
            path += ".json"
        return E.export_profiles(names, path, spaces)

    @guard
    def import_profiles(self, p: dict) -> dict:
        E = _m()[0]
        paths = p.get("paths") or []
        if not paths:
            d = self.open_dialog({"multiple": True, "types": ["ColSift setup (*.json)", "All files (*.*)"]})
            paths = d.get("paths") or []
            if not paths:
                return {"ok": False, "cancelled": True, "error": "Nothing imported."}
        setups, spaces, errors = [], [], []
        for path in paths:
            r = E.import_profiles(path, bool(p.get("overwrite")))
            if r.get("ok"):
                setups += r["setups"]
                spaces += r["workspaces"]
            else:
                errors.append(r.get("error"))
        return {"ok": bool(setups or spaces) or not errors, "setups": setups, "workspaces": spaces,
                "errors": errors, "error": "; ".join(e for e in errors if e) or None}

    # -- workspaces ---------------------------------------------------------
    @guard
    def ws_list(self) -> dict:
        return {"ok": True, "workspaces": _m()[3].list_saved()}

    @guard
    def ws_save(self, p: dict) -> dict:
        return _m()[3].save(p.get("name") or "", p.get("workspace") or {})

    @guard
    def ws_load(self, name: str) -> dict:
        return _m()[3].load(name)

    @guard
    def ws_delete(self, name: str) -> dict:
        return _m()[3].delete(name)

    @guard
    @_params
    def ws_autogroup(self, p: dict) -> dict:
        return _m()[3].auto_group(p.get("workspace") or {}, p.get("files") or [], p.get("keep_manual", True))

    @guard
    @_params
    def ws_rebind(self, p: dict) -> dict:
        """Fit a setup's groups to the files listed now (see workspace.rebind)."""
        return _m()[3].rebind(p.get("workspace") or {}, p.get("files") or [], p.get("saved") or {})

    @guard
    @_reading
    @_params
    def ws_schema(self, ws: dict) -> dict:
        return _m()[3].schema(ws)

    @guard
    @_reading
    @_params
    def ws_preview(self, p: dict) -> dict:
        return _m()[3].preview(p.get("workspace") or {}, p.get("table") or "", int(p.get("rows") or 200),
                               bool(p.get("related")))

    @guard
    @_params
    def ws_analyse(self, p: dict) -> dict:
        ws, rep, scope = p.get("workspace") or {}, p.get("report") or {}, p.get("scope") or "preview"
        here = lambda: _m()[3].analyse(ws, rep, scope, on_progress=lambda x: _js("onProgress", x),  # noqa: E731
                                       cancel=_CANCEL)
        if scope == "all":
            return _heavy("ws_analyse", {"workspace": ws, "report": rep}, here)
        with _READ:
            return here()

    @guard
    @_params
    def ws_drill(self, p: dict) -> dict:
        ws, rep, scope = p.get("workspace") or {}, p.get("report") or {}, p.get("scope") or "preview"
        filters, limit = p.get("filters") or [], int(p.get("limit") or 500)
        export = None
        if p.get("save"):
            export = p.get("path") or _ask_path(self, f"{_safe_file(p.get('name') or 'rows')}.{p['save']}", p.get("folder"), p["save"])
            if not export:
                return {"ok": False, "cancelled": True, "error": "Not saved."}
        here = lambda: _m()[3].drill(ws, rep, scope, filters, limit, export=export)  # noqa: E731
        if scope == "all":
            return _heavy("ws_drill", {"workspace": ws, "report": rep, "filters": filters, "limit": limit, "export": export}, here)
        with _READ:
            return here()

    @guard
    @_reading
    @_params
    def ws_check_relationships(self, ws: dict) -> dict:
        return _m()[3].check_relationships(ws)

    @guard
    @_reading
    @_params
    def ws_suggest_relationships(self, ws: dict) -> dict:
        return _m()[3].suggest_relationships(ws)

    @guard
    @_params
    def ws_run(self, ws: dict) -> dict:
        W = _m()[3]
        return _background("workspace", lambda: _heavy("run_setup", {"setup": ws}, lambda: W.run_setup(
            ws, on_progress=lambda x: _js("onProgress", x), cancel=_CANCEL)))


_SAVE_TYPES = {"xlsx": "Excel workbook (*.xlsx)", "csv": "CSV (*.csv)", "txt": "Tab-separated text (*.txt)",
               "parquet": "Parquet (*.parquet)"}


def _save_types(first: str, *also: str) -> tuple:
    """The save dialog's file types, the chosen one first (Windows starts with that one)."""
    order = [first] + [k for k in (also or tuple(_SAVE_TYPES)) if k != first]
    return tuple(_SAVE_TYPES[k] for k in order if k in _SAVE_TYPES)


def _safe_file(name: str) -> str:
    import re
    return re.sub(r'[\\/:*?"<>|]+', "_", str(name)).strip(" .")[:120] or "rows"


def _ask_path(api, filename: str, folder: str, fmt: str) -> str:
    """Where to save, asked once; the extension follows the chosen format."""
    got = api.save_dialog({"filename": filename, "folder": folder or "", "types": _save_types(fmt)})
    path = got.get("path") or ""
    if path and Path(path).suffix.lower() != f".{fmt}":
        path = str(Path(path).with_suffix(f".{fmt}"))
    return path


def _locked(path: Path) -> bool:
    """A file another program holds (an open workbook in Excel): it can't be replaced."""
    try:
        with open(path, "r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


def _free(path: Path) -> int | None:
    import shutil
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def preflight(setup: dict) -> dict:
    """{problems: what stops the run, warnings: what may} — the output folder, files the
    run would replace that another program holds open, room on the disks it writes to
    (the output, and the staging folder), inputs that are gone."""
    E = _m()[0]
    out = setup.get("output") or {}
    problems, warnings = [], []
    files = [Path(f) for g in setup.get("groups") or [] if g.get("enabled") is not False for f in g.get("files") or []]
    missing = [f for f in files if not f.exists()]
    if missing:
        warnings.append(f"{len(missing)} ticked file{'' if len(missing) == 1 else 's'} can't be found any more"
                        f" ({', '.join(f.name for f in missing[:3])}{' …' if len(missing) > 3 else ''}) — the run skips "
                        f"{'it' if len(missing) == 1 else 'them'}.")
    need = sum(f.stat().st_size for f in files if f.exists())
    folder = Path(str(out.get("folder") or "")).expanduser() if out.get("folder") else None
    if folder is None:
        problems.append("Choose an output folder on the Output tab.")
    else:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not E.writable(folder):
                problems.append(f"ColSift can't write to {folder} — choose another output folder.")
        except OSError as exc:
            problems.append(f"The output folder can't be made: {exc}")
        stem = E._safe_name(str(out.get("basename") or "extract"))
        if folder.is_dir():
            held = [f.name for f in folder.glob(f"{stem}*") if f.is_file() and _locked(f)]
            if held:
                problems.append(f"{', '.join(held[:3])} {'is' if len(held) == 1 else 'are'} open in another program "
                                "(Excel?) — close it so the run can replace it.")
        free = _free(folder)
        if free is not None and free < max(512 * 1024 ** 2, need // 2):
            warnings.append(f"Only {_human(free)} free where the output goes ({folder.anchor or folder}) — "
                            f"the inputs come to {_human(need)}; the output may not fit.")
    try:
        stage = E.cache_dir() or Path(__import__("tempfile").gettempdir())
        free = _free(stage)
        if free is not None and need and free < need:
            warnings.append(f"Only {_human(free)} free on the drive ColSift stages work on ({Path(stage).anchor or stage})"
                            f" — reading {_human(need)} of files one at a time needs about that much while it runs.")
    except Exception:  # noqa: BLE001 — a check that can't run says nothing
        pass
    return {"ok": True, "problems": problems, "warnings": warnings, "inputs": need, "files": len(files)}


def _log_manual_run(setup: dict, res: dict, t0: datetime) -> None:
    """A Run pressed in the window goes into the same history as scheduled runs."""
    try:
        import report
        import scheduling as SC
        ok, stopped = bool(res.get("ok")), bool(res.get("stopped"))
        entry = {"setup": str(setup.get("name") or "") or "(not saved)", "start": f"{t0:%Y-%m-%d %H:%M:%S}",
                 "seconds": round((datetime.now() - t0).total_seconds(), 1), "code": 0 if ok else 3 if stopped else 1,
                 "ok": ok, "stopped": stopped, "log": res.get("log") or "", "written": [str(x) for x in res.get("written") or []],
                 "error": res.get("error"), "source": "manual", "peak_memory": res.get("peak_memory")}
        if not res.get("cancelled"):
            entry["report"] = report.write(entry, setup, res)
            res["report"] = entry["report"]
        SC.log_run(entry)
    except Exception:  # noqa: BLE001 — history never fails a run
        traceback.print_exc()


def headless_run(argv: list[str]) -> int:
    """`ColSift.exe --run "<setup>" [--set NAME=VALUE …] [--out FOLDER]` — what a scheduled
    task starts: the saved setup run with no window, as the Run button would, its
    messages in a log under profiles\\runs. Exit code 0 done, 3 a check stopped it, 1 failed."""
    import contextlib

    i = argv.index("--run")
    if len(argv) <= i + 1 or argv[i + 1].startswith("--"):
        print('usage: ColSift.exe --run "<saved setup>" [--set NAME=VALUE] [--out FOLDER]', file=sys.stderr)
        return 2
    name, rest = argv[i + 1], argv[i + 2:]
    notify = "--notify" in rest
    rest = [x for x in rest if x != "--notify"]
    _load_modules()
    E = _m()[0]
    import scheduling as SC
    start = datetime.now()
    log = SC.runs_dir() / f"{SC.task_name(name)}_{start:%Y%m%d-%H%M%S}.log"
    code, res = 1, {}
    with open(log, "w", encoding="utf-8", buffering=1) as fh, contextlib.redirect_stdout(fh), contextlib.redirect_stderr(fh):
        print(f"ColSift — the setup “{name}”, started {start:%Y-%m-%d %H:%M:%S}" + (f" ({' '.join(rest)})" if rest else ""))
        E._cli.last = {}
        try:
            code = E._cli(["--profile", name, *rest])
        except SystemExit as e:              # argparse: a bad --set and the like
            code = e.code if isinstance(e.code, int) else 2
        except Exception:                    # noqa: BLE001 — logged; the exit code says it failed
            traceback.print_exc()
            code = 1
        res = getattr(E._cli, "last", {}) or {}
        end = datetime.now()
        print(f"\nfinished {end:%Y-%m-%d %H:%M:%S} — {SC.result_text(code, 'ran')} (exit code {code})")
    written = [str(x) for x in res.get("written") or []]
    entry = {"setup": name, "start": f"{start:%Y-%m-%d %H:%M:%S}", "seconds": round((end - start).total_seconds(), 1),
             "code": code, "ok": code == 0, "stopped": code == 3, "log": str(log), "written": written, "error": res.get("error")}
    try:
        import report
        got = E.load_profile(name)
        entry["report"] = report.write(entry, got.get("setup") or {"name": name} if got.get("ok") else {"name": name}, res)
    except Exception:  # noqa: BLE001 — a report never fails a run
        traceback.print_exc()
    if notify:
        text = (f"Finished — {len(written)} file{'' if len(written) == 1 else 's'} written." if code == 0
                else "Stopped by a check — nothing written. Click for the log." if code == 3
                else f"Failed: {str(res.get('error') or 'see the log')[:140]} — click for the log.")
        try:
            entry["notified"] = bool(SC.notify(f"ColSift — {name}", text, str(log)).get("ok"))
        except Exception:  # noqa: BLE001 — a notification never fails a run
            entry["notified"] = False
    SC.log_run(entry)
    return code


def diagnostics() -> dict:
    import platform

    import prefs
    from version import VERSION
    E = _m()[0]

    def ver(mod: str) -> str:
        try:
            from importlib.metadata import version
            return version(mod)
        except Exception:  # noqa: BLE001
            try:
                return str(getattr(__import__(mod), "__version__", "?"))
            except Exception:  # noqa: BLE001
                return "not installed"
    s = prefs.load()
    total, avail = E.system_memory() or (0, 0)
    me = E.process_memory() or (0, 0)
    cache = E.cache_info()
    import scheduling as SC
    info = {
        "ColSift": VERSION + (" (exe)" if E.frozen() else " (from source)"),
        "System": platform.platform(),
        "Python": platform.python_version(),
        "polars": ver("polars"), "fastexcel": ver("fastexcel"), "openpyxl": ver("openpyxl"), "pywebview": ver("pywebview"),
        "Processors": str(os.cpu_count() or "?"),
        "Memory": f"{_human(total)} in all, {_human(avail)} free; the window uses {_human(me[0])}",
        "Performance": f"{prefs.LABELS[s['performance']]} → {prefs.LABELS[prefs.profile(s)]}"
                       + (f", {s['threads']} threads" if s["threads"] else ", all processors"),
        "Memory guard": "on" if s["memory_guard"] else "off",
        "Worker process": "on" if _isolation() else "off (COLSIFT_INPROCESS)",
        "Setups": str(E.profile_dir()),
        "Cache": f"{cache.get('dir') or 'off'} — {cache.get('size_h') or _human(cache.get('bytes') or 0)}"
                 f" of {s['cache_gb']:g} GB",
        "Run logs": str(SC.runs_dir()),
        "Crash log": str(_crash_log()),
        "Program": str(E.app_dir()),
    }
    text = "\n".join(f"{k}: {v}" for k, v in info.items())
    return {"ok": True, "version": VERSION, "info": info, "text": text, "log": str(_crash_log()),
            "logs_dir": str(_crash_log().parent), "runs_dir": str(SC.runs_dir())}


def _selftest_headless(d: Path, job: dict) -> dict:
    """The exe started as a scheduled task starts it: --run on a saved setup, no window."""
    import scheduling as SC
    try:
        prof = d / "profiles"
        prof.mkdir(exist_ok=True)
        W = _m()[3]
        setup = W.normalize({"name": "Selftest", "folders": [str(d)],
                             "groups": [{"name": "T", "match": {"mode": "pattern", "value": "t.csv"},
                                         "setup": {"columns": job["columns"], "filters": job["filters"]}}],
                             "output": {"folder": str(d / "sched"), "basename": "scheduled", "format": "csv"}})
        (prof / "Selftest.json").write_text(json.dumps(setup), encoding="utf-8")
        exe, pre = SC.launcher()
        cp = subprocess.run([exe, *pre, "--run", "Selftest"], env={**os.environ, "COLSIFT_PROFILES": str(prof)},
                            timeout=600, capture_output=True, creationflags=0x08000000 if sys.platform.startswith("win") else 0)
        hist = prof / "runs" / "history.jsonl"
        entry = json.loads(hist.read_text(encoding="utf-8").splitlines()[-1]) if hist.exists() else {}
        out = d / "sched" / "scheduled.csv"
        rows = len(out.read_text(encoding="utf-8").splitlines()) - 1 if out.exists() else 0
        return {"exe": exe, "code": cp.returncode, "entry": entry, "rows": rows,
                "log": Path(entry["log"]).read_text(encoding="utf-8")[-600:] if entry.get("log") else ""}
    except Exception as e:  # noqa: BLE001 — reported as a failed check
        return {"error": f"{type(e).__name__}: {e}"}


def _selftest_schedule() -> dict:
    """A task made in Task Scheduler, listed, deleted (told, not checked: build machines differ)."""
    try:
        import scheduling as SC
        made = SC.create({"setup": "ColSift selftest", "kind": "weekly", "days": ["SUN"], "time": "03:17", "notify": True})
        listed = SC.listing() if made.get("ok") else {}
        mine = next((t for t in listed.get("tasks") or [] if t.get("name") == "ColSift selftest"), {})
        fixed = SC.repair("ColSift selftest", mine.get("args") or "") if mine else {}
        again = SC.listing() if fixed.get("ok") else {}
        gone = SC.delete("ColSift selftest") if made.get("ok") else {}
        return {"create": made, "listed": [t.get("name") for t in listed.get("tasks") or []],
                "when": mine.get("when"), "args": mine.get("args"), "moved": mine.get("moved"), "list_error": listed.get("error"),
                "repair": fixed, "after_repair": [(t.get("name"), t.get("moved"), t.get("args")) for t in again.get("tasks") or []],
                "notify": SC.notify("ColSift self-test", "A notification from the build check.", None),
                "delete": gone}
    except Exception as e:  # noqa: BLE001 — informational only
        return {"error": f"{type(e).__name__}: {e}"}


def _selftest_ocr(d: Path) -> dict:
    """Windows' OCR engine on a picture of known text."""
    try:
        import ocr
        info = ocr.available()
        if not info.get("available"):
            return {"info": info}
        img = d / "ocr.png"
        drawn = ocr._run("Add-Type -AssemblyName System.Drawing\n"
                         "$b = New-Object System.Drawing.Bitmap 1200, 220\n"
                         "$g = [System.Drawing.Graphics]::FromImage($b); $g.Clear([System.Drawing.Color]::White)\n"
                         "$g.DrawString('TICKET 1761009999', (New-Object System.Drawing.Font 'Arial', 54), "
                         "[System.Drawing.Brushes]::Black, 30, 60)\n"
                         f"$b.Save({ocr._ps_quote(str(img))}, [System.Drawing.Imaging.ImageFormat]::Png)\n"
                         "'{\"ok\": true}'")
        if not drawn.get("ok"):
            return {"info": info, "draw": drawn}
        r = ocr.read([str(img)])
        text = " ".join(ln.get("text") or "" for pg in r.get("pages") or [] for ln in pg.get("lines") or [])
        return {"info": info, "ok": bool(r.get("ok")), "text": text, "error": r.get("error"),
                "read_back": "1761009999" in text.replace(" ", "")}
    except Exception as e:  # noqa: BLE001 — informational only
        return {"error": f"{type(e).__name__}: {e}"}


def selftest(out: str) -> int:
    """`ColSift.exe --selftest result.json`: checks a build without opening a window —
    the worker process starts from the exe, does real work, reports progress and its
    memory, and a worker that dies leaves this process standing. Writes what it saw as
    JSON; exit code 0 when all of it held."""
    import tempfile

    _load_modules()
    res: dict = {"pid": os.getpid(), "frozen": bool(getattr(sys, "frozen", False) or "__compiled__" in globals())}
    seen: list = []
    global _js
    keep, _js = _js, (lambda fn, payload: seen.append(fn))
    try:
        res["worker"] = _heavy("_selftest", {"sleep": 0.5, "echo": "hello"}, lambda: {"ok": False, "in_process": True})
        res["progress_events"] = seen.count("onProgress")
        res["crash"] = _heavy("_selftest", {"exit": 3}, lambda: {"ok": False, "in_process": True})
        d = Path(tempfile.mkdtemp(prefix="colsift_selftest_"))
        rows = ["DOC_NO,TAX_CODE,AMOUNT"] + [f"D{i:05d},{'YQ' if i % 3 else 'YR'},{i}.50" for i in range(5000)]
        (d / "t.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        job = {"files": [str(d / "t.csv")], "columns": [{"name": "DOC_NO", "include": True}],
               "filters": {"type": "group", "mode": "and", "children": [
                   {"type": "rule", "column": "TAX_CODE", "op": "equals", "value": "YR"}]},
               "output": {"folder": str(d / "out"), "format": "xlsx"}}
        res["count"] = Api().count(job)
        res["run"] = _heavy("run_setup", {"setup": {"groups": [{"name": "T", "files": job["files"], "setup": job}],
                                                    "output": job["output"]}}, lambda: {"ok": False, "in_process": True})
        res["convert"] = _heavy("convert", {"job": {"files": job["files"], "folder": str(d / "pq")}},
                                lambda: {"ok": False, "in_process": True})
        res["browse"] = Api().data_browse({"path": str(d / "t.csv"), "limit": 10,
                                           "view": {"filters": [{"column": "TAX_CODE", "op": "equals", "value": "YR"}]}})
        res["combine"] = _heavy("data_combine", {"p": {"files": job["files"], "folder": str(d / "dm"), "name": "all"}},
                                lambda: {"ok": False, "in_process": True})
        pdf = Api().pdf_html()
        res["pdf"] = {"ok": bool(pdf.get("ok")), "bytes": len(pdf.get("html") or ""), "error": pdf.get("error"),
                      "libraries": all(k in (pdf.get("html") or "") for k in ("globalThis.pdfjsLib", "PDFLib", "fontkit", "window.pdfApp"))}
        st = Api().studio_html()
        res["studio"] = {"ok": bool(st.get("ok")), "bytes": len(st.get("html") or ""),
                         "hooks": "ColSift live data" in (st.get("html") or ""), "error": st.get("error")}
        res["memory"] = Api().memory()
        res["ocr"] = _selftest_ocr(d)          # told, not checked: the build machine may have no OCR language
        res["headless"] = _selftest_headless(d, job)
        try:
            import prefs
            dg = diagnostics()
            res["diagnostics"] = {"ok": dg["ok"], "version": dg["version"], "profile": prefs.apply(), "text": dg["text"]}
        except Exception as e:  # noqa: BLE001 — reported as a failed check
            res["diagnostics"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        res["schedule"] = _selftest_schedule()  # told, not checked
    finally:
        _js = keep
    w, c, n, r, m = res["worker"], res["crash"], res["count"], res["run"], res["memory"]
    checks = {
        "worker ran in its own process": bool(w.get("ok")) and w.get("pid") not in (None, os.getpid()),
        "worker reported progress": res["progress_events"] > 0,
        "worker memory measured": (w.get("peak_memory") or 0) > 0,
        "a dying worker is reported, not fatal": bool(c.get("crashed")) and not c.get("ok"),
        "count in the worker": n.get("total") == 1667,
        "run in the worker wrote a workbook": bool(r.get("ok")) and any(str(p).endswith(".xlsx") for p in r.get("written") or []),
        "memory meter reads this process and the machine": (m.get("app") or 0) > 0 and (m.get("total") or 0) > 0,
        "Convert to Parquet in the worker": bool(res["convert"].get("ok")) and any(
            str(p).endswith(".parquet") for p in res["convert"].get("written") or []),
        "Measure Studio ships with the app": res["studio"]["ok"] and res["studio"]["hooks"],
        "Data module browses a filtered page": bool(res["browse"].get("ok")) and len(res["browse"].get("rows") or []) == 10,
        "Data module combines into Parquet in the worker": res["combine"].get("rows") == 5000,
        "PDF module ships with pdf.js and pdf-lib": res["pdf"]["ok"] and res["pdf"]["libraries"],
        "settings, diagnostics and the version": bool(res["diagnostics"].get("ok")) and bool(res["diagnostics"].get("version")),
        "a scheduled run leaves its report": bool((res["headless"].get("entry") or {}).get("report"))
            and Path((res["headless"].get("entry") or {}).get("report") or "-").exists(),
        "a scheduled run (--run) works with no window": res["headless"].get("code") == 0
            and bool(res["headless"].get("entry", {}).get("ok")) and res["headless"].get("rows") == 1667,
    }
    res["checks"] = checks
    Path(out).write_text(json.dumps(res, indent=2, default=str), encoding="utf-8")
    return 0 if all(checks.values()) else 1


class _WindowCheck:
    """`--selftest-window out.json`: opens the real window, changes the setup, clicks its
    X, and sees that it stays open and asks; "Keep working" keeps it, a second X and
    "Close without saving" ends it. Run on Windows by the build (it needs a desktop)."""

    def __init__(self, out: str):
        self.out, self.steps, self.error, self.done = Path(out), {}, "", False
        self.t0 = time.monotonic()

    def _until(self, name: str, js: str, seconds: float = 30) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if _WINDOW.evaluate_js(js):
                    self.steps[name] = True
                    return True
            except Exception as e:  # noqa: BLE001 — the page is still loading
                self.error = f"{type(e).__name__}: {e}"
            time.sleep(0.25)
        self.steps[name] = False
        return False

    def _click_x(self) -> None:
        """What a click on the X sends the window: WM_CLOSE."""
        import ctypes
        hwnd = ctypes.windll.user32.FindWindowW(None, TITLE)
        ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)

    def go(self) -> None:
        shown = "document.querySelector('#closeDlg').classList.contains('on')"
        try:
            if not _WINDOW.events.loaded.wait(90):
                raise RuntimeError("the page did not load")
            self._until("the page is ready", "window.CLOSE_READY === true", 60)
            _WINDOW.evaluate_js("S.output.folder = 'C:/colsift-window-check'; 1")
            self._click_x()
            self._until("X asks first", shown)
            _WINDOW.evaluate_js("document.querySelector('#clStay').click(); 1")
            self._until("Keep working closes the question", f"!{shown}")
            time.sleep(1.0)
            self._until("and the window is still here", "1 + 1 === 2", 5)
            self._click_x()
            self._until("X asks again", shown)
            self.done = True
            _WINDOW.evaluate_js("document.querySelector('#clDrop').click(); 1")
            time.sleep(20)
            self.done, self.error = False, "the window did not close"
        except Exception as e:  # noqa: BLE001 — reported as a failed check
            if not self.done:
                self.error = f"{type(e).__name__}: {e}"
        self.finish()
        os._exit(1)

    def finish(self) -> int:
        ok = self.done and len(self.steps) == 5 and all(self.steps.values())
        self.out.write_text(json.dumps({"ok": ok, "steps": {**self.steps, "Close without saving ends it": self.done},
                                        "error": "" if ok else self.error, "seconds": round(time.monotonic() - self.t0, 1)},
                                       indent=1), encoding="utf-8")
        return 0 if ok else 1


TITLE = "ColSift — column extractor"


def main() -> None:
    global _WINDOW
    # First reads of several workbooks run in worker processes (see engine.prepare).
    # Harmless when not frozen; required for some frozen layouts. It has to come
    # before anything else, the import thread included.
    import multiprocessing
    multiprocessing.freeze_support()
    _install_logging()
    if "--selftest" in sys.argv:
        i = sys.argv.index("--selftest")
        raise SystemExit(selftest(sys.argv[i + 1] if len(sys.argv) > i + 1 else "colsift-selftest.json"))
    if "--run" in sys.argv:
        raise SystemExit(headless_run(sys.argv[1:]))
    if not UI.exists():
        print(f"ui.html missing next to app.py (looked in {HERE})", file=sys.stderr)
        raise SystemExit(1)
    threading.Thread(target=_load_modules, daemon=True).start()
    webview = _webview()
    _WINDOW = webview.create_window(
        TITLE,
        str(UI),
        js_api=Api(),
        width=1440,
        height=900,
        min_size=(1040, 660),
        background_color="#172026",
    )
    try:
        _WINDOW.events.closing += _closer().on_closing
    except Exception as e:  # noqa: BLE001 — an older pywebview: the window closes without asking
        _log(f"no closing event: {e}")
    check = None
    if "--selftest-window" in sys.argv:
        i = sys.argv.index("--selftest-window")
        check = _WindowCheck(sys.argv[i + 1] if len(sys.argv) > i + 1 else "colsift-window.json")
        threading.Thread(target=check.go, daemon=True).start()
    webview.start(debug=bool(os.environ.get("COLSIFT_DEBUG")))
    code = check.finish() if check is not None else 0
    _stop_work()
    import multiprocessing as mp
    for p in mp.active_children():          # readers of several workbooks at once
        p.terminate()
    # a call the page made may still be on a thread of its own; nobody is left to answer it
    os._exit(code)


if __name__ == "__main__":
    main()
