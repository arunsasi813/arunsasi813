"""
ColSift engine — pull a few columns out of very large text/Excel extracts.

No UI dependencies. Import from app.py (pywebview) or run headless:
    python engine.py --job job.json
"""

from __future__ import annotations

import csv as _csv
import hashlib
import io
import json
import operator
import os
import re
import shutil
import sys
import tempfile
import threading
import zlib
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

import polars as pl

# Every query prefers polars' streaming engine: aggregations over staged Parquet then
# read row groups as they go instead of loading whole columns first.
try:
    pl.Config.set_engine_affinity("streaming")
except Exception:  # noqa: BLE001 — an older polars without the switch
    pass

import analysis as A
import formula as F
import xlsxfast

TEXT_EXT = {".csv", ".txt", ".tsv", ".tab", ".dlt", ".del", ".dat",
            ".prn", ".psv", ".pip", ".asc", ".out"}
EXT_DELIM = {".csv": ",", ".tsv": "\t", ".tab": "\t", ".psv": "|", ".pip": "|"}
EXCEL_EXT = {".xlsx", ".xlsm", ".xlsb", ".xls"}
PARQUET_EXT = {".parquet", ".pq", ".parq"}
ALL_EXT = TEXT_EXT | EXCEL_EXT | PARQUET_EXT

DELIMS = {"comma": ",", "tab": "\t", "pipe": "|", "semicolon": ";", "space": " ", "caret": "^"}
XLSX_MAX_ROWS = 1_048_575  # minus header row


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def frozen() -> bool:
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def resource_dir() -> Path:
    """Where read-only bundled files live (ui.html). Under Nuitka onefile this is
    the temp extraction dir — correct for reading, wrong for writing."""
    return Path(__file__).resolve().parent


def app_dir() -> Path:
    """Where the exe actually sits, so writes survive a onefile run."""
    if frozen():
        for cand in (sys.argv[0], sys.executable):
            try:
                p = Path(cand).resolve()
            except OSError:
                continue
            if p.exists() and p.suffix.lower() in {".exe", ".bin", ""} and p.is_file():
                return p.parent
    return Path(__file__).resolve().parent


def writable(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / ".colsift_write_test"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _norm(p: str | os.PathLike) -> Path:
    return Path(str(p)).expanduser().resolve()


def brief(exc: Exception, limit: int = 300) -> str:
    """Polars dumps its whole query plan on failure — keep the first useful line."""
    msg = str(exc).split("\n\nResolved plan")[0].strip()
    msg = re.sub(r"\s*\n\s*", " ", msg)
    if len(msg) > limit:
        msg = msg[:limit].rstrip() + " ..."
    return f"{type(exc).__name__}: {msg}"


def dedupe(names: Iterable[Any]) -> list[str]:
    """Make a clean, unique, non-empty column-name list."""
    out: list[str] = []
    seen: dict[str, int] = {}
    for i, raw in enumerate(names):
        n = "" if raw is None else str(raw).strip()
        n = re.sub(r"\s+", " ", n)
        if not n or n.lower() in {"none", "nan", "null"}:
            n = f"col_{i + 1}"
        key = n.lower()
        if key in seen:
            seen[key] += 1
            n = f"{n} ({seen[key]})"
        else:
            seen[key] = 0
        out.append(n)
    return out


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


# --------------------------------------------------------------------------
# memory and logs — what the status bar shows, and where crashes are written
# --------------------------------------------------------------------------

def _win_memory(pid: int | None) -> tuple[int, int] | None:
    import ctypes
    from ctypes import wintypes

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
    k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    h = k32.GetCurrentProcess() if pid is None else k32.OpenProcess(0x1000 | 0x0010, False, int(pid))
    if not h:
        return None
    try:
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        if not k32.K32GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return None
        return int(pmc.WorkingSetSize), int(pmc.PeakWorkingSetSize)
    finally:
        if pid is not None:
            k32.CloseHandle(h)


def process_memory(pid: int | None = None) -> tuple[int, int] | None:
    """(resident bytes now, peak resident bytes) of this process or `pid` — what
    Task Manager calls Memory. None where the platform won't say."""
    try:
        if sys.platform.startswith("win"):
            return _win_memory(pid)
        status = Path(f"/proc/{pid or 'self'}/status")
        if status.exists():
            vals = {}
            for line in status.read_text().splitlines():
                k, _, v = line.partition(":")
                if k in ("VmRSS", "VmHWM"):
                    vals[k] = int(v.split()[0]) * 1024
            return vals.get("VmRSS", 0), vals.get("VmHWM", 0)
        if pid is None:
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return peak, peak            # macOS reports bytes
    except Exception:  # noqa: BLE001 — a meter must never break anything
        return None
    return None


def system_memory() -> tuple[int, int] | None:
    """(total, available) physical memory in bytes."""
    try:
        if sys.platform.startswith("win"):
            import ctypes
            from ctypes import wintypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return int(ms.ullTotalPhys), int(ms.ullAvailPhys)
            return None
        info = Path("/proc/meminfo")
        if info.exists():
            vals = {}
            for line in info.read_text().splitlines():
                k, _, v = line.partition(":")
                if k in ("MemTotal", "MemAvailable"):
                    vals[k] = int(v.split()[0]) * 1024
            return vals.get("MemTotal", 0), vals.get("MemAvailable", 0)
    except Exception:  # noqa: BLE001
        return None
    return None


def log_dir() -> Path:
    """Where crash reports go: beside the workbook cache on local disk."""
    local = os.environ.get("LOCALAPPDATA")
    for cand in filter(None, (Path(os.environ["COLSIFT_LOGS"]) if os.environ.get("COLSIFT_LOGS") else None,
                              Path(local) / "ColSift" / "logs" if local else None,
                              Path.home() / ".colsift" / "logs",
                              Path(tempfile.gettempdir()) / "colsift-logs")):
        if writable(cand):
            return cand
    return Path(tempfile.gettempdir())


# --------------------------------------------------------------------------
# run parameters — {PERIOD} and friends
# --------------------------------------------------------------------------
# One saved setup, every month: a parameter is a name used as {NAME} anywhere in a
# setup — folders, file rules, filter values, column text, SQL, the output's name
# and folder — and filled in when it runs: a fixed value, one asked for at Run, or
# a date worked out from today in a format of your choosing.

PARAM_MODES = [("fixed", "Fixed value"), ("ask", "Ask at each run"), ("today", "Today"),
               ("yesterday", "Yesterday"), ("this_month", "This month"), ("last_month", "Last month"),
               ("this_quarter", "This quarter"), ("last_quarter", "Last quarter"),
               ("this_year", "This year"), ("last_year", "Last year")]
PARAM_FORMATS = {"today": "yyyy-mm-dd", "yesterday": "yyyy-mm-dd", "this_month": "yyyy-mm", "last_month": "yyyy-mm",
                 "this_quarter": "yyyy-Qq", "last_quarter": "yyyy-Qq", "this_year": "yyyy", "last_year": "yyyy"}
_PARAM_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
_PARAM_REF = re.compile(r"\{([A-Za-z][A-Za-z0-9_]{0,39})\}")
_DATE_TOKENS = re.compile(r"yyyy|YYYY|yy|YY|MMMM|mmmm|Mmmm|MMM|mmm|Mmm|mm|MM|m|M|dd|DD|d|D|q")
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
           "October", "November", "December"]


def format_date(d: date, fmt: str) -> str:
    """Excel-style date codes: yyyy yy, mmmm (July) MMMM (JULY) mmm (Jul) MMM (JUL),
    mm m, dd d, and q for the quarter (yyyy-Qq -> 2026-Q3). Anything else is copied as it is."""
    def tok(m: re.Match) -> str:
        t = m.group(0)
        name = _MONTHS[d.month - 1]
        return {"yyyy": f"{d.year:04d}", "YYYY": f"{d.year:04d}", "yy": f"{d.year % 100:02d}", "YY": f"{d.year % 100:02d}",
                "mmmm": name, "Mmmm": name, "MMMM": name.upper(), "mmm": name[:3], "Mmm": name[:3],
                "MMM": name[:3].upper(), "mm": f"{d.month:02d}", "MM": f"{d.month:02d}", "m": str(d.month),
                "M": str(d.month), "dd": f"{d.day:02d}", "DD": f"{d.day:02d}", "d": str(d.day), "D": str(d.day),
                "q": str((d.month - 1) // 3 + 1)}[t]
    return _DATE_TOKENS.sub(tok, fmt)


def _auto_date(mode: str, today: date) -> date:
    from datetime import timedelta

    def month_back(d: date, n: int) -> date:
        y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
        return date(y, m + 1, 1)
    if mode == "today":
        return today
    if mode == "yesterday":
        return today - timedelta(days=1)
    if mode == "this_month":
        return today.replace(day=1)
    if mode == "last_month":
        return month_back(today, 1)
    if mode == "this_quarter":
        return date(today.year, (today.month - 1) // 3 * 3 + 1, 1)
    if mode == "last_quarter":
        return month_back(date(today.year, (today.month - 1) // 3 * 3 + 1, 1), 3)
    if mode == "this_year":
        return date(today.year, 1, 1)
    if mode == "last_year":
        return date(today.year - 1, 1, 1)
    raise ValueError(f"unknown parameter mode {mode}")


def _param_owner(obj: Any) -> dict | None:
    """Where a payload keeps its parameter list: itself, or its job / setup inside."""
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("params"), list):
        return obj
    for k in ("job", "workspace", "setup"):
        if isinstance(obj.get(k), dict) and isinstance(obj[k].get("params"), list):
            return obj[k]
    return None


def param_values(obj: Any, given: dict | None = None, today: date | None = None) -> dict[str, str]:
    """Each parameter's value now: `given` (the answers at Run, --set) first, then
    the setup's last answers for 'ask', then fixed values and dates from today."""
    owner = _param_owner(obj)
    if owner is None:
        return {}
    answers = {**(owner.get("param_values") or {}), **(given or {})}
    today = today or date.today()
    out: dict[str, str] = {}
    for p in owner.get("params") or []:
        name = str(p.get("name") or "").strip()
        if not _PARAM_NAME.match(name):
            continue
        mode = p.get("mode") or "fixed"
        if name in (given or {}):
            out[name] = str(given[name])
        elif mode == "fixed":
            out[name] = str(p.get("value") or "")
        elif mode == "ask":
            out[name] = str(answers.get(name, p.get("value") or ""))
        else:
            out[name] = format_date(_auto_date(mode, today), p.get("format") or PARAM_FORMATS.get(mode, "yyyy-mm-dd"))
    return out


def _subst(x: Any, values: dict[str, str], skip: frozenset = frozenset({"params", "param_values", "id"})) -> Any:
    if isinstance(x, str):
        return _PARAM_REF.sub(lambda m: values.get(m.group(1), m.group(0)), x) if "{" in x else x
    if isinstance(x, list):
        return [_subst(v, values) for v in x]
    if isinstance(x, dict):
        return {k: (v if k in skip else _subst(v, values)) for k, v in x.items()}
    return x


def apply_params(obj: Any, given: dict | None = None, values: dict | None = None) -> Any:
    """A copy of a job, a setup or a payload holding one, with every {NAME} of a
    parameter filled in. Names that aren't parameters are left alone — a regex's
    \\d{6} is not one. Applying it twice changes nothing more."""
    vals = values if values is not None else param_values(obj, given)
    return _subst(obj, vals) if vals else obj


def is_excel(path: Path) -> bool:
    return path.suffix.lower() in EXCEL_EXT


def is_parquet(path: Path) -> bool:
    return path.suffix.lower() in PARQUET_EXT


def file_kind(path: Path) -> str:
    return "excel" if is_excel(path) else "parquet" if is_parquet(path) else "text"


def resolve_delim(name_or_char: str) -> str:
    if not name_or_char:
        return ","
    return DELIMS.get(name_or_char, name_or_char[:1])


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------

def list_folder(folder: str, recursive: bool = False, pattern: str = "") -> dict:
    """Files in a folder that this tool can actually open."""
    root = _norm(folder)
    if not root.is_dir():
        return {"ok": False, "error": f"Not a folder: {root}", "files": []}

    it = root.rglob("*") if recursive else root.glob("*")
    rx = None
    if pattern.strip():
        # wildcard -> regex, case-insensitive
        rx = re.compile(
            "^" + re.escape(pattern.strip()).replace(r"\*", ".*").replace(r"\?", ".") + "$",
            re.I,
        )

    files = []
    for p in it:
        try:
            if not p.is_file() or p.name.startswith("~$"):
                continue
            if p.suffix.lower() not in ALL_EXT:
                continue
            if rx and not rx.match(p.name):
                continue
            st = p.stat()
            files.append(
                {
                    "name": p.name,
                    "path": str(p),
                    "rel": str(p.relative_to(root)),
                    "ext": p.suffix.lower(),
                    "kind": file_kind(p),
                    "size": st.st_size,
                    "size_h": human_size(st.st_size),
                    "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
        except OSError:
            continue

    files.sort(key=lambda f: f["name"].lower())
    return {"ok": True, "root": str(root), "files": files, "count": len(files)}


def sheet_names(path: str) -> list[str]:
    p = _norm(path)
    if not is_excel(p):
        return []
    try:
        return list(_book(p).sheet_names)
    except Exception:
        pass
    try:
        from openpyxl import load_workbook

        wb = load_workbook(str(p), read_only=True, data_only=True)
        try:
            return list(wb.sheetnames)
        finally:
            wb.close()
    except Exception as exc:
        raise RuntimeError(f"Cannot read sheets from {p.name}: {exc}") from exc


# --------------------------------------------------------------------------
# raw peek — the physical first lines, so you can pick the header row
# --------------------------------------------------------------------------

def _open_text(path: Path, encoding: str):
    enc = encoding or "utf-8"
    return open(path, "r", encoding=enc, errors="replace", newline="")


_TRANSCODED: dict[tuple, Path] = {}


def as_utf8(path: Path, encoding: str) -> Path:
    """polars reads UTF-8 only. Copy odd encodings once, in chunks, and reuse."""
    enc = (encoding or "utf-8").lower().replace("_", "-")
    if enc in {"utf-8", "utf8", ""}:
        return path
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size, enc)
    cached = _TRANSCODED.get(key)
    if cached and cached.exists():
        return cached

    import tempfile

    tmp = Path(tempfile.gettempdir()) / f"colsift_{abs(hash(key)):x}.txt"
    with open(path, "r", encoding=enc, errors="replace", newline="") as src, \
         open(tmp, "w", encoding="utf-8", newline="") as dst:
        while chunk := src.read(1 << 20):
            dst.write(chunk)
    _TRANSCODED[key] = tmp
    return tmp


def raw_peek(path: str, n: int = 40, encoding: str = "utf-8", sheet: str | None = None) -> dict:
    """First n physical rows, unparsed. Drives the header-row picker."""
    p = _norm(path)
    if not p.exists():
        return {"ok": False, "error": f"File not found: {p}"}

    if is_parquet(p):
        try:
            lf = pl.scan_parquet(p, glob=False)
            names = lf.collect_schema().names()
            df = parquet_text(lf.head(max(0, n - 1))).collect()
            total = int(lf.select(pl.len()).collect().item())
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": brief(exc)}
        rows = [list(names)] + [["" if v is None else v for v in r] for r in df.iter_rows()]
        lines = [" | ".join(str(c) for c in r) for r in rows]
        return {"ok": True, "kind": "parquet", "lines": lines, "cells": rows, "delimiter": None,
                "rows_est": total + 1, "fast": True}

    if is_excel(p):
        rows, extra = None, {}
        if _cached_sheet(p, sheet) is None:
            try:   # stream just these rows instead of parsing the whole sheet
                r = xlsxfast.read_rows(p, sheet, n)
                if r["exact"]:
                    rows = [["" if c is None else c for c in row] for row in r["rows"]]
                    extra = {"fast": True, "rows_est": r.get("rows_est")}
            except Exception:  # noqa: BLE001 — .xls/.xlsb or an odd layout: calamine below
                rows = None
        if rows is None:
            try:
                rows = _excel_raw_rows(p, sheet, n)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        lines = [" | ".join("" if c is None else str(c) for c in r) for r in rows]
        return {"ok": True, "kind": "excel", "lines": lines, "cells": rows, "delimiter": None, **extra}

    lines = []
    try:
        with _open_text(p, encoding) as fh:
            for i, line in enumerate(fh):
                if i >= n:
                    break
                lines.append(line.rstrip("\r\n"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    return {"ok": True, "kind": "text", "lines": lines,
            "delimiter": sniff_delimiter(lines, p.suffix.lower())}


def sniff_delimiter(lines: list[str], ext: str = "") -> str:
    """Consistency beats frequency: the right separator splits every line the same way."""
    rows = [l for l in lines[:25] if l.strip()]
    if not rows:
        return EXT_DELIM.get(ext, ",")

    def score(d: str) -> tuple:
        counts = [l.count(d) for l in rows]
        if not any(counts):
            return (0, 0)
        common = max(set(counts), key=counts.count)
        if common == 0:
            return (0, 0)
        agree = counts.count(common) / len(counts)
        return (agree, common)

    ranked = sorted(",\t|;^~".replace(",", ","), key=lambda d: score(d), reverse=True)
    hint = EXT_DELIM.get(ext)
    if hint and score(hint)[0] >= 0.9:
        return hint
    best = ranked[0]
    if score(best)[0] < 0.5:
        try:
            return _csv.Sniffer().sniff("\n".join(rows), delimiters=",\t|;^").delimiter
        except Exception:
            return hint or ","
    return best


def suggest_header_row(lines: list[str], delimiter: str | None) -> int:
    """First row that looks like labels: most non-empty cells, mostly non-numeric."""
    best_row, best_score = 1, -1.0
    for i, line in enumerate(lines[:30]):
        cells = line.split(delimiter) if delimiter else [c.strip() for c in line.split(" | ")]
        cells = [c.strip().strip('"') for c in cells]
        filled = [c for c in cells if c]
        if len(filled) < 2:
            continue
        wordy = sum(1 for c in filled if not re.fullmatch(r"[-+]?[\d.,/ ]+", c))
        score = len(filled) * 2 + (wordy / len(filled)) * 10 - i * 0.4
        if score > best_score:
            best_score, best_row = score, i + 1
    return best_row


_PEEK_CACHE: dict[tuple, dict] = {}


def _peek_key(p: Path, encoding: str, sheet: str | None) -> tuple:
    try:
        st = p.stat()
    except OSError:
        return (str(p), 0, encoding, sheet or "")
    return (str(p), st.st_mtime_ns, encoding, sheet or "")


def _peek_cached(path: str, encoding: str, sheet: str | None) -> dict:
    p = _norm(path)
    if not p.exists():
        return {"ok": False}
    key = _peek_key(p, encoding, sheet)
    hit = _PEEK_CACHE.get(key)
    if hit is None:
        hit = raw_peek(path, 30, encoding, sheet)
        if len(_PEEK_CACHE) > 64:
            _PEEK_CACHE.clear()
        _PEEK_CACHE[key] = hit
    return hit


# --------------------------------------------------------------------------
# excel readers (calamine first, openpyxl fallback)
# --------------------------------------------------------------------------

def _book(p: Path):
    # Opening is free (measured ~0 ms); calamine does its parsing in load_sheet.
    import fastexcel

    return fastexcel.read_excel(str(p))


def clear_cache() -> None:
    """Drop the small in-memory lookups. The on-disk workbook cache is separate."""
    _PEEK_CACHE.clear()
    _HEADER_CACHE.clear()
    _WIDTH_CACHE.clear()
    _WIDTH_DISK["loaded"] = None


# --------------------------------------------------------------------------
# workbook cache — parse each sheet once, then scan it as Parquet
# --------------------------------------------------------------------------
# calamine re-parses the whole sheet on every read and there is no way to stop it
# early, so peek -> columns -> preview -> count -> extract used to cost five full
# parses per workbook. The first read now writes the raw sheet (every row, every
# column, headerless) to Parquet; everything after is a lazy scan that reads only
# the columns and row groups a query touches. The raw copy is header-independent,
# so moving the header row or changing filters never invalidates it.

CACHE_VERSION = 2
# Row groups of ColSift's own Parquet files (caches, staged files): reading one is
# what a streaming query holds per thread, so small groups keep a pass over a big
# file to tens of MB — measured: copying 1.5M rows x 12 columns took +270 MB with the
# default groups, +84 MB with these.
STAGE_RG = 16_384
CACHE_CAP_GB = float(os.environ.get("COLSIFT_CACHE_GB") or 10)
_CACHE_ON = os.environ.get("COLSIFT_NO_CACHE", "").lower() not in {"1", "true", "yes"}
_CACHE_DIR: Path | None = None
_HEADER_CACHE: dict[tuple, list[str]] = {}
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def set_cache(on: bool) -> None:
    global _CACHE_ON
    _CACHE_ON = bool(on)


def cache_on() -> bool:
    return _CACHE_ON and cache_dir() is not None


def cache_dir() -> Path | None:
    """Local disk, never beside the exe: the copies are big and the exe may sit on
    a share. Templates are the opposite case — small, and they belong with the app."""
    global _CACHE_DIR
    if _CACHE_DIR is not None:
        return _CACHE_DIR
    env, local = os.environ.get("COLSIFT_CACHE"), os.environ.get("LOCALAPPDATA")
    for cand in filter(None, (Path(env) if env else None,
                              Path(local) / "ColSift" / "cache" if local else None,
                              Path.home() / ".cache" / "colsift",
                              Path(tempfile.gettempdir()) / "colsift-cache")):
        if writable(cand):
            _CACHE_DIR = cand
            return cand
    return None


def _resolve_sheet(p: Path, sheet: str | None) -> str:
    names = sheet_names(str(p))
    if not names:
        raise ValueError(f"{p.name} has no sheets")
    return sheet if sheet in names else names[0]


def _sheet_key(p: Path, sheet: str) -> str:
    st = p.stat()
    raw = f"v{CACHE_VERSION}|{p}|{st.st_mtime_ns}|{st.st_size}|{sheet}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def _read_sheet_raw(p: Path, sheet: str) -> pl.DataFrame:
    """Every cell as text, no header handling. Columns c0..cN."""
    try:
        df = _calamine_sheet(p, sheet)
    except Exception:
        rows = _excel_raw_rows_direct(p, sheet, None)
        width = max((len(r) for r in rows), default=0)
        rows = [r + [""] * (width - len(r)) for r in rows]
        df = pl.DataFrame({f"c{i}": [r[i] for r in rows] for i in range(width)},
                          schema={f"c{i}": pl.String for i in range(width)})
    return df.rename({c: f"c{i}" for i, c in enumerate(df.columns)})


def build_sheet_cache(path: str, sheet: str | None = None) -> dict:
    """Parse one sheet into the cache. Module-level so a process pool can run it."""
    d = cache_dir()
    if d is None:
        raise RuntimeError("No writable cache folder")
    p = _norm(path)
    target = _resolve_sheet(p, sheet)
    key = _sheet_key(p, target)
    pq = d / f"{key}.parquet"
    if pq.exists():
        try:
            os.utime(pq)          # least-recently-used pruning reads this
        except OSError:
            pass
        return {"ok": True, "path": str(pq), "built": False}

    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    with lock:
        if pq.exists():
            return {"ok": True, "path": str(pq), "built": False}
        t0 = time.time()
        df = _read_sheet_raw(p, target)
        tmp = d / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp"
        df.write_parquet(tmp, compression="lz4", statistics=True, row_group_size=STAGE_RG)
        os.replace(tmp, pq)       # atomic — a crash never leaves a half-written cache
        st = p.stat()
        (d / f"{key}.json").write_text(json.dumps({
            "source": str(p), "sheet": target, "mtime_ns": st.st_mtime_ns,
            "size": st.st_size, "rows": df.height, "cols": df.width,
            "seconds": round(time.time() - t0, 2),
            "built": datetime.now().isoformat(timespec="seconds"),
        }), encoding="utf-8")
    _prune(d, keep=key, source=str(p), sheet=target)
    return {"ok": True, "path": str(pq), "built": True, "rows": df.height}


def _prune(d: Path, keep: str, source: str, sheet: str) -> None:
    """Drop superseded copies of the same sheet, stale temp files, then trim to the cap."""
    now = time.time()
    for tmp in d.glob("*.tmp"):
        try:
            if now - tmp.stat().st_mtime > 3600:
                shutil.rmtree(tmp, ignore_errors=True) if tmp.is_dir() else tmp.unlink()
        except OSError:
            pass
    for meta in d.glob("*.json"):
        if meta.stem == keep:
            continue
        try:
            m = json.loads(meta.read_text(encoding="utf-8"))
        except Exception:
            continue
        if m.get("source") == source and m.get("sheet") == sheet:
            for f in (meta, meta.with_suffix(".parquet")):
                try:
                    f.unlink()
                except OSError:
                    pass
            shutil.rmtree(d / meta.stem, ignore_errors=True)        # a text file's folder of blocks
    total, cap = 0, CACHE_CAP_GB * 1024 ** 3
    entries = _cache_entries(d)
    total = sum(e[1] for e in entries)
    for _, size, entry in sorted(entries):
        if total <= cap:
            break
        if entry.stem == keep or entry.name == keep:
            continue
        _drop_entry(entry)
        total -= size


def _cache_entries(d: Path) -> list[tuple[float, int, Path]]:
    """(last used, bytes, path) of every cached sheet (a file) and text file (a folder)."""
    out = []
    for e in list(d.glob("*.parquet")) + [x for x in d.glob("t_*") if x.is_dir() and not x.name.endswith(".tmp")]:
        try:
            size = sum(f.stat().st_size for f in e.glob("*.parquet")) if e.is_dir() else e.stat().st_size
            out.append((e.stat().st_mtime, size, e))
        except OSError:
            pass
    return out


def _drop_entry(entry: Path) -> None:
    if entry.is_dir():
        shutil.rmtree(entry, ignore_errors=True)
        meta = entry.with_name(entry.name + ".json")
    else:
        try:
            entry.unlink()
        except OSError:
            pass
        meta = entry.with_suffix(".json")
    try:
        meta.unlink()
    except OSError:
        pass


def cache_info() -> dict:
    d = cache_dir()
    if d is None:
        return {"ok": True, "on": False, "dir": "", "entries": 0, "bytes": 0, "size_h": "0 B"}
    entries = _cache_entries(d)
    size = sum(e[1] for e in entries)
    return {"ok": True, "on": _CACHE_ON, "dir": str(d), "entries": len(entries),
            "bytes": size, "size_h": human_size(size)}


def cache_clear() -> dict:
    d = cache_dir()
    n = 0
    if d is not None:
        for _, _, entry in _cache_entries(d):
            _drop_entry(entry)
            n += 1
        for f in list(d.glob("*.json")) + list(d.glob("*.tmp")):
            if f.is_dir():
                shutil.rmtree(f, ignore_errors=True)
                continue
            try:
                f.unlink()
            except OSError:
                pass
    clear_cache()
    return {"ok": True, "removed": n}


# --------------------------------------------------------------------------
# text cache — big CSV / TXT read once, in blocks, into Parquet
# --------------------------------------------------------------------------
# polars' CSV reader loads a whole file into memory before it parses a row — even for
# head(100), even when streaming — so a 2 GB extract cost 2 GB (more, while
# parsing) for every read. A text file over TEXT_CACHE_MB is now read once, 8 MB at
# a time cut at record boundaries, into a Parquet copy in the cache; every read
# after that (run, count, Find, dashboards) scans the copy, which streams in row
# groups. A sample of a file not cached yet reads only its first few MB.

TEXT_CACHE_MB = float(os.environ.get("COLSIFT_TEXT_CACHE_MB") or 48)
TEXT_BLOCK = 8 << 20
TEXT_INFLIGHT = 2              # blocks parsed at once on a first read (prefs.py sets it per PC)
TEXT_SAMPLE_BYTES = 8 << 20
TEXT_CACHE_VERSION = 2


def big_text(p: Path) -> bool:
    try:
        return not is_excel(p) and not is_parquet(p) and p.stat().st_size > TEXT_CACHE_MB * 1024 ** 2
    except OSError:
        return False


def _sample_width(target: Path, skip: int, sep: str, q: str) -> int:
    """Widest row within the first TEXT_SAMPLE_BYTES — a sample's columns, without
    reading the rest of the file. Remembered for the session."""
    key = "s|" + _width_key(target, skip, sep, q)
    if key in _WIDTH_CACHE:
        return _WIDTH_CACHE[key]
    first = next(_text_blocks(target, skip, q, TEXT_SAMPLE_BYTES, TEXT_SAMPLE_BYTES), b"")
    if not first:
        width = 0
    elif q and q.encode("utf-8") in first:
        rdr = _csv.reader(io.StringIO(first.decode("utf-8", "replace"), newline=""), delimiter=sep, quotechar=q)
        width = max((len(r) for r in rdr), default=0)
    else:
        width = max(map(operator.methodcaller("count", sep.encode("utf-8")), first.split(b"\n"))) + 1
    _WIDTH_CACHE[key] = width
    return width


def _text_layout(src: "Source", sample: bool = False, known: bool = False) -> tuple[Path, list[str], int, str, str] | None:
    """(UTF-8 file, column names, lines to skip, separator, quote) — what scan_csv got.
    With `sample`, the width comes from the start of the file only; with `known`, only
    a width already worked out (in this session or an earlier one) — None when none is."""
    p = _norm(src.path)
    sep, q = resolve_delim(src.delimiter), (src.quote_char or "")
    target = as_utf8(p, src.encoding)
    skip = (src.header_row + src.skip_after_header) if src.has_header else src.skip_after_header
    names: list[str] = []
    if src.has_header:
        names = _csv_header(p, src)
        if not names:
            raise ValueError(f"No header found at row {src.header_row} in {p.name}")
    if known:
        w = _known_width(target, skip, sep, q)
        if w is None:
            return None
    else:
        w = _sample_width(target, skip, sep, q) if sample else _data_width(target, skip, sep, q)
    width = max(len(names), w)
    names += [f"col_{i + 1}" for i in range(len(names), width)]
    return target, names, skip, sep, q


def _record_cut(buf: bytes, bq: bytes) -> int:
    """The last line end in `buf` outside quotes (an even number of quote marks before
    it — a doubled "" counts twice, so it never flips the parity), or -1."""
    pos = buf.rfind(b"\n")
    if not bq:
        return pos
    for _ in range(2000):
        if pos < 0 or buf.count(bq, 0, pos) % 2 == 0:
            return pos
        pos = buf.rfind(b"\n", 0, pos)
    return -1


def _text_blocks(target: Path, skip: int, q: str, block: int, limit: int | None = None):
    """The file after `skip` lines, as byte pieces that each end on a whole record."""
    bq = q.encode("utf-8") if q else b""
    with open(target, "rb") as fh:
        for _ in range(skip):
            if not fh.readline():
                return
        carry, seen = b"", 0
        while True:
            data = fh.read(block)
            seen += len(data)
            if not data:
                if carry.strip():
                    yield carry
                return
            buf = carry + data
            cut = _record_cut(buf, bq)
            if cut < 0:
                carry = buf
                continue
            yield buf[:cut + 1]
            carry = buf[cut + 1:]
            if limit and seen >= limit:
                return


def _parse_block(piece: bytes, names: list[str], sep: str, q: str, comment: str) -> pl.DataFrame:
    kw: dict[str, Any] = dict(has_header=False, separator=sep, quote_char=q or None,
                              schema={n: pl.String for n in names}, truncate_ragged_lines=True,
                              ignore_errors=True, encoding="utf8-lossy", raise_if_empty=False,
                              missing_columns="insert")       # a block may hold no row as wide as the file's widest
    if comment:
        kw["comment_prefix"] = comment
    return pl.read_csv(io.BytesIO(piece), **kw)


def _text_key(p: Path, src: "Source", names: list[str]) -> str:
    st = p.stat()
    raw = (f"t{TEXT_CACHE_VERSION}|{p}|{st.st_mtime_ns}|{st.st_size}|{src.header_row}|{src.has_header}|"
           f"{src.skip_after_header}|{src.delimiter}|{src.quote_char}|{src.comment_prefix}|{src.encoding}|"
           + "\x1f".join(names))
    return "t_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def cached_text(src: "Source", scan: bool = True) -> Path | None:
    """The cached copy of a text file read with these settings: a folder of Parquet
    blocks (renamed into place only when complete), or None. With scan=False, a file
    whose widest row was never measured is taken as not cached (it can't be: building
    the copy measures it) — a sample then doesn't pay for reading the whole file."""
    d = cache_dir()
    if d is None:
        return None
    p = _norm(src.path)
    try:
        layout = _text_layout(src, known=not scan)
        if layout is None:
            return None
        folder = d / _text_key(p, src, layout[1])
    except Exception:  # noqa: BLE001
        return None
    return folder if folder.is_dir() else None


def scan_text_cache(folder: Path | str) -> pl.LazyFrame:
    return pl.scan_parquet(sorted(str(x) for x in Path(folder).glob("*.parquet")))


def build_text_cache(src: "Source", on_block=None) -> dict:
    """Read one text file into the cache, a block at a time. Memory: one block parsed
    (about three times TEXT_BLOCK), whatever the file's size."""
    d = cache_dir()
    if d is None:
        raise RuntimeError("No writable cache folder")
    p = _norm(src.path)
    target, names, skip, sep, q = _text_layout(src)
    key = _text_key(p, src, names)
    folder = d / key
    if folder.is_dir():
        try:
            os.utime(folder)
        except OSError:
            pass
        return {"ok": True, "path": str(folder), "built": False}
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    with lock:
        if folder.is_dir():
            return {"ok": True, "path": str(folder), "built": False}
        t0 = time.time()
        parts = d / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp"
        shutil.rmtree(parts, ignore_errors=True)
        parts.mkdir(parents=True)
        rows = n = 0

        def one(k: int, piece: bytes) -> int:
            df = _parse_block(piece, names, sep, q, src.comment_prefix)
            df.write_parquet(parts / f"{k:06d}.parquet", compression="lz4", row_group_size=STAGE_RG)
            return df.height
        try:
            # blocks are cut in order by this thread and parsed + written by a few others
            # (polars lets go of the GIL); at most TEXT_INFLIGHT blocks wait at a time, so
            # memory stays a few blocks' worth. Parts are numbered: the order is kept.
            from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
            with ThreadPoolExecutor(max_workers=TEXT_INFLIGHT) as pool:
                busy = set()
                for n, piece in enumerate(_text_blocks(target, skip, q, TEXT_BLOCK), 1):
                    if len(busy) >= TEXT_INFLIGHT:
                        done, busy = wait(busy, return_when=FIRST_COMPLETED)
                        for f in done:
                            rows += f.result()
                        if on_block:
                            on_block(rows)
                    busy.add(pool.submit(one, n, piece))
                    del piece
                for f in busy:
                    rows += f.result()
                if on_block and busy:
                    on_block(rows)
            if n == 0:
                pl.DataFrame(schema={c: pl.String for c in names}).write_parquet(parts / "000000.parquet")
            os.replace(parts, folder)       # complete, or not there at all
        finally:
            shutil.rmtree(parts, ignore_errors=True)
        st = p.stat()
        (d / f"{key}.json").write_text(json.dumps({
            "source": str(p), "sheet": "(text)", "mtime_ns": st.st_mtime_ns, "size": st.st_size,
            "rows": rows, "cols": len(names), "seconds": round(time.time() - t0, 2),
            "built": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
    _prune(d, keep=key, source=str(p), sheet="(text)")
    return {"ok": True, "path": str(folder), "built": True, "rows": rows}


def _text_sample_lazy(src: "Source") -> pl.LazyFrame:
    """The first TEXT_SAMPLE_BYTES of a big text file, parsed — for previews and samples."""
    target, names, skip, sep, q = _text_layout(src, sample=True)
    first = next(_text_blocks(target, skip, q, TEXT_SAMPLE_BYTES, TEXT_SAMPLE_BYTES), b"")
    if not first:
        return pl.DataFrame(schema={c: pl.String for c in names}).lazy()
    return _parse_block(first, names, sep, q, src.comment_prefix).lazy()


def _excel_lazy(src: "Source") -> pl.LazyFrame:
    """Cached sheet with the header promoted — all lazy, nothing read yet."""
    info = build_sheet_cache(src.path, src.sheet)
    pq = info["path"]
    scan = pl.scan_parquet(pq)
    raw = scan.collect_schema().names()
    if src.has_header:
        top = max(0, src.header_row - 1)
        names = _HEADER_CACHE.get((pq, top))
        if names is None:
            head = scan.slice(top, 1).collect()
            names = dedupe(head.row(0)) if head.height else [f"col_{i + 1}" for i in range(len(raw))]
            _HEADER_CACHE[(pq, top)] = names
        data = scan.slice(top + 1 + src.skip_after_header)
    else:
        names = [f"col_{i + 1}" for i in range(len(raw))]
        data = scan.slice(src.skip_after_header)
    return data.rename(dict(zip(raw, names)))


def _workers(todo: list[tuple[str, str]]) -> int:
    env = os.environ.get("COLSIFT_WORKERS")
    if env and env.isdigit():
        return max(1, int(env))
    sizes = [Path(p).stat().st_size for p, _ in todo]
    # A sheet in memory runs ~10x its .xlsx size. Keep parallel parses honest on RAM.
    if max(sizes) > 250 * 1024 ** 2:
        return 1
    if len(todo) < 2 or sum(sizes) < 20 * 1024 ** 2:
        return 1          # pool start-up (~1-2 s on Windows) would eat the gain
    cap = 2 if sum(sizes) > 400 * 1024 ** 2 else 3
    return min(len(todo), cap, max(1, (os.cpu_count() or 2) // 2))


def prepare(files: list[str], source: dict | None, on_progress=None, workers: int | None = None) -> dict:
    """Parse every workbook that is not cached yet, several at once when it pays.

    calamine holds the GIL, so threads would not help — this uses processes. Each
    worker writes its own Parquet and returns a path, so no sheet data crosses a
    process boundary. If a pool cannot start (locked-down PC, antivirus, sandbox)
    it falls back to one at a time rather than failing."""
    if not cache_on():
        return {"built": 0, "errors": {}}
    errors: dict[str, str] = {}
    texts = [_norm(f) for f in files if big_text(_norm(f))]
    built = 0
    for i, p in enumerate(texts, 1):
        try:
            src = Source.from_dict({**(source or {}), "path": str(p)}).resolved()
            if cached_text(src) is None:
                if on_progress:
                    on_progress({"stage": "prepare", "file": p.name, "index": i, "total": len(texts)})
                build_text_cache(src)
                built += 1
        except Exception as exc:  # noqa: BLE001
            errors[str(p)] = brief(exc)
    sheet = (source or {}).get("sheet") or None
    todo = []
    for f in files:
        p = _norm(f)
        if not is_excel(p) or not p.exists():
            continue
        try:
            target = _resolve_sheet(p, sheet)
            if not (cache_dir() / f"{_sheet_key(p, target)}.parquet").exists():
                todo.append((str(p), target))
        except Exception:
            continue
    if not todo:
        return {"built": built, "errors": errors}

    done = 0

    def tick(path: str) -> None:
        if on_progress:
            on_progress({"stage": "prepare", "file": Path(path).name,
                         "index": done, "total": len(todo)})

    workers = workers or _workers(todo)
    if workers > 1:
        try:
            import multiprocessing as mp
            from concurrent.futures import ProcessPoolExecutor, as_completed

            with ProcessPoolExecutor(max_workers=workers,
                                     mp_context=mp.get_context("spawn")) as ex:
                futs = {ex.submit(build_sheet_cache, p, s): p for p, s in todo}
                for fut in as_completed(futs):
                    try:
                        fut.result()
                        done += 1
                        tick(futs[fut])
                    except Exception:  # noqa: BLE001 — retried below, one at a time
                        pass
        except Exception:  # noqa: BLE001 — pool never started
            traceback.print_exc()

    # Serial pass. After a pool this only does real work for what the pool did not
    # finish — a broken pool (locked-down PC, antivirus killing children), a worker
    # that ran out of memory — because build_sheet_cache returns at once for
    # anything already cached. Only a failure HERE is a genuine file error.
    for p, s in todo:
        if (cache_dir() / f"{_sheet_key(Path(p), s)}.parquet").exists():
            continue
        done += 1
        tick(p)
        try:
            build_sheet_cache(p, s)
        except Exception as exc:  # noqa: BLE001
            errors[p] = brief(exc)
    return {"built": built + len(todo) - len([e for e in errors if is_excel(Path(e))]), "errors": errors,
            "workers": workers}


def _calamine_sheet(p: Path, sheet: str | None, skip: int = 0, n: int | None = None,
                    use_columns: list[int] | None = None) -> pl.DataFrame:
    """Read a sheet as raw strings via calamine. Raises if fastexcel is unusable."""
    book = _book(p)
    names = list(book.sheet_names)
    target = sheet if (sheet and sheet in names) else names[0]
    kw = {"header_row": None, "skip_rows": skip, "n_rows": n, "dtypes": "string"}
    if use_columns is not None:
        kw["use_columns"] = use_columns
    sh = book.load_sheet_by_name(target, **kw)
    return sh.to_polars().with_columns(pl.all().cast(pl.String))


def _excel_raw_rows(p: Path, sheet: str | None, n: int | None) -> list[list[str]]:
    if cache_on():
        try:
            scan = pl.scan_parquet(build_sheet_cache(str(p), sheet)["path"])
            df = (scan.head(n) if n else scan).collect()
            return [["" if v is None else str(v) for v in row] for row in df.iter_rows()]
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    return _excel_raw_rows_direct(p, sheet, n)


def _excel_raw_rows_direct(p: Path, sheet: str | None, n: int | None) -> list[list[str]]:
    try:
        df = _calamine_sheet(p, sheet, 0, n)
        return [["" if v is None else str(v) for v in row] for row in df.iter_rows()]
    except Exception:
        pass  # fall through to openpyxl
    from openpyxl import load_workbook

    wb = load_workbook(str(p), read_only=True, data_only=True)
    try:
        ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb[wb.sheetnames[0]]
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if n is not None and i >= n:
                break
            rows.append(["" if v is None else str(v) for v in row])
        return rows
    finally:
        wb.close()


def _excel_frame(p: Path, sheet: str | None, header_row: int, skip_after: int,
                 has_header: bool, needed: set[str] | None = None) -> pl.DataFrame:
    """Whole sheet as strings, header promoted from the chosen row.

    When `needed` is known we read the label row first and hand calamine the column
    indices, so a 200-column sheet only decodes the handful we asked for."""
    top = (header_row - 1) if has_header else 0
    use = None
    if needed and has_header:
        # calamine re-parses the sheet on every read, so a probe read to learn the
        # column names would cost more than pruning saves. Only prune when the peek
        # already sitting in cache can tell us the names for free.
        pk = _PEEK_CACHE.get(_peek_key(p, "utf-8", sheet))
        cells = (pk or {}).get("cells")
        if cells and len(cells) > top:
            names = dedupe(cells[top])
            idx = [i for i, n in enumerate(names) if n in needed]
            if names and 0 < len(idx) < len(names):
                use = idx
    try:
        df = _calamine_sheet(p, sheet, skip=top, use_columns=use)
    except Exception:
        rows = _excel_raw_rows_direct(p, sheet, None)[top:]
        if not rows:
            return pl.DataFrame()
        width = max(len(r) for r in rows)
        rows = [r + [""] * (width - len(r)) for r in rows]
        df = pl.DataFrame(
            {f"c{i}": [r[i] for r in rows] for i in range(width)},
            schema={f"c{i}": pl.String for i in range(width)},
        )

    if df.height == 0:
        return df

    if has_header:
        names = dedupe(df.row(0))
        df = df.slice(1 + skip_after)
        names = names[:df.width]
    else:
        names = [f"col_{i + 1}" for i in range(df.width)]
        df = df.slice(skip_after)
    return df.rename(dict(zip(df.columns, names)))


# --------------------------------------------------------------------------
# source spec -> LazyFrame
# --------------------------------------------------------------------------

@dataclass
class Source:
    path: str
    sheet: str | None = None
    has_header: bool = True
    header_row: int = 1          # 1-based, physical row holding the labels
    skip_after_header: int = 0
    delimiter: str = ","          # name or literal char
    quote_char: str = '"'
    comment_prefix: str = ""
    encoding: str = "utf-8"
    trim: bool = True
    blank_as_null: bool = True
    auto_header: bool = False     # detect the label row per file
    auto_delimiter: bool = True   # sniff the separator per file
    sample_rows: int = 0          # preview only: read this many rows of an unread workbook

    @staticmethod
    def from_dict(d: dict) -> "Source":
        f = {k: v for k, v in (d or {}).items() if k in Source.__dataclass_fields__}
        return Source(**f)

    def resolved(self) -> "Source":
        """Fill in whatever was left on Auto, per file."""
        if is_parquet(_norm(self.path)):          # the labels are the file's own column names
            out = Source(**{k: getattr(self, k) for k in Source.__dataclass_fields__})
            out.has_header, out.header_row, out.skip_after_header = True, 1, 0
            return out
        if not (self.auto_header or (self.auto_delimiter and not is_excel(_norm(self.path)))):
            return self
        peek = _peek_cached(self.path, self.encoding, self.sheet)
        if not peek.get("ok"):
            return self
        out = Source(**{k: getattr(self, k) for k in Source.__dataclass_fields__})
        if self.auto_delimiter and peek.get("delimiter"):
            out.delimiter = peek["delimiter"]
        if self.auto_header and self.has_header:
            out.header_row = suggest_header_row(
                peek["lines"], resolve_delim(out.delimiter) if peek["kind"] == "text" else None
            )
        return out


def _csv_header(p: Path, src: Source) -> list[str]:
    sep = resolve_delim(src.delimiter)
    with _open_text(p, src.encoding) as fh:
        for _ in range(src.header_row - 1):
            if fh.readline() == "":
                return []
        line = fh.readline()
    if not line:
        return []
    reader = _csv.reader(io.StringIO(line), delimiter=sep, quotechar=src.quote_char or '"')
    try:
        return dedupe(next(reader))
    except StopIteration:
        return []


def load_lazy(src: Source, needed: set[str] | None = None) -> pl.LazyFrame:
    """Everything comes back as String — leading zeros and long doc numbers survive.

    `needed` is the set of columns the rest of the pipeline will actually touch.
    Passing it keeps the per-column cleanup off the other 200 columns and lets the
    CSV scan skip parsing them at all."""
    src = src.resolved()
    p = _norm(src.path)
    if not p.exists():
        raise FileNotFoundError(f"File not found: {p}")

    if is_parquet(p):
        lf = pl.scan_parquet(p, glob=False)
        if needed:
            keep = [c for c in lf.collect_schema().names() if c in needed]
            if keep:
                lf = lf.select(keep)
        return _finish(parquet_text(lf), src, needed)

    if is_excel(p):
        lf = None
        if src.sample_rows and _cached_sheet(p, src.sheet) is None:
            lf = _excel_sample_lazy(src)
        if lf is None and cache_on():
            try:
                lf = _excel_lazy(src)
            except Exception:  # noqa: BLE001 — disk full, locked folder: read directly
                traceback.print_exc()
        if lf is None:
            lf = _excel_frame(p, src.sheet, src.header_row, src.skip_after_header,
                              src.has_header, needed).lazy()
    elif (src.sample_rows and p.stat().st_size > TEXT_SAMPLE_BYTES and not (cache_on() and cached_text(src, scan=False))) \
            or (big_text(p) and cache_on()):
        cached = cached_text(src, scan=not src.sample_rows) if cache_on() else None
        if cached is not None:
            lf = scan_text_cache(cached)
        elif src.sample_rows:              # a sample: the first few MB, never the whole file
            lf = _text_sample_lazy(src)
        else:
            lf = scan_text_cache(build_text_cache(src)["path"])
    else:
        sep = resolve_delim(src.delimiter)
        kw: dict[str, Any] = dict(
            has_header=False,
            separator=sep,
            quote_char=(src.quote_char or None),
            infer_schema=False,
            truncate_ragged_lines=True,
            ignore_errors=True,
            encoding="utf8-lossy",
            raise_if_empty=False,
            missing_columns="insert",     # a first row narrower than the widest one is fine
        )
        if src.comment_prefix:
            kw["comment_prefix"] = src.comment_prefix

        target = as_utf8(p, src.encoding)
        skip = (src.header_row + src.skip_after_header) if src.has_header else src.skip_after_header
        names: list[str] = []
        if src.has_header:
            names = _csv_header(p, src)
            if not names:
                raise ValueError(f"No header found at row {src.header_row} in {p.name}")
        # Width comes from the widest row in the file, not the first one. Letting
        # polars infer it from row one broke files whose first row is short
        # (ShapeError) and silently truncated headerless files' wider rows.
        width = max(len(names), _data_width(target, skip, sep, src.quote_char or ""))
        names += [f"col_{i + 1}" for i in range(len(names), width)]
        kw.pop("infer_schema", None)
        lf = pl.scan_csv(target, skip_rows=skip, schema={n: pl.String for n in names}, **kw)

    return _finish(lf, src, needed)


def parquet_text(lf: pl.LazyFrame) -> pl.LazyFrame:
    """A Parquet file's typed columns as the text every ColSift step works on: dates
    as yyyy-mm-dd (a midnight time dropped), lists joined, structs as JSON, bytes as
    hex. The run's column formats (or Parquet output's detection) type them again."""
    conv = []
    for c, t in lf.collect_schema().items():
        e = pl.col(c)
        if t == pl.String:
            continue
        if t == pl.Date:
            conv.append(e.dt.to_string("%Y-%m-%d").alias(c))
        elif isinstance(t, pl.Datetime):
            conv.append(e.dt.to_string("%Y-%m-%d %H:%M:%S").str.replace(r" 00:00:00$", "").alias(c))
        elif isinstance(t, (pl.List, pl.Array)):
            inner = t.inner
            if inner is not None and (inner.is_numeric() or inner in (pl.String, pl.Boolean, pl.Categorical)):
                lst = e.arr.to_list() if isinstance(t, pl.Array) else e
                conv.append(lst.cast(pl.List(pl.String)).list.join(", ").alias(c))
            else:
                conv.append(pl.struct(e).struct.json_encode().str.replace(r'^\{"[^"]*":(.*)\}$', "$1").alias(c))
        elif isinstance(t, pl.Struct):
            conv.append(pl.when(e.is_null()).then(None).otherwise(e.struct.json_encode()).alias(c))
        elif t == pl.Binary:
            conv.append(e.bin.encode("hex").alias(c))
        elif isinstance(t, pl.Duration):
            conv.append(e.dt.total_seconds().cast(pl.String).alias(c))
        else:
            conv.append(e.cast(pl.String).alias(c))
    return lf.with_columns(conv) if conv else lf


_IDLIKE_NAME = re.compile(r"(^|[_\s.])(NO|NUM|NUMBER|ID|CODE|KEY|REF|TKT|DOC|PNR)([_\s.]|$)", re.I)


def parquet_plan(lf: pl.LazyFrame, formats: dict | None = None, detect: bool = True) -> list[pl.Expr]:
    """How each text column is stored in a Parquet output. Column formats set on the
    Output tab win; with `detect`, a text column whose every value reads as a number
    (or a date) becomes one, in one streaming pass. IDs stay text: ID-like names
    (…_NO, CODE, TICKET…), values with leading zeros, and long digit strings."""
    sch = lf.collect_schema()
    exprs: list[pl.Expr] = []
    given = {c: v for c, v in (formats or {}).items() if c in sch and sch[c] == pl.String}
    for c, fm in given.items():
        t = (fm or {}).get("type") or "text"
        if t == "number":
            exprs.append(F.clean_number(pl.col(c)).alias(c))
        elif t == "date":
            code = F.to_strftime((fm or {}).get("fmt") or "")
            fn = F.parse_datetime if F.has_time(code) else F.parse_date
            exprs.append(fn(pl.col(c), (fm or {}).get("date_in")).alias(c))
    rest = [c for c, t in sch.items() if t == pl.String and c not in given and not _IDLIKE_NAME.search(c)] if detect else []
    if not rest:
        return exprs
    # A column is typed only when EVERY value reads as a number (or a date), so one value
    # that doesn't, anywhere, settles it. The first PLAN_SAMPLE rows settle most columns
    # (names, codes, notes); only the columns still in the running are read in full —
    # and a date column with one layout is checked against that layout alone.
    try:
        st = lf.head(PLAN_SAMPLE).select(_type_probes(rest, sample=True)).collect(engine="streaming").row(0, named=True)
    except Exception:  # noqa: BLE001 — a plan the probe can't take: write as text
        return exprs
    full, verdict = [], {}
    for i, c in enumerate(rest):
        if not st[f"n{i}"]:                               # blank in the sample: the whole column decides
            verdict[c] = "any"
            full += _type_probes([c], tag=i)
        elif st[f"x{i}"] == 0 and not st[f"z{i}"] and not st[f"L{i}"]:
            verdict[c] = "number"
            full += _type_probes([c], tag=i, only="number")
        elif st[f"d{i}"] == 0:
            layout = next((k for k in range(len(F.AUTO_DATE_FORMATS)) if st[f"r{i}_{k}"] == 0), None)
            if layout is not None and not st[f"t{i}"]:
                verdict[c] = ("layout", layout)
                rx, fmt = F.AUTO_DATE_FORMATS[layout]
                v = pl.col(c).str.strip_chars()
                full.append(((v.is_not_null() & (v != "")) & ~(v.str.contains(rx) & v.str.to_date(fmt, strict=False).is_not_null()))
                            .sum().alias(f"q{i}"))
            else:
                verdict[c] = "date"
                full += _type_probes([c], tag=i, only="date")
    if not full:
        return exprs
    try:
        st = lf.select(full).collect(engine="streaming").row(0, named=True)
    except Exception:  # noqa: BLE001
        return exprs
    again = []
    for i, c in enumerate(rest):
        how = verdict.get(c)
        v = pl.col(c).str.strip_chars()
        if isinstance(how, tuple):
            if st[f"q{i}"] == 0:
                rx, fmt = F.AUTO_DATE_FORMATS[how[1]]
                exprs.append(v.str.to_date(fmt, strict=False).alias(c))
            else:                                          # another layout later on: the general check
                again.append(c)
            continue
        if how is None or (how != "date" and not st[f"n{i}"]):
            continue
        if how in ("number", "any") and st[f"x{i}"] == 0 and not st[f"z{i}"] and not st[f"L{i}"]:
            num = F.clean_number(v)
            exprs.append((num.cast(pl.Int64) if st[f"f{i}"] == 0 else num).alias(c))
        elif how in ("date", "any") and st[f"d{i}"] == 0:
            exprs.append((F.parse_datetime(v) if st[f"t{i}"] else F.parse_date(v)).alias(c))
    if again:
        try:
            st = lf.select(_type_probes(again, only="date")).collect(engine="streaming").row(0, named=True)
        except Exception:  # noqa: BLE001
            return exprs
        for i, c in enumerate(again):
            if st[f"d{i}"] == 0:
                v = pl.col(c).str.strip_chars()
                exprs.append((F.parse_datetime(v) if st[f"t{i}"] else F.parse_date(v)).alias(c))
    return exprs


PLAN_SAMPLE = 100_000


def _type_probes(cols: list[str], tag: int | None = None, only: str = "", sample: bool = False) -> list[pl.Expr]:
    """Counts that say whether every value of each column reads as a number / a date:
    n non-blank, x not a number, f not a whole number, z leading zero, L 12+ digits,
    d not a date, t has a time; on the sample, r<k> not in date layout k."""
    probes = []
    for j, c in enumerate(cols):
        i = j if tag is None else tag
        v = pl.col(c).str.strip_chars()
        nn = v.is_not_null() & (v != "")
        probes.append(nn.sum().alias(f"n{i}"))
        if only in ("", "number"):
            # each pattern is run only on the values that could match it (nulls elsewhere):
            # whole numbers the integer cast can't settle, a leading 0, 12 characters or more
            num = v.cast(pl.Float64, strict=False)
            whole = pl.when(num.is_not_null() & ~v.str.contains_any([".", "e", "E", "+", "n", "N", "i", "I"])).then(True).otherwise(
                pl.when(v.str.contains(",", literal=True)).then(v).str.contains(r"^-?[\d,]+$").fill_null(False))
            zero = pl.when(v.str.starts_with("0") | v.str.starts_with("-0")).then(v)
            long = pl.when(v.str.len_bytes() >= 12).then(v)
            probes += [(nn & F.clean_number(v).is_null()).sum().alias(f"x{i}"),
                       (nn & ~whole).sum().alias(f"f{i}"),
                       zero.str.contains(r"^-?0\d[\d,]*(\.\d+)?$").fill_null(False).sum().alias(f"z{i}"),
                       long.str.contains(r"^\d{12,}$").fill_null(False).sum().alias(f"L{i}")]
        if only in ("", "date"):
            probes += [(nn & (F.parse_date(v).is_null() | ~v.str.contains(r"[/\-.A-Za-z]"))).sum().alias(f"d{i}"),
                       (nn & v.str.contains(r"[ T]\d{1,2}:\d{2}")).sum().alias(f"t{i}")]
        if sample:
            probes += [(nn & ~v.str.contains(rx)).sum().alias(f"r{i}_{k}") for k, (rx, _) in enumerate(F.AUTO_DATE_FORMATS)]
    return probes


def write_parquet(lf: pl.LazyFrame, path: Path, plan: list[pl.Expr] | None = None) -> Path:
    """Stream to .parquet (zstd), through a .part file so a failed write leaves nothing."""
    tmp = path.with_name(path.name + ".part")
    lf = lf.with_columns(plan) if plan else lf
    try:
        lf.sink_parquet(tmp, compression="zstd")
    except Exception:  # noqa: BLE001 — a plan the streaming sink can't take
        lf.collect(engine="streaming").write_parquet(tmp, compression="zstd")
    _replace(tmp, path)
    return path


def _finish(lf: pl.LazyFrame, src: "Source", needed: set[str] | None) -> pl.LazyFrame:
    """Projection + the cleanup every reader shares, so every path yields the same rows."""
    have = lf.collect_schema().names()
    keep = [c for c in have if c in needed] if needed else have
    if needed and keep and len(keep) < len(have):
        lf = lf.select(keep)          # pushes down into the scan

    lf = lf.with_columns(pl.all().cast(pl.String))
    if src.trim:
        lf = lf.with_columns(pl.all().str.strip_chars())
    if src.blank_as_null:
        lf = lf.with_columns(
            pl.when(pl.all().str.len_chars() == 0).then(None).otherwise(pl.all()).name.keep()
        )
    return lf


_WIDTH_CACHE: dict[str, int] = {}
_WIDTH_DISK: dict = {"loaded": None, "lock": threading.Lock()}
WIDTH_KEEP = 5000                   # widths remembered on disk (most recent first)


def _width_key(target: Path, skip: int, sep: str, q: str) -> str:
    st = target.stat()
    return f"{target}|{st.st_mtime_ns}|{st.st_size}|{skip}|{sep}|{q}"


def _width_file() -> Path | None:
    d = cache_dir()
    return d / "widths.json" if d is not None else None


def _known_width(target: Path, skip: int, sep: str, q: str) -> int | None:
    """A file's widest row as measured before — this session, or an earlier one (kept
    with the cache, by file, modification time and size) — or None."""
    key = _width_key(target, skip, sep, q)
    if key in _WIDTH_CACHE:
        return _WIDTH_CACHE[key]
    f = _width_file()
    if f is not None and _WIDTH_DISK["loaded"] != str(f):
        with _WIDTH_DISK["lock"]:
            try:
                _WIDTH_CACHE.update({k: int(v) for k, v in json.loads(f.read_text(encoding="utf-8")).items()
                                     if k not in _WIDTH_CACHE})
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            _WIDTH_DISK["loaded"] = str(f)
    return _WIDTH_CACHE.get(key)


def _remember_width(key: str, width: int) -> None:
    _WIDTH_CACHE[key] = width
    f = _width_file()
    if f is None:
        return
    with _WIDTH_DISK["lock"]:
        try:
            try:
                kept = json.loads(f.read_text(encoding="utf-8"))
                kept = kept if isinstance(kept, dict) else {}
            except (OSError, ValueError):
                kept = {}
            kept.pop(key, None)
            kept[key] = width                       # newest last; the oldest go first
            if len(kept) > WIDTH_KEEP:
                kept = dict(list(kept.items())[-WIDTH_KEEP:])
            tmp = f.with_name(f"widths.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(kept), encoding="utf-8")
            os.replace(tmp, f)
        except OSError:
            pass


def _most_in_a_line(block: bytes, bsep: bytes) -> int:
    """The most separators on any one line of `block`. Polars counts them on every core
    (a line is one field: the "separator" is a control character the block doesn't have);
    plain Python when it can't."""
    odd = next((c for c in ("\x01", "\x02", "\x1f") if c.encode() not in block and c.encode() != bsep), None)
    if odd is not None and len(block) > 65_536:
        try:
            df = pl.read_csv(io.BytesIO(block), has_header=False, separator=odd, quote_char=None, schema={"l": pl.String},
                             encoding="utf8-lossy", truncate_ragged_lines=True, raise_if_empty=False)
            return int(df.select(pl.col("l").str.count_matches(bsep.decode("utf-8"), literal=True).max()).item() or 0)
        except Exception:  # noqa: BLE001 — the slow way is always right
            pass
    return max(map(operator.methodcaller("count", bsep), block.split(b"\n")), default=0)


def _data_width(target: Path, skip: int, sep: str, q: str) -> int:
    """Widest row after `skip`, cached per file. One pass over the bytes in 8 MB blocks,
    counting separators per line — constant memory whatever the file's size (a polars
    scan of every line held about twice the file). Quotes can hide separators inside
    fields, so a quoted file is measured with a proper CSV reader over a sample."""
    key = _width_key(target, skip, sep, q)
    known = _known_width(target, skip, sep, q)
    if known is not None:
        return known
    bsep, bq = sep.encode("utf-8"), q.encode("utf-8") if q else b""
    widest, quoted, line_no, carry = 0, False, 0, b""
    with open(target, "rb") as fh:
        while not quoted:                        # a quote anywhere: the sample below decides
            block = fh.read(8 << 20)
            if not block:
                break
            block = carry + block
            cut = block.rfind(b"\n")
            if cut < 0:
                carry = block
                continue
            carry, body = block[cut + 1:], block[:cut]
            while line_no < skip and body:           # the lines above the data
                _, nl, body = body.partition(b"\n")
                line_no += 1
                if not nl:
                    break
            if body:
                line_no = max(line_no, skip)
                widest = max(widest, _most_in_a_line(body, bsep))
                quoted = bool(bq) and bq in body
        if not quoted and carry and line_no >= skip:
            widest = max(widest, carry.count(bsep))
            quoted = quoted or bool(bq and bq in carry)
    if quoted:
        import itertools
        with open(target, "r", encoding="utf-8", errors="replace", newline="") as fh:
            for _ in range(skip):
                if not fh.readline():
                    break
            rdr = _csv.reader(itertools.islice(fh, 5000), delimiter=sep, quotechar=q)
            width = max((len(r) for r in rdr), default=0)
    else:
        width = widest + 1
    _remember_width(key, width)
    return width


LINESCAN_MIN_COLS = 4          # below this the normal scan already reads almost nothing
LINESCAN_MAX_ROWS = 250_000
LINESCAN_MAX_BYTES = 256 * 1024 ** 2


def _line_candidates(src: "Source", probe: list[str], fold: bool,
                     available: list[str], needed: set[str] | None) -> pl.LazyFrame | None:
    """grep before parse. Find the lines holding a search value anywhere, then parse
    only those with the file's own settings. The exact per-column test still runs on
    the result, so this only has to be a guaranteed SUPERSET of the true matches.

    Returns None whenever that guarantee is not provable, and the caller scans the
    file normally. Measured: 1.08 s -> 0.16 s on a 400k-row, 40-column extract."""
    src = src.resolved()
    p = _norm(src.path)
    if is_excel(p) or is_parquet(p) or not probe or (big_text(p) and cache_on()):
        return None
    sep, q = resolve_delim(src.delimiter), (src.quote_char or "")
    # A value holding the separator, a quote or a line break can be split across
    # fields or escaped in the raw text, so "substring of the line" stops holding.
    if any(sep in v or (q and q in v) or "\n" in v or "\r" in v for v in probe):
        return None
    # Only ASCII case-folding is exactly the same on a line as on a cell; other
    # scripts have context-dependent lower-casing (Greek final sigma, dotted I).
    if fold and not all(v.isascii() for v in probe):
        return None

    target = as_utf8(p, src.encoding)
    skip = (src.header_row + src.skip_after_header) if src.has_header else src.skip_after_header
    raw = pl.scan_csv(target, has_header=False, separator="\x1f", quote_char=None,
                      infer_schema=False, skip_rows=skip, new_columns=["line"],
                      encoding="utf8-lossy", truncate_ragged_lines=False, raise_if_empty=False)
    try:
        if raw.collect_schema().len() != 1:       # a stray \x1f in the first line
            return None
        line = pl.col("line").fill_null("")
        if q and raw.select(line.str.contains(q, literal=True).any()).collect(
                engine="streaming").item():
            return None                           # quoted fields may span lines
        cands = raw.filter(line.str.contains_any(probe, ascii_case_insensitive=fold)).collect(
            engine="streaming")
    except Exception:  # noqa: BLE001 — ragged \x1f later in the file, odd bytes: scan normally
        return None
    if cands.height > LINESCAN_MAX_ROWS or \
            (cands.height and cands["line"].str.len_bytes().sum() > LINESCAN_MAX_BYTES):
        return None                               # values too common to be worth it

    names = list(available)
    if not cands.height:
        empty = pl.DataFrame(schema={n: pl.String for n in names}).lazy()
        return _finish(empty, src, needed)
    kw: dict[str, Any] = dict(has_header=False, separator=sep, quote_char=None,
                              schema={n: pl.String for n in names},
                              truncate_ragged_lines=True, ignore_errors=True,
                              encoding="utf8-lossy")
    if src.comment_prefix:
        kw["comment_prefix"] = src.comment_prefix
    buf = ("\n".join(cands["line"].to_list()) + "\n").encode("utf-8")
    return _finish(pl.read_csv(io.BytesIO(buf), **kw).lazy(), src, needed)


def columns_of(src_dict: dict) -> dict:
    """A file's columns as the window lists them — the same names the preview uses:
    a workbook's from its streamed first rows (no full parse in the window), a big text
    file's from its header and widest row (no conversion just for names)."""
    src = Source.from_dict(src_dict)
    try:
        return {"ok": True, "columns": _schema_names(src)}
    except Exception as exc:
        return {"ok": False, "error": brief(exc), "columns": []}


# --------------------------------------------------------------------------
# filters
# --------------------------------------------------------------------------

FILTER_OPS = [   # id, label, needs a value, group in the picker
    ("not_empty", "is not empty", False, "Presence"), ("is_empty", "is empty", False, "Presence"),
    ("equals", "equals", True, "Text"), ("not_equals", "does not equal", True, "Text"),
    ("contains", "contains", True, "Text"), ("not_contains", "does not contain", True, "Text"),
    ("starts_with", "starts with", True, "Text"), ("not_starts_with", "does not start with", True, "Text"),
    ("ends_with", "ends with", True, "Text"), ("not_ends_with", "does not end with", True, "Text"),
    ("regex", "matches regex", True, "Text"), ("not_regex", "does not match regex", True, "Text"),
    ("in_list", "is one of", True, "List"), ("not_in_list", "is not one of", True, "List"),
    ("gt", "greater than", True, "Number"), ("gte", "greater or equal", True, "Number"),
    ("lt", "less than", True, "Number"), ("lte", "less or equal", True, "Number"),
    ("between", "between", True, "Number"), ("not_between", "not between", True, "Number"),
    ("is_number", "is a number", False, "Number"), ("not_number", "is not a number", False, "Number"),
    ("len_eq", "length is", True, "Length"), ("len_gt", "length greater than", True, "Length"),
    ("len_lt", "length less than", True, "Length"),
    ("date_on", "date is", True, "Date"), ("date_before", "date before", True, "Date"),
    ("date_after", "date after", True, "Date"), ("date_between", "date between", True, "Date"),
    ("is_date", "is a valid date", False, "Date"), ("not_date", "is not a valid date", False, "Date"),
    ("is_duplicate", "is duplicated in the file", False, "Duplicates"),
    ("is_unique", "appears once in the file", False, "Duplicates"),
    ("formula", "formula is TRUE", True, "Custom"),
]
COLUMN_COMPARE_OPS = {"equals", "not_equals", "contains", "not_contains", "starts_with", "ends_with",
                      "gt", "gte", "lt", "lte", "date_on", "date_before", "date_after"}
_NOVALUE = {o[0] for o in FILTER_OPS if not o[2]}


def _num(col: str) -> pl.Expr:
    return (
        pl.col(col)
        .str.replace_all(r"[,\s]", "")
        .str.replace_all(r"^\((.*)\)$", r"-$1")
        .cast(pl.Float64, strict=False)
    )


def _split_list(v: str) -> list[str]:
    parts = re.split(r"[\r\n;,]+", str(v))
    return [p.strip() for p in parts if p.strip()]


_OP_LABEL = {o[0]: o[1] for o in FILTER_OPS}


def _as_number(val: Any, col: str, op: str) -> float:
    s = str("" if val is None else val).replace(",", "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except ValueError:
        raise ValueError(
            f"Condition “{col} {_OP_LABEL.get(op, op)}” needs a number — got “{val}”"
        ) from None


def _as_date(val: Any, col: str, op: str, fmt: str | None = None) -> date:
    """The typed comparison date: read in the rule's own date format first (so a US
    column compares with US-typed dates), then any common layout, then 'today'."""
    s = str(val if val is not None else "").strip()
    if s.lower() == "today":
        return date.today()
    d = None
    if s and fmt and str(fmt).strip().lower() not in ("", "auto"):
        d = pl.select(F.parse_date(pl.lit(s), fmt)).item()
    if d is None and s:
        d = pl.select(F.parse_date(pl.lit(s))).item()
    if d is None:
        raise ValueError(f"Condition “{col} {_OP_LABEL.get(op, op)}” needs a date like 31/07/2026 — got “{val}”")
    return d


def build_filter(rule: dict, columns: list[str] | None = None) -> pl.Expr | None:
    """One condition -> a strictly boolean expression, never null.

    Folding nulls to False here is what makes NOT on a group a clean complement:
    NOT (AMOUNT > 100) keeps the blank amounts instead of silently losing them."""
    col, op, val = rule.get("column"), rule.get("op", "not_empty"), rule.get("value", "")
    cs = bool(rule.get("case_sensitive", False))
    if op == "formula":
        text = str(val or "").strip()
        if not text:
            return None
        try:
            return F.bool_expr(text, columns or [])
        except F.FormulaError as exc:
            raise ValueError(f"Filter formula: {exc}") from None
    if not col:
        return None

    c = pl.col(col)
    txt = c.fill_null("")
    cmp = txt if cs else txt.str.to_lowercase()
    vs_col = rule.get("against") == "column" and op in COLUMN_COMPARE_OPS and bool(val)
    if vs_col:
        o = pl.col(str(val)).fill_null("")
        other = o if cs else o.str.to_lowercase()
    else:
        other = pl.lit(str(val) if cs else str(val).lower())

    if op == "not_empty":
        e = txt.str.strip_chars() != ""
    elif op == "is_empty":
        e = txt.str.strip_chars() == ""
    elif op == "equals":
        e = cmp == other
    elif op == "not_equals":
        e = cmp != other
    elif op in ("contains", "not_contains"):
        e = cmp.str.contains(other, literal=True)
        e = ~e if op == "not_contains" else e
    elif op in ("starts_with", "not_starts_with"):
        e = cmp.str.starts_with(other)
        e = ~e if op == "not_starts_with" else e
    elif op in ("ends_with", "not_ends_with"):
        e = cmp.str.ends_with(other)
        e = ~e if op == "not_ends_with" else e
    elif op in ("in_list", "not_in_list"):
        items = _split_list(val) if cs else [x.lower() for x in _split_list(val)]
        e = cmp.is_in(items)
        e = ~e if op == "not_in_list" else e
    elif op in ("regex", "not_regex"):
        e = txt.str.contains(str(val) if cs else f"(?i){val}")
        e = ~e if op == "not_regex" else e
    elif op in ("len_eq", "len_gt", "len_lt"):
        n = int(_as_number(val, col, op))
        ln = txt.str.len_chars()
        e = ln == n if op == "len_eq" else ln > n if op == "len_gt" else ln < n
    elif op in ("is_number", "not_number"):
        filled = txt.str.strip_chars() != ""
        isnum = _num(col).is_not_null()
        e = filled & isnum if op == "is_number" else filled & ~isnum
    elif op in ("is_date", "not_date"):
        filled = txt.str.strip_chars() != ""
        ok = F.parse_date(c, rule.get("date_format")).is_not_null()
        e = filled & ok if op == "is_date" else filled & ~ok
    elif op.startswith("date_"):
        fmt = rule.get("date_format")
        d = F.parse_date(c, fmt)
        if op == "date_between":
            lo, hi = _as_date(val, col, op, fmt), _as_date(rule.get("value2") or val, col, op, fmt)
            e = d.is_between(min(lo, hi), max(lo, hi))
        else:
            ref = F.parse_date(pl.col(str(val)), fmt) if vs_col else pl.lit(_as_date(val, col, op, fmt))
            e = d == ref if op == "date_on" else d < ref if op == "date_before" else d > ref
    elif op in ("is_duplicate", "is_unique"):
        key = txt.str.strip_chars() if cs else txt.str.strip_chars().str.to_lowercase()
        n = pl.len().over(key)
        e = (key != "") & (n > 1 if op == "is_duplicate" else n == 1)
    else:
        n = _num(col)
        ref = _num(str(val)) if vs_col else None
        if op in ("gt", "gte", "lt", "lte"):
            r = ref if vs_col else _as_number(val, col, op)
            e = n > r if op == "gt" else n >= r if op == "gte" else n < r if op == "lt" else n <= r
        elif op in ("between", "not_between"):
            lo = _as_number(val, col, op)
            v2 = rule.get("value2")
            hi = _as_number(v2, col, op) if str(v2 or "").strip() else lo
            e = n.is_between(min(lo, hi), max(lo, hi))
            e = (~e & n.is_not_null()) if op == "not_between" else e
        else:
            raise ValueError(f"Unknown filter op: {op}")
    return e.fill_null(False)


def normalize_filters(spec: dict | None) -> dict:
    """Accept the v1 flat shape {mode, rules} and the v2 tree; always return a tree.
    Old saved setups keep working."""
    if not spec:
        return {"type": "group", "mode": "and", "negate": False, "enabled": True, "children": []}
    if spec.get("type") == "rule":
        return {"type": "group", "mode": "and", "negate": False, "enabled": True,
                "children": [spec]}
    kids = spec.get("children")
    if kids is None:
        kids = spec.get("rules") or []
    node = {"type": "group", "mode": (spec.get("mode") or "and").lower(),
            "negate": bool(spec.get("negate")), "enabled": spec.get("enabled", True) is not False,
            "children": []}
    for k in kids:
        k = k or {}
        if k.get("type") == "group" or "children" in k or "rules" in k:
            node["children"].append(normalize_filters(k))
        else:
            node["children"].append({**k, "type": "rule"})
    return node


def build_filter_tree(node: dict | None, columns: list[str] | None = None) -> pl.Expr | None:
    """Disabled nodes and empty groups drop out rather than matching nothing."""
    if not node or node.get("enabled") is False:
        return None
    if node.get("type") == "rule":
        return build_filter(node, columns)
    parts = [e for e in (build_filter_tree(k, columns) for k in node.get("children") or []) if e is not None]
    if not parts:
        return None
    if len(parts) == 1:
        e = parts[0]
    else:
        e = pl.all_horizontal(parts) if node.get("mode", "and") != "or" else pl.any_horizontal(parts)
    return ~e if node.get("negate") else e


def filter_columns(spec: dict | None, available: list[str] | None = None) -> set[str]:
    """Columns the live part of the tree reads — disabled branches don't count."""
    out: set[str] = set()

    def walk(n: dict) -> None:
        if not n or n.get("enabled") is False:
            return
        if n.get("type") == "rule":
            if n.get("op") == "formula":
                out.update(F.referenced(str(n.get("value") or ""), available or []))
                return
            if n.get("column"):
                out.add(n["column"])
            if n.get("against") == "column" and n.get("op") in COLUMN_COMPARE_OPS and n.get("value"):
                out.add(str(n["value"]))
            return
        for k in n.get("children") or []:
            walk(k)

    walk(normalize_filters(spec))
    return out


_SYM = {"equals": "=", "not_equals": "≠", "gt": ">", "gte": "≥", "lt": "<", "lte": "≤"}


def describe_filters(spec: dict | None) -> str:
    """Plain rendering for the CLI and logs:  A AND (B OR NOT (C AND D))"""
    def rule(r: dict) -> str:
        op, col, v = r.get("op"), r.get("column", "?"), r.get("value", "")
        label = _OP_LABEL.get(op, op)
        if op == "formula":
            return f"formula[{v}]"
        if op in _NOVALUE:
            return f"{col} {label}"
        other = f"[{v}]" if r.get("against") == "column" and op in COLUMN_COMPARE_OPS else None
        if op in _SYM:
            return f"{col} {_SYM[op]} {other or v}"
        if op in ("between", "not_between", "date_between"):
            return f"{col} {label} {v} and {r.get('value2') or v}"
        if other or op.startswith("date_"):
            return f"{col} {label} {other or v}"
        return f'{col} {label} "{v}"'

    def walk(n: dict, depth: int) -> str:
        if not n or n.get("enabled") is False:
            return ""
        if n.get("type") == "rule":
            return rule(n)
        parts = [p for p in (walk(k, depth + 1) for k in n.get("children") or []) if p]
        if not parts:
            return ""
        s = f" {'OR' if n.get('mode') == 'or' else 'AND'} ".join(parts)
        if n.get("negate"):
            return f"NOT ({s})"
        return f"({s})" if depth and len(parts) > 1 else s

    return walk(normalize_filters(spec), 0) or "(no conditions — every row passes)"


def apply_filters(lf: pl.LazyFrame, spec: dict) -> pl.LazyFrame:
    e = build_filter_tree(normalize_filters(spec), lf.collect_schema().names())
    return lf if e is None else lf.filter(e)


# --------------------------------------------------------------------------
# computed / additional columns
# --------------------------------------------------------------------------

ADD_KINDS = [   # id, label, group in the picker
    ("formula", "Formula (Excel-style)", "Formula"),
    ("constant", "Fixed text", "Basic"), ("copy", "Copy of a column", "Basic"),
    ("filename", "Source file name", "Source"), ("filestem", "Source file name (no extension)", "Source"),
    ("filepath", "Source full path", "Source"), ("sheet", "Source sheet name", "Source"),
    ("folder", "Source folder name", "Source"), ("today", "Run date", "Source"),
    ("rownum", "Row number", "Source"),
    ("concat", "Join columns", "Text"), ("substring", "Substring of a column", "Text"),
    ("split", "Part of a column, cut at a separator", "Text"),
    ("extract", "Extract with a pattern (regex)", "Text"), ("pad", "Pad / fix width", "Text"),
    ("replace", "Find and replace", "Text"), ("case", "Upper / lower / title", "Text"),
    ("coalesce", "First non-blank of several columns", "Text"),
    ("lookup", "Look up in a table you paste", "Lookup"),
    ("number", "Clean to number", "Numbers & dates"), ("date", "Reformat date", "Numbers & dates"),
    ("dupcount", "How many rows share this value", "Duplicates"),
    ("occurrence", "Occurrence of this value (1, 2, 3…)", "Duplicates"),
    ("sql", "SQL expression (older setups)", "Formula"),
]


def parse_mapping(text: str) -> dict[str, str]:
    """Two columns pasted from Excel (tab), or key=value / key,value per line."""
    out: dict[str, str] = {}
    for line in str(text or "").splitlines():
        if not line.strip():
            continue
        for sep in ("\t", "=", ",", ";", "|"):
            if sep in line:
                k, v = line.split(sep, 1)
                out[k.strip()] = v.strip()
                break
    return out


def add_computed(lf: pl.LazyFrame, specs: list[dict], ctx: dict) -> pl.LazyFrame:
    for spec in specs or []:
        if spec.get("enabled") is False:
            continue
        name = (spec.get("name") or "").strip()
        kind = spec.get("kind") or "constant"
        if not name:
            continue
        src = spec.get("source") or ""
        val = spec.get("value", "")

        if kind == "constant":
            e = pl.lit(str(val))
        elif kind == "filename":
            e = pl.lit(ctx.get("filename", ""))
        elif kind == "filestem":
            e = pl.lit(ctx.get("filestem", ""))
        elif kind == "filepath":
            e = pl.lit(ctx.get("filepath", ""))
        elif kind == "sheet":
            e = pl.lit(ctx.get("sheet", "") or "")
        elif kind == "folder":
            e = pl.lit(ctx.get("folder", ""))
        elif kind == "today":
            e = pl.lit(datetime.now().strftime(str(val) or "%Y-%m-%d"))
        elif kind == "rownum":
            lf = lf.with_row_index("__rn__", offset=int(spec.get("start") or 1))
            e = pl.col("__rn__").cast(pl.String)
        elif kind == "concat":
            cols = spec.get("sources") or ([src] if src else [])
            sep = str(spec.get("sep", ""))
            if not cols:
                continue
            e = pl.concat_str([pl.col(c).fill_null("") for c in cols], separator=sep)
        elif kind == "substring":
            start = max(0, int(spec.get("start") or 1) - 1)
            length = spec.get("length")
            e = pl.col(src).fill_null("").str.slice(
                start, int(length) if str(length).strip() else None
            )
        elif kind == "pad":
            width = int(spec.get("length") or 0)
            ch = (str(spec.get("pad_char") or "0"))[:1]
            base = pl.col(src).fill_null("")
            e = base.str.pad_start(width, ch) if spec.get("side", "left") == "left" \
                else base.str.pad_end(width, ch)
        elif kind == "replace":
            find, repl = str(spec.get("find", "")), str(spec.get("value", ""))
            lit = not bool(spec.get("regex"))
            e = pl.col(src).fill_null("").str.replace_all(find, repl, literal=lit)
        elif kind == "case":
            base = pl.col(src).fill_null("")
            mode = spec.get("mode", "upper")
            e = base.str.to_uppercase() if mode == "upper" else (
                base.str.to_lowercase() if mode == "lower" else base.str.to_titlecase()
            )
        elif kind == "number":
            dp = spec.get("decimals")
            n = _num(src)
            e = n.round(int(dp)).cast(pl.String) if str(dp).strip() else n.cast(pl.String)
        elif kind == "date":
            in_fmt = str(spec.get("find") or "%d/%m/%Y")
            out_fmt = str(spec.get("value") or "%Y-%m-%d")
            e = (
                pl.col(src).fill_null("")
                .str.to_date(in_fmt, strict=False)
                .dt.strftime(out_fmt)
            )
        elif kind == "formula":
            try:
                e = F.text_expr(str(val), lf.collect_schema().names(), ctx)
            except F.FormulaError as exc:
                raise ValueError(f"Column “{name}”: {exc}") from None
        elif kind == "copy":
            e = pl.col(src)
        elif kind == "split":
            part = int(spec.get("part") or 1)
            e = pl.col(src).fill_null("").str.split(str(spec.get("sep") or "-")).list.get(
                part - 1 if part > 0 else part, null_on_oob=True)
        elif kind == "extract":
            pat = str(spec.get("find") or "")
            grp = int(spec.get("group") or (1 if "(" in pat else 0))
            e = pl.col(src).str.extract(pat if grp else f"({pat})", grp or 1)
        elif kind == "coalesce":
            cols = [c for c in spec.get("sources") or [] if c]
            if not cols:
                continue
            e = pl.coalesce([pl.when(pl.col(c).fill_null("").str.strip_chars() != "").then(pl.col(c)) for c in cols])
        elif kind == "lookup":
            table = parse_mapping(spec.get("table") or "")
            fold = not spec.get("case_sensitive")
            keys = {(k.lower() if fold else k): v for k, v in table.items()}
            probe = pl.col(src).fill_null("").str.strip_chars()
            probe = probe.str.to_lowercase() if fold else probe
            mode = spec.get("default_mode") or "blank"
            fallback = (pl.col(src) if mode == "keep" else
                        pl.lit(str(spec.get("value") or "")) if mode == "text" else pl.lit(None, pl.String))
            e = probe.replace_strict(list(keys), list(keys.values()), default=fallback, return_dtype=pl.String) \
                if keys else fallback
        elif kind == "dupcount":
            e = pl.len().over(pl.col(src).fill_null(""))
        elif kind == "occurrence":
            e = pl.int_range(1, pl.len() + 1, dtype=pl.Int64).over(pl.col(src).fill_null(""))
        elif kind == "sql":
            lf, e, temps = _sql_expr(lf, str(val), spec.get("numeric", True))
        else:
            raise ValueError(f"Unknown column type: {kind}")

        lf = lf.with_columns(e.cast(pl.String).alias(name))
        if kind == "rownum":
            lf = lf.drop("__rn__")
        if kind == "sql" and temps:
            lf = lf.drop(temps)
    return lf


def _sql_expr(lf: pl.LazyFrame, text: str, numeric: bool):
    """Everything is text, so `AMOUNT * -1` would fail. Cast what the formula touches."""
    if not numeric:
        return lf, pl.sql_expr(text), []
    names = sorted(lf.collect_schema().names(), key=len, reverse=True)
    rewritten, temps = text, []
    for i, col in enumerate(names):
        pat = rf'"{re.escape(col)}"|(?<![\w."]){re.escape(col)}(?![\w."])'
        if not re.search(pat, rewritten):
            continue
        tok = f"__f{i}"
        rewritten = re.sub(pat, tok, rewritten)
        lf = lf.with_columns(_num(col).alias(tok))
        temps.append(tok)
    return lf, pl.sql_expr(rewritten), temps


# --------------------------------------------------------------------------
# pipeline
# --------------------------------------------------------------------------

def referenced_columns(job: dict, available: list[str]) -> set[str]:
    """Every column the job names: kept, filtered on, or fed into a computed column.
    Not intersected with the file — callers use the difference to spot gaps."""
    need: set[str] = set()
    for c in job.get("columns") or []:
        if c.get("include", True) and c.get("name"):
            need.add(c["name"])
    need |= filter_columns(job.get("filters"), available)
    made: list[str] = []          # added columns so far: a formula may use the ones above it
    for a in job.get("add_columns") or []:
        if a.get("enabled") is False:
            continue
        if a.get("source"):
            need.add(a["source"])
        need.update(a.get("sources") or [])
        if a.get("kind") == "formula":
            need |= F.referenced(str(a.get("value") or ""), available + made) - (set(made) - set(available))
        if a.get("kind") == "sql":
            text = str(a.get("value") or "")
            for col in available:
                if re.search(rf'"{re.escape(col)}"|(?<![\w."]){re.escape(col)}(?![\w."])', text):
                    need.add(col)
        name = str(a.get("name") or "").strip()
        if name:
            made.append(name)
    for c in job.get("find_scope") or []:
        need.add(c)
    return need


def needed_columns(job: dict, available: list[str]) -> set[str]:
    return referenced_columns(job, available) & set(available)


PREVIEW_SAMPLE = 2000


def _cached_sheet(p: Path, sheet: str | None) -> Path | None:
    d = cache_dir()
    if d is None or not _CACHE_ON:
        return None
    try:
        pq = d / f"{_sheet_key(p, _resolve_sheet(p, sheet))}.parquet"
    except Exception:  # noqa: BLE001
        return None
    return pq if pq.exists() else None


def _excel_fast_names(src: "Source") -> list[str] | None:
    """Column names from the streamed peek — no full parse. None when unsure."""
    r = src.resolved()
    pk = _peek_cached(r.path, r.encoding, r.sheet)
    cells = pk.get("cells") or []
    if not pk.get("fast") or not cells:
        return None
    width = max(len(x) for x in cells)
    if not r.has_header:
        return [f"col_{i + 1}" for i in range(width)]
    top = max(0, r.header_row - 1)
    if top >= len(cells):
        return None
    return dedupe(list(cells[top]) + [None] * (width - len(cells[top])))


def _excel_sample_lazy(src: "Source") -> pl.LazyFrame | None:
    """The first rows of an unread workbook, header promoted — preview without a full parse."""
    p = _norm(src.path)
    top = max(0, src.header_row - 1) if src.has_header else 0
    try:
        r = xlsxfast.read_rows(p, src.sheet, top + 1 + src.skip_after_header + src.sample_rows)
    except Exception:  # noqa: BLE001
        return None
    if not r["exact"] or not r["rows"]:
        return None
    width = max(len(x) for x in r["rows"])
    rows = [list(x) + [None] * (width - len(x)) for x in r["rows"]]
    if src.has_header:
        if top >= len(rows):
            return None
        names, data = dedupe(rows[top]), rows[top + 1 + src.skip_after_header:]
    else:
        names, data = [f"col_{i + 1}" for i in range(width)], rows[src.skip_after_header:]
    return pl.DataFrame({n: [x[i] for x in data] for i, n in enumerate(names)},
                        schema={n: pl.String for n in names}).lazy()


def _schema_names(src: Source) -> list[str]:
    p = _norm(src.path)
    if big_text(p) and cache_on():          # the labels and the widest row — no conversion just for names
        cached = cached_text(src.resolved(), scan=not src.sample_rows)
        if cached is not None:
            return scan_text_cache(cached).collect_schema().names()
        return _text_layout(src.resolved(), sample=bool(src.sample_rows))[1]
    if src.sample_rows and not is_excel(p) and not is_parquet(p) and p.stat().st_size > TEXT_SAMPLE_BYTES:
        return _text_layout(src.resolved(), sample=True)[1]
    if is_excel(p) and _cached_sheet(p, src.sheet) is None:
        names = _excel_fast_names(src)
        if names is not None:
            return names
    return load_lazy(src).collect_schema().names()


def _ctx_for(p: Path, sheet: str | None) -> dict:
    return {
        "filename": p.name,
        "filestem": p.stem,
        "filepath": str(p),
        "folder": p.parent.name,
        "sheet": sheet or "",
    }


def build_pipeline(src: Source, job: dict, for_preview: bool = False,
                   available: list[str] | None = None,
                   notes: list[str] | None = None, distinct: bool = True) -> pl.LazyFrame:
    """`distinct=False` leaves distinct rows to dedupe_files(), which works them out
    from row fingerprints instead of holding the whole file (a row limit keeps them
    here: the first N distinct rows)."""
    available = available if available is not None else _schema_names(src)
    need = needed_columns(job, available)
    lf = load_lazy(src, need or None)

    # A month where one extract lacks a column should not sink the whole batch.
    # Filter / formula inputs that are missing read as blank, and we say so.
    kept = {c.get("name") for c in job.get("columns") or [] if c.get("include", True)}
    gaps = sorted((referenced_columns(job, available) - set(available)) - kept)
    if gaps:
        if job.get("strict_columns"):
            raise ValueError(f"{Path(src.path).name} has no column {', '.join(gaps)}")
        lf = lf.with_columns([pl.lit(None, dtype=pl.String).alias(g) for g in gaps])
        if notes is not None:
            notes.append(f"No {', '.join(gaps)} — read as blank")

    lf = apply_filters(lf, job.get("filters") or {})
    lf = add_computed(lf, job.get("add_columns") or [],
                      _ctx_for(_norm(src.path), src.sheet))

    picks = [c for c in (job.get("columns") or []) if c.get("include", True)]
    if picks:
        exprs = []
        for c in picks:
            name = c.get("name")
            if name not in available:
                if job.get("strict_columns"):
                    raise ValueError(f"Column '{name}' not in {Path(src.path).name}")
                if notes is not None:
                    notes.append(f"No {name} — written blank")
                exprs.append(pl.lit(None, dtype=pl.String).alias(c.get("alias") or name))
                continue
            alias = (c.get("alias") or "").strip() or name
            exprs.append(pl.col(name).alias(alias))
        added = [a.get("name") for a in (job.get("add_columns") or [])
                 if a.get("enabled") is not False and (a.get("name") or "").strip()]
        exprs += [pl.col(n) for n in added]
        lf = lf.select(exprs)

    if job.get("distinct") and (distinct or job.get("limit")):
        lf = lf.unique(maintain_order=True)
    limit = job.get("limit")
    if limit and not for_preview:
        lf = lf.head(int(limit))
    return lf


def preview(job: dict, rows: int = 200, offset: int = 0) -> dict:
    """Run the whole pipeline against the first file only, capped; `offset` pages
    through it (Next / Prev) — only the rows up to the page are read."""
    files = job.get("files") or []
    if not files:
        return {"ok": False, "error": "Pick at least one file first."}
    src = Source.from_dict({**(job.get("source") or {}), "path": files[0]})
    t0 = time.time()
    notes: list[str] = []
    p0 = _norm(files[0])
    sampled = (p0.suffix.lower() in xlsxfast.FAST_EXT and _cached_sheet(p0, src.sheet) is None
               and bool(_peek_cached(str(p0), src.encoding, src.sheet).get("fast")))
    if sampled:
        src.sample_rows = PREVIEW_SAMPLE
    elif not offset and not is_excel(p0) and not is_parquet(p0):
        src.sample_rows = PREVIEW_SAMPLE       # the first page of a big text file: its first MB only
    try:
        raw_cols = _schema_names(src)
        lf = build_pipeline(src, job, for_preview=True, available=raw_cols, notes=notes)
        if batch_dupes(job):
            lf = across_files(lf, job)
            notes.append("Duplicates across files: the preview looks within this file only — "
                         "Run, Count and the dashboards on every file look across all of them")
        offset, rows = max(0, int(offset or 0)), max(1, int(rows))
        df = lf.slice(offset, rows + 1).collect()       # one more row says whether there is a next page
    except Exception as exc:
        return {"ok": False, "error": brief(exc)}
    more = df.height > rows
    df = df.head(rows)
    return {
        "ok": True,
        "notes": notes,
        "sampled": PREVIEW_SAMPLE if sampled else 0,
        "filter_text": describe_filters(job.get("filters")),
        "file": Path(src.path).name,
        "columns": df.columns,
        "all_columns": raw_cols,
        "rows": [["" if v is None else str(v) for v in r] for r in df.iter_rows()],
        "shown": df.height, "offset": offset, "more": more,
        "elapsed": round(time.time() - t0, 2),
    }


def _sequential(job: dict) -> bool:
    return (job.get("processing") or "sequential") != "parallel"


def _collect_many(lfs: list[pl.LazyFrame], sequential: bool = False) -> list[Any]:
    """Side by side in one polars call — or, for heavy batches, strictly one at a time
    so only one file's working set is ever in memory. Failures land on their own file."""
    if not lfs:
        return []
    if not sequential:
        try:
            return pl.collect_all(lfs, engine="streaming")
        except Exception:  # noqa: BLE001 — redo singly to pin the error on the right file
            pass
    out = []
    for lf in lfs:
        try:
            out.append(lf.collect(engine="streaming"))
        except Exception as exc:  # noqa: BLE001
            out.append(exc)
    return out


def count_rows(job: dict, on_progress=None) -> dict:
    """Exact matched-row count across every selected file."""
    t0 = time.time()
    files = job.get("files") or []
    prep = prepare(files, job.get("source"), on_progress, workers=1 if _sequential(job) else None)
    per_file, lfs, owners = [], [], []
    for f in files:
        name = Path(f).name
        if f in prep["errors"] or str(_norm(f)) in prep["errors"]:
            per_file.append({"file": name, "rows": 0,
                             "error": prep["errors"].get(str(_norm(f)), "Could not read")})
            continue
        src = Source.from_dict({**(job.get("source") or {}), "path": f})
        notes: list[str] = []
        try:
            lfs.append(build_pipeline(src, job, notes=notes).select(pl.len()))
            owners.append(len(per_file))
            per_file.append({"file": name, "rows": 0, "note": "; ".join(notes) or None})
        except Exception as exc:  # noqa: BLE001
            per_file.append({"file": name, "rows": 0, "error": brief(exc)})

    total = 0
    if (batch_dupes(job) or (job.get("distinct") and not job.get("limit"))) and lfs:
        # rows per file after distinct rows (per file) or duplicates (over every file
        # together) — from each row's fingerprint, never the rows themselves
        whole = [build_pipeline(Source.from_dict({**(job.get("source") or {}), "path": files[k]}), job, distinct=False)
                 for k, row in enumerate(per_file) if not row.get("error")]
        stage = _stage_dir()
        try:
            got = dedupe_files(whole, job, stage, write=False, separately=not batch_dupes(job))
            for j, i in enumerate(owners):
                per_file[i]["rows"] = got[j]
                total += per_file[i]["rows"]
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": brief(exc), "files": per_file}
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        return {"ok": True, "total": total, "files": per_file, "elapsed": round(time.time() - t0, 2),
                "note": "Counted after duplicates across files" if batch_dupes(job) else "Counted after distinct rows"}
    for i, res in zip(owners, _collect_many(lfs, _sequential(job))):
        if isinstance(res, Exception):
            per_file[i]["error"] = brief(res)
        else:
            per_file[i]["rows"] = int(res.item())
            total += per_file[i]["rows"]
    return {"ok": True, "total": total, "files": per_file,
            "elapsed": round(time.time() - t0, 2)}


# --------------------------------------------------------------------------
# writing
# --------------------------------------------------------------------------

def _write_delimited(df: pl.DataFrame, path: Path, out: dict) -> None:
    df.write_csv(
        path,
        separator=resolve_delim(out.get("delimiter", ",")),
        include_header=bool(out.get("header", True)),
        quote_style=out.get("quote_style", "necessary"),
        line_terminator=out.get("line_terminator", "\n"),
        null_value=out.get("null_value", ""),
    )


# --------------------------------------------------------------------------
# fast .xlsx — polars builds the sheet XML in Rust, Python only zips it
# --------------------------------------------------------------------------
# xlsxwriter costs ~5 µs of Python per cell whatever API you use (measured: per
# cell, per row and its private writer all land within 10% of each other). A sheet
# is just XML inside a zip, so the rows are generated as one vectorised string
# expression and streamed into the archive. Cells are inline strings with explicit
# r="B7" references — the same layout xlsxwriter emits, so Excel reads it natively.

_XML_BAD = "[\\x00-\\x08\\x0B\\x0C\\x0E-\\x1F\\uFFFE\\uFFFF]"
_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG = "http://schemas.openxmlformats.org/package/2006/relationships"


def _col_letter(i: int) -> str:
    s, i = "", i + 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _esc(s: str) -> str:
    s = re.sub(_XML_BAD, "", str(s))
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _cell_text(col: str, bad: bool = True, long: bool = True, esc: bool = True) -> pl.Expr:
    # strip illegal XML chars -> Excel's 32,767-char cell cap -> escape (in that
    # order, so the cap can never cut an entity in half). Each step is skipped for
    # columns shown not to need it — codes and amounts need none of them.
    e = pl.col(col).cast(pl.String)
    if bad:
        e = e.str.replace_all(_XML_BAD, "")
    if long:
        e = e.str.slice(0, 32767)
    if esc:
        e = (e.str.replace_all("&", "&amp;", literal=True)
              .str.replace_all("<", "&lt;", literal=True)
              .str.replace_all(">", "&gt;", literal=True))
    return e


def _rows_xml(df: pl.DataFrame, first_row: int, kinds: dict | None = None) -> pl.DataFrame:
    """One XML string per row. `kinds` turns chosen columns into real number / date
    cells; a value that won't parse falls back to a text cell, so nothing is lost."""
    rn = pl.int_range(first_row, first_row + pl.len(), dtype=pl.Int64).cast(pl.String)
    probes = []
    for c in df.columns:
        t = pl.col(c).cast(pl.String)
        probes += [t.str.contains(r"^\s|\s$").any().alias(f"{c}\x00edge"),
                   t.str.contains(_XML_BAD).any().alias(f"{c}\x00bad"),
                   t.str.contains(r"[&<>]").any().alias(f"{c}\x00esc"),
                   (t.str.len_chars().max() > 32767).alias(f"{c}\x00long")]
    flags = df.select(probes).row(0, named=True) if df.height else {}
    f = lambda c, k: bool(flags.get(f"{c}\x00{k}"))  # noqa: E731
    cells = []
    for i, c in enumerate(df.columns):
        L = _col_letter(i)
        text_cell = pl.when(pl.col(c).is_not_null()).then(pl.concat_str([
            pl.lit(f'<c r="{L}'), rn,
            pl.lit('" t="inlineStr"><is><t xml:space="preserve">' if f(c, "edge") else '" t="inlineStr"><is><t>'),
            _cell_text(c, bad=f(c, "bad"), long=f(c, "long"), esc=f(c, "esc")), pl.lit("</t></is></c>")]))
        k = (kinds or {}).get(c)
        if not k:
            cells.append(text_cell)
            continue
        kind, sid, din, with_time = k
        if kind == "number":
            v = F.clean_number(pl.col(c))
        elif with_time:
            v = F.to_serial(F.parse_datetime(pl.col(c), din), "datetime")
        else:
            v = F.to_serial(F.parse_date(pl.col(c), din), "date")
        num_cell = pl.concat_str([pl.lit(f'<c r="{L}'), rn, pl.lit(f'" s="{sid}"><v>'), v.cast(pl.String), pl.lit("</v></c>")])
        cells.append(pl.when(v.is_not_null() & v.is_finite()).then(num_cell).otherwise(text_cell))
    row = pl.concat_str([pl.lit('<row r="'), rn, pl.lit('">'), *cells, pl.lit("</row>")], ignore_nulls=True)
    return df.select(row.alias("x"))


def _col_widths(df: pl.DataFrame) -> list[float]:
    sample = df.head(2000)
    lens = sample.select([pl.col(c).cast(pl.String).str.len_chars().max().alias(c)
                          for c in sample.columns]).row(0) if sample.height else [0] * df.width
    return [min(60.0, max(8.0, max(len(str(c)), int(n or 0)) + 2.5))
            for c, n in zip(df.columns, lens)]


def _safe_sheet(name: str) -> str:
    name = re.sub(r"[\[\]:*?/\\\\]", "_", str(name or "Data")).strip("'") or "Data"
    return name[:31]


XLSX_CHUNK = 200_000
XLSX_CHUNK_CELLS = 1_200_000   # a chunk of a wide sheet has fewer rows: memory follows cells, not rows


def _xlsx_chunk(ncols: int) -> int:
    return max(10_000, min(XLSX_CHUNK, XLSX_CHUNK_CELLS // max(1, ncols)))
MAX_PARTS = 500


class Cancelled(Exception):
    pass


class OutputLocked(RuntimeError):
    pass


def _check_cancel(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _replace(tmp: Path, final: Path) -> None:
    try:
        os.replace(tmp, final)
    except PermissionError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise OutputLocked(f"{final.name} is open in another program (Excel?) — close it and run again") from None


def _xlsx_kinds(formats: dict, columns: list[str], codes: list[str]) -> dict:
    """Which columns get real number / date cells, and which style id each uses.
    `codes` is the workbook-wide format list and grows as sheets are scanned."""
    kinds = {}
    for c in columns:
        fm = (formats or {}).get(c) or {}
        t = fm.get("type") or "text"
        if t not in ("number", "date"):
            continue
        code = (fm.get("fmt") or ("General" if t == "number" else "dd/mm/yyyy")).strip()
        if code not in codes:
            codes.append(code)
        sid = 2 + codes.index(code)
        kinds[c] = ("number", sid, None, False) if t == "number" else \
            ("date", sid, fm.get("date_in"), F.has_time(F.to_strftime(code)))
    return kinds


def _styles_xml(codes: list[str], header_style: str) -> str:
    """xf 0 plain · xf 1 header · 2+i format i · 2+len+i format i in bold.
    codes[0] is always General, so 2+len(codes) is plain bold."""
    real = [c for c in codes if c != "General"]
    nf = (f'<numFmts count="{len(real)}">' + "".join(
        f'<numFmt numFmtId="{164 + i}" formatCode="{_esc(c)}"/>' for i, c in enumerate(real)) + "</numFmts>") if real else ""
    fid = {c: (164 + real.index(c) if c in real else 0) for c in codes}
    head = ('<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>'
            if header_style != "plain" else '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>')
    body = "".join(f'<xf numFmtId="{fid[c]}" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/>' for c in codes)
    bold = "".join(f'<xf numFmtId="{fid[c]}" fontId="1" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1"/>' for c in codes)
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="{_NS_MAIN}">{nf}'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/><family val="2"/></font></fonts>'
            '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
            '<fill><patternFill patternType="solid"><fgColor rgb="FFEDF2F1"/><bgColor indexed="64"/></patternFill></fill></fills>'
            '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>'
            '<border><left style="thin"><color auto="1"/></left><right style="thin"><color auto="1"/></right>'
            '<top style="thin"><color auto="1"/></top><bottom style="thin"><color auto="1"/></bottom><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            f'<cellXfs count="{2 + 2 * len(codes)}"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>{head}{body}{bold}</cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')


def _grid_rows_xml(grid: list[dict], fmts: list, codes: list[str], nbold: int) -> str:
    """Small hand-built sheets (pivots, dashboards): a cell is a number when the
    table says it is, so the workbook can be sorted, charted and re-pivoted."""
    BOLD = {"subtotal", "grand", "title"}
    out = []
    for r, row in enumerate(grid, start=1):
        kind = row.get("kind") or "data"
        cells = []
        for c, text in enumerate(row.get("cells") or []):
            ref = f"{_col_letter(c)}{r}"
            num = (row.get("nums") or [None] * (c + 1))[c] if c < len(row.get("nums") or []) else None
            if kind == "head":
                if text == "":
                    continue
                cells.append(f'<c r="{ref}" t="inlineStr" s="1"><is><t>{_esc(str(text))}</t></is></c>')
            elif isinstance(num, (int, float)) and num == num and abs(num) != float("inf"):
                code = (fmts[c] if c < len(fmts) and fmts[c] else "General")
                sid = 2 + codes.index(code) + (nbold if kind in BOLD else 0)
                cells.append(f'<c r="{ref}" s="{sid}"><v>{float(num):.10g}</v></c>')
            elif str(text) != "":
                sid = 2 + len(codes) if kind in BOLD else 0
                s_attr = f' s="{sid}"' if kind in BOLD else ""
                cells.append(f'<c r="{ref}" t="inlineStr"{s_attr}><is><t xml:space="preserve">{_esc(str(text))}</t></is></c>')
        out.append(f'<row r="{r}">' + "".join(cells) + "</row>")
    return "".join(out)


def _tab_sel(i: int) -> str:
    # kept out of the f-strings below: a backslash inside an f-string expression is a
    # SyntaxError before Python 3.12, and the build machine may well be on 3.10 / 3.11
    return 'tabSelected="1" ' if i == 0 else ""


class ParallelDeflate:
    """Stands in for zipfile's compressor: each block handed to compress() is deflated on
    a thread of its own (zlib lets go of the GIL) and comes back in order. Blocks end on a
    byte boundary (Z_SYNC_FLUSH), so together they are one ordinary deflate stream that any
    unzipper reads — how pigz does it. At most `threads` + 1 blocks wait at a time."""

    def __init__(self, level: int = 1, threads: int = 2):
        from concurrent.futures import ThreadPoolExecutor
        self.level, self.most = level, max(1, threads) + 1
        self.pool = ThreadPoolExecutor(max_workers=max(1, threads))
        self.jobs: list = []

    def _one(self, data: bytes) -> bytes:
        c = zlib.compressobj(self.level, zlib.DEFLATED, -15)
        return c.compress(data) + c.flush(zlib.Z_SYNC_FLUSH)

    def compress(self, data) -> bytes:
        self.jobs.append(self.pool.submit(self._one, bytes(data)))
        out = []
        while self.jobs and (len(self.jobs) > self.most or self.jobs[0].done()):
            out.append(self.jobs.pop(0).result())
        return b"".join(out)

    def flush(self) -> bytes:
        try:
            out = [j.result() for j in self.jobs]
        finally:
            self.jobs = []
            self.pool.shutdown(wait=True)
        return b"".join(out) + zlib.compressobj(self.level, zlib.DEFLATED, -15).flush()


XLSX_THREADS = max(1, min(4, os.cpu_count() or 1))     # threads that compress a workbook


def write_xlsx_book(path: Path, sheets: list[dict], out: dict, cancel=None, progress=None) -> Path:
    """Stream one workbook. Each sheet is read from its LazyFrame XLSX_CHUNK rows at a
    time, so a 1M-row sheet never sits in memory whole. sheets: [{name, lf, rows}]."""
    import zipfile

    header = bool(out.get("header", True))
    codes: list[str] = ["General"]
    plan = []
    for sh in sheets:
        if sh.get("grid") is not None:
            for c in sh.get("fmts") or []:
                if c and c not in codes:
                    codes.append(c)
            plan.append(None)
        else:
            plan.append(_xlsx_kinds(sh.get("formats") or out.get("formats") or {},
                                    sh["lf"].collect_schema().names(), codes))
    tmp = path.with_name(path.name + ".part")
    scratch: list[Path] = []
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            z.writestr("[Content_Types].xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                + "".join(f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                          for i in range(len(sheets))) + "</Types>")
            z.writestr("_rels/.rels",
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="{_NS_PKG}">'
                f'<Relationship Id="rId1" Type="{_NS_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
            z.writestr("xl/_rels/workbook.xml.rels",
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="{_NS_PKG}">'
                + "".join(f'<Relationship Id="rId{i + 1}" Type="{_NS_REL}/worksheet" Target="worksheets/sheet{i + 1}.xml"/>'
                          for i in range(len(sheets)))
                + f'<Relationship Id="rId{len(sheets) + 1}" Type="{_NS_REL}/styles" Target="styles.xml"/></Relationships>')
            z.writestr("xl/styles.xml", _styles_xml(codes, out.get("header_style") or "bold"))
            defined = []
            for i, sh in enumerate(sheets):
                if sh.get("grid") is not None:          # a pivot or dashboard sheet
                    grid = sh["grid"]
                    width = max((len(g.get("cells") or []) for g in grid), default=1)
                    body = _grid_rows_xml(grid, sh.get("fmts") or [], codes, len(codes))
                    widths = sh.get("widths") or [max(10, min(42, max((len(str((g.get("cells") or [""])[c]))
                                                 for g in grid if c < len(g.get("cells") or [])), default=8) + 2))
                                                 for c in range(width)]
                    z.writestr(f"xl/worksheets/sheet{i + 1}.xml",
                        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
                        f'<dimension ref="A1:{_col_letter(max(0, width - 1))}{max(1, len(grid))}"/>'
                        f'<sheetViews><sheetView {_tab_sel(i)}workbookViewId="0"/></sheetViews>'
                        '<sheetFormatPr defaultRowHeight="15"/><cols>'
                        + "".join(f'<col min="{j + 1}" max="{j + 1}" width="{w:.1f}" customWidth="1"/>'
                                  for j, w in enumerate(widths)) + "</cols><sheetData>" + body +
                        '</sheetData><pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/></worksheet>')
                    continue
                kinds = plan[i] or {}
                frozen_hdr = header and out.get("autofilter", True)
                lf, total = sh["lf"], int(sh["rows"])
                cols = lf.collect_schema().names()
                step = _xlsx_chunk(len(cols))
                chunk = lf.head(min(total, step)).collect() if total else pl.DataFrame(schema={c: pl.String for c in cols})
                widths = _col_widths(chunk) if cols else []
                last_col = _col_letter(max(0, len(cols) - 1))
                ref = f"A1:{last_col}{max(1, total + (1 if header else 0))}"
                if frozen_hdr and cols:
                    defined.append(f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i}" hidden="1">'
                                   f"'{_esc(sh['name']).replace(chr(39), chr(39) * 2)}'!$A$1:${last_col}${max(1, total + 1)}</definedName>")
                pane = ('<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                        '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/>') if frozen_hdr else ""
                head = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
                        f'<dimension ref="{ref}"/><sheetViews><sheetView {_tab_sel(i)}workbookViewId="0">{pane}</sheetView></sheetViews>'
                        '<sheetFormatPr defaultRowHeight="15"/>'
                        + ("<cols>" + "".join(f'<col min="{j + 1}" max="{j + 1}" width="{w:.1f}" customWidth="1"/>'
                                              for j, w in enumerate(widths)) + "</cols>" if widths else "") + "<sheetData>")
                if header:
                    head += '<row r="1">' + "".join(f'<c r="{_col_letter(j)}1" t="inlineStr" s="1"><is><t>{_esc(c)}</t></is></c>'
                                                    for j, c in enumerate(cols)) + "</row>"
                tail = ("</sheetData>" + (f'<autoFilter ref="{ref}"/>' if frozen_hdr and cols else "")
                        + '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/></worksheet>')
                with z.open(f"xl/worksheets/sheet{i + 1}.xml", "w", force_zip64=True) as w:
                    if XLSX_THREADS > 1 and total * max(1, len(cols)) > 200_000 and hasattr(w, "_compressor"):
                        w._compressor = ParallelDeflate(1, XLSX_THREADS)
                    w.write(head.encode("utf-8"))
                    off = 0
                    while chunk.height:
                        _check_cancel(cancel)
                        rows_file = tmp.with_name(f"{tmp.name}.r{i}")
                        scratch.append(rows_file)
                        _rows_xml(chunk, (2 if header else 1) + off, kinds).write_csv(
                            rows_file, include_header=False, quote_style="never", line_terminator="\n")
                        with open(rows_file, "rb") as r:
                            while block := r.read(1 << 22):
                                w.write(block)
                        rows_file.unlink()
                        off += chunk.height
                        if progress:
                            progress(off, total, sh["name"])
                        if off >= total:
                            break
                        chunk = lf.slice(off, step).collect()
                    w.write(tail.encode("utf-8"))
            z.writestr("xl/workbook.xml",
                f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
                '<bookViews><workbookView/></bookViews><sheets>'
                + "".join(f'<sheet name="{_esc(sh["name"])}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, sh in enumerate(sheets))
                + "</sheets>" + (f"<definedNames>{''.join(defined)}</definedNames>" if defined else "") + "</workbook>")
        _replace(tmp, path)
    finally:
        for f in [tmp, *scratch]:
            try:
                f.unlink()
            except OSError:
                pass
    return path


def _write_xlsx_fast(df: pl.DataFrame, path: Path, out: dict) -> list[Path]:
    chunk = min(int(out.get("max_rows_per_sheet") or XLSX_MAX_ROWS), XLSX_MAX_ROWS)
    parts = max(1, -(-df.height // chunk)) if df.height else 1
    base = _safe_sheet(out.get("sheet_name") or "Data")
    sheets = [{"name": base if parts == 1 else _safe_sheet(f"{base[:27]}_{i + 1}"),
               "lf": df.slice(i * chunk, chunk).lazy(), "rows": min(chunk, max(0, df.height - i * chunk))}
              for i in range(parts)]
    write_xlsx_book(path, sheets, out)
    return [path]


def _write_xlsx(df: pl.DataFrame, path: Path, out: dict) -> list[Path]:
    if (out.get("xlsx_engine") or os.environ.get("COLSIFT_XLSX") or "fast") == "fast":
        try:
            return _write_xlsx_fast(df, path, out)
        except Exception:  # noqa: BLE001 — never lose an export over the fast path
            traceback.print_exc()
    return _write_xlsx_classic(df, path, out)


def _write_xlsx_classic(df: pl.DataFrame, path: Path, out: dict) -> list[Path]:
    written: list[Path] = []
    chunk = int(out.get("max_rows_per_sheet") or XLSX_MAX_ROWS)
    chunk = min(chunk, XLSX_MAX_ROWS)
    parts = max(1, -(-df.height // chunk)) if df.height else 1
    sheet_base = out.get("sheet_name") or "Data"

    try:
        import xlsxwriter  # noqa: F401
        engine_ok = True
    except ImportError:
        engine_ok = False

    if engine_ok:
        import xlsxwriter

        wb = xlsxwriter.Workbook(str(path), {"constant_memory": True})
        hdr = wb.add_format({"bold": True, "bg_color": "#EDF2F1", "border": 1})
        for i in range(parts):
            part = df.slice(i * chunk, chunk)
            ws = wb.add_worksheet(sheet_base if parts == 1 else f"{sheet_base}_{i + 1}")
            if out.get("header", True):
                for c, name in enumerate(part.columns):
                    ws.write_string(0, c, name, hdr)
                ws.freeze_panes(1, 0)
                if out.get("autofilter", True) and part.width:
                    ws.autofilter(0, 0, max(1, part.height), part.width - 1)
            for c, name in enumerate(part.columns):
                ws.set_column(c, c, min(48, max(10, len(str(name)) + 4)))
            off = 1 if out.get("header", True) else 0
            for r, row in enumerate(part.iter_rows()):
                for c, v in enumerate(row):
                    ws.write_string(r + off, c, "" if v is None else str(v))
        wb.close()
    else:
        from openpyxl import Workbook

        wb = Workbook(write_only=True)
        for i in range(parts):
            part = df.slice(i * chunk, chunk)
            ws = wb.create_sheet(sheet_base if parts == 1 else f"{sheet_base}_{i + 1}")
            if out.get("header", True):
                ws.append(list(part.columns))
            for row in part.iter_rows():
                ws.append(["" if v is None else str(v) for v in row])
        wb.save(str(path))
    written.append(path)
    return written


def _out_path(out: dict, stem: str, fmt: str) -> Path:
    folder = _norm(out.get("folder") or ".")
    folder.mkdir(parents=True, exist_ok=True)
    ext = {"csv": ".csv", "txt": ".txt", "xlsx": ".xlsx", "parquet": ".parquet"}[fmt]
    name = stem
    if out.get("timestamp"):
        name = f"{name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    path = folder / f"{name}{ext}"
    if not out.get("overwrite", True):
        i = 1
        while path.exists():
            path = folder / f"{name} ({i}){ext}"
            i += 1
    return path


def count_lines(path: Path) -> int:
    """Newlines in a file, read in 4 MB blocks — cheap enough to run after a sink."""
    n, tail = 0, b"\n"
    with open(path, "rb") as fh:
        while block := fh.read(1 << 22):
            n += block.count(b"\n")
            tail = block[-1:]
    if tail not in (b"\n", b""):
        n += 1
    return n


def sink_delimited(lf: pl.LazyFrame, out: dict, stem: str) -> str:
    """Stream straight to disk — the frame never has to fit in memory."""
    path = _out_path(out, stem, (out.get("format") or "csv").lower())
    lf.sink_csv(
        path,
        separator=resolve_delim(out.get("delimiter", ",")),
        include_header=bool(out.get("header", True)),
        quote_style=out.get("quote_style", "necessary"),
        line_terminator=out.get("line_terminator", "\n"),
        null_value=out.get("null_value", ""),
        maintain_order=True,
    )
    return str(path)


def _sink_kwargs(out: dict) -> dict:
    return dict(
        separator=resolve_delim(out.get("delimiter", ",")),
        include_header=bool(out.get("header", True)),
        quote_style=out.get("quote_style", "necessary"),
        line_terminator=out.get("line_terminator", "\n"),
        null_value=out.get("null_value", ""),
        maintain_order=True,
    )


def _run_sinks(sinks, out, per_file, written, errors) -> None:
    kw = _sink_kwargs(out)
    try:
        pl.collect_all([lf.sink_csv(path, lazy=True, **kw) for _, path, lf in sinks],
                       engine="streaming")
        failed = set()
    except Exception:  # noqa: BLE001 — isolate the bad file, keep the good ones
        failed = set()
        for i, path, lf in sinks:
            try:
                lf.sink_csv(path, **kw)
            except Exception as exc:  # noqa: BLE001
                failed.add(i)
                per_file[i].update(rows=0, error=brief(exc))
                errors.append(f"{per_file[i]['file']} — {brief(exc)}")
    hdr = 1 if out.get("header", True) else 0
    for i, path, _ in sinks:
        if i in failed:
            continue
        per_file[i]["rows"] = max(0, count_lines(path) - hdr)
        written.append(str(path))


def sink_and_count(lf: pl.LazyFrame, out: dict, stem: str) -> tuple[str, int]:
    path = sink_delimited(lf, out, stem)
    rows = max(0, count_lines(Path(path)) - (1 if out.get("header", True) else 0))
    return path, rows


def write_output(df: pl.DataFrame, out: dict, stem: str) -> list[str]:
    fmt = (out.get("format") or "csv").lower()
    path = _out_path(out, stem, fmt)

    if fmt == "xlsx":
        if df.height > XLSX_MAX_ROWS and not out.get("max_rows_per_sheet"):
            out = {**out, "max_rows_per_sheet": XLSX_MAX_ROWS}
        return [str(p) for p in _write_xlsx(df, path, out)]

    _write_delimited(df, path, out)
    return [str(path)]


# ---- output formats for text outputs ---------------------------------------

def text_formatters(formats: dict, columns: list[str], decimal_comma: bool = False) -> list[pl.Expr]:
    """CSV/TXT: typed columns rendered through their format; values that don't parse
    pass through untouched, so a stray "N/A" in an amount column is never lost."""
    out = []
    for c in columns:
        fm = (formats or {}).get(c) or {}
        t = fm.get("type") or "text"
        if t == "number":
            txt = F.fmt_number(F.clean_number(pl.col(c)), fm.get("fmt") or "General")
            if decimal_comma:
                txt = (txt.str.replace_all(",", "\x00", literal=True).str.replace_all(".", ",", literal=True)
                       .str.replace_all("\x00", ".", literal=True))
        elif t == "date":
            code = F.to_strftime(fm.get("fmt") or "dd/mm/yyyy")
            d = F.parse_datetime(pl.col(c), fm.get("date_in")) if F.has_time(code) else F.parse_date(pl.col(c), fm.get("date_in"))
            txt = d.dt.strftime(code)
        else:
            continue
        out.append(pl.coalesce([txt, pl.col(c)]).alias(c))
    return out


def format_warnings(lf: pl.LazyFrame, formats: dict, prefix: str = "") -> list[str]:
    cols = lf.collect_schema().names()
    probes, kinds = [], {}
    for c in cols:
        fm = (formats or {}).get(c) or {}
        t = fm.get("type") or "text"
        if t not in ("number", "date"):
            continue
        bad = F.clean_number(pl.col(c)).is_null() if t == "number" else F.parse_date(pl.col(c), fm.get("date_in")).is_null()
        probes.append((pl.col(c).is_not_null() & (pl.col(c).str.strip_chars() != "") & bad).sum().alias(c))
        kinds[c] = "numbers" if t == "number" else "dates"
    if not probes:
        return []
    row = lf.select(probes).collect().row(0, named=True)
    return [f"{prefix}{c}: {n:,} value{'s' if n != 1 else ''} weren't {kinds[c]} — written as text"
            for c, n in row.items() if n]


def _write_csv_part(lf: pl.LazyFrame, path: Path, out: dict) -> None:
    fx = text_formatters(out.get("formats") or {}, lf.collect_schema().names(), bool(out.get("decimal_comma")))
    if fx:
        lf = lf.with_columns(fx)
    enc = (out.get("encoding") or "utf-8").lower()
    tmp = path.with_name(path.name + ".part")
    try:
        lf.sink_csv(tmp, include_bom=enc == "utf-8-sig", check_extension=False, **_sink_kwargs(out))
        if enc not in ("utf-8", "utf-8-sig"):
            enc_tmp = path.with_name(path.name + ".enc")
            with open(tmp, "r", encoding="utf-8", newline="") as src, \
                    open(enc_tmp, "w", encoding=enc, errors="replace", newline="") as dst:
                while block := src.read(1 << 20):
                    dst.write(block)
            tmp.unlink()
            tmp = enc_tmp
        _replace(tmp, path)
    finally:
        for f in (path.with_name(path.name + ".part"), path.with_name(path.name + ".enc")):
            try:
                f.unlink()
            except OSError:
                pass


# ---- splitting big outputs ---------------------------------------------------

def _safe_name(s: str, limit: int = 80) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(s)).strip().strip(".")
    return (s or "blank")[:limit]


def _unique(name: str, used: set[str], limit: int | None = None) -> str:
    cand, i = name, 2
    while cand.lower() in used:
        suffix = f" ({i})"
        cand = (name[:limit - len(suffix)] if limit else name) + suffix
        i += 1
    used.add(cand.lower())
    return cand


def plan_parts(lf: pl.LazyFrame, total: int, out: dict, fmt: str) -> tuple[list[dict], str]:
    """Cut the output into parts: by a column's values, every N rows, and always at
    Excel's 1,048,575-row limit for .xlsx. Returns the parts and 'sheets' or 'files'."""
    split = out.get("split") or {}
    by = split.get("by") or "none"
    into = (split.get("into") or "sheets") if fmt == "xlsx" else "files"
    limit = int(split.get("rows") or 0) if by == "rows" else 0
    if fmt == "xlsx":
        limit = min(limit or XLSX_MAX_ROWS, XLSX_MAX_ROWS)
    groups: list[tuple[str, pl.LazyFrame, int]] = []
    if by == "value" and split.get("column"):
        col = split["column"]
        if col not in lf.collect_schema().names():
            raise ValueError(f"Split column “{col}” isn't in the output — keep it (or add it) first")
        counts = lf.group_by(col, maintain_order=True).agg(pl.len().alias("__n")).collect()
        if counts.height > MAX_PARTS:
            raise ValueError(f"“{col}” has {counts.height:,} different values — over {MAX_PARTS} parts. "
                             "Split by a column with fewer values.")
        for v, n in counts.iter_rows():
            label = "(blank)" if v is None or not str(v).strip() else str(v).strip()
            groups.append((label, lf.filter(pl.col(col).is_null() if v is None else pl.col(col) == v), int(n)))
    else:
        groups.append(("", lf, int(total)))
    parts = []
    for label, sub, n in groups:
        k = -(-n // limit) if limit and n > limit else 1
        for j in range(k):
            parts.append({"label": label, "idx": j + 1, "of": k,
                          "lf": sub.slice(j * limit, limit) if k > 1 else sub,
                          "rows": min(limit, n - j * limit) if k > 1 else n})
    if len(parts) > MAX_PARTS:
        raise ValueError(f"That would make {len(parts):,} parts — over the {MAX_PARTS} limit. Raise the rows per part.")
    return parts, into


def write_parts(lf: pl.LazyFrame, total: int, out: dict, stem: str, fmt: str,
                cancel=None, progress=None, extra: list[dict] | None = None) -> list[str]:
    """`extra` holds analysis / summary grids. They ride along in the workbook when
    the data lands in exactly one workbook; otherwise they get their own file."""
    parts, into = plan_parts(lf, total, out, fmt)
    base = _safe_sheet(out.get("sheet_name") or "Data")
    written: list[str] = []
    extra = list(extra or [])
    if extra:
        used = {_safe_sheet(base).lower()}
        for e in extra:
            e["name"] = A.sheet_name(e["name"], used)
    one_book = fmt == "xlsx" and (into == "sheets" or len(parts) == 1)
    if extra and not one_book:
        if fmt in ("xlsx", "parquet"):              # summaries are for people: a workbook
            path = _out_path(out, f"{stem}_analysis", "xlsx")
            write_xlsx_book(path, extra, out, cancel)
            written.append(str(path))
        else:
            for e in extra:
                pth = _out_path(out, f"{stem}_{_safe_name(e['name'], 60)}", fmt)
                _write_grid_csv(e["grid"], pth, out)
                written.append(str(pth))
        extra = []
    if fmt == "xlsx" and into == "sheets":
        used: set[str] = set()
        sheets = []
        for pt in parts:
            nm = pt["label"] or base
            if pt["of"] > 1:
                nm = f"{nm[:25]}_{pt['idx']}"
            sheets.append({"name": _unique(_safe_sheet(nm), used, 31), "lf": pt["lf"], "rows": pt["rows"]})
        path = _out_path(out, stem, "xlsx")
        write_xlsx_book(path, sheets + extra, out, cancel, progress)
        return [str(path), *written]
    used = set()
    plan = parquet_plan(lf, out.get("formats"), out.get("autotype", True) is not False) if fmt == "parquet" else None
    for pt in parts:
        _check_cancel(cancel)
        name = stem + (f"_{_safe_name(pt['label'], 60)}" if pt["label"] else "") + \
            (f"_part{pt['idx']:03d}" if pt["of"] > 1 else "")
        path = _out_path(out, _unique(name, used), fmt)
        if fmt == "parquet":
            write_parquet(pt["lf"], path, plan)
            if progress:
                progress(pt["rows"], pt["rows"], path.name)
        elif fmt == "xlsx":
            write_xlsx_book(path, [{"name": base, "lf": pt["lf"], "rows": pt["rows"]}, *extra], out, cancel, progress)
            extra = []
        else:
            _write_csv_part(pt["lf"], path, out)
            if progress:
                progress(pt["rows"], pt["rows"], path.name)
        written.append(str(path))
    return written


# ---- analysis and summaries -------------------------------------------------

def analysis_grids(result: dict, job: dict) -> list[dict]:
    """The dashboard and each summary tab as sheet grids: one Analysis sheet with
    the cards stacked, then one sheet per summary tab, in the tab order."""
    out = []
    for t in A.export_tables(result, job):
        if t["kind"] == "summary":
            text, nums, fmts = A.table_rows(t["table"])
            kinds = A.kinds(t["table"])
            grid = [{"cells": r, "nums": n, "kind": k} for r, n, k in zip(text, nums, kinds)]
            out.append({"name": t["name"], "grid": grid, "fmts": fmts})
            continue
        grid: list[dict] = []
        fmts: list[str | None] = []
        if result.get("filter_text"):
            grid.append({"cells": [f"Filtered: {result['filter_text']}"], "nums": [None], "kind": "data"})
            grid.append({"cells": [], "nums": [], "kind": "data"})
        for item in t["items"]:
            text, nums, ifmts = A.table_rows(item["table"])
            kinds = A.kinds(item["table"])
            grid.append({"cells": [item.get("name") or ""], "nums": [None], "kind": "title"})
            grid += [{"cells": r, "nums": n, "kind": k} for r, n, k in zip(text, nums, kinds)]
            grid.append({"cells": [], "nums": [], "kind": "data"})
            for i, f in enumerate(ifmts):        # widest card decides each column
                if i >= len(fmts):
                    fmts.append(f)
                elif f and not fmts[i]:
                    fmts[i] = f
        if grid:
            out.append({"name": t["name"], "grid": grid, "fmts": fmts})
    return out


SAVE_KINDS = {".xlsx": "xlsx", ".csv": "csv", ".txt": "txt", ".parquet": "parquet"}


def save_rows(lf: pl.LazyFrame, path: str | Path, sheet: str = "Rows") -> dict:
    """Rows to one file the person chose, by its extension: Parquet (numbers and dates
    typed, IDs kept as text), Excel (one sheet — refused past 1,048,575 rows), CSV or
    tab-separated text. Streams where it can; through a .part file, so a failed write
    leaves nothing behind."""
    target = Path(path)
    fmt = SAVE_KINDS.get(target.suffix.lower())
    if fmt is None:
        return {"ok": False, "error": f"{target.name}: save as .xlsx, .csv, .txt or .parquet"}
    target.parent.mkdir(parents=True, exist_ok=True)
    n = int(lf.select(pl.len()).collect(engine="streaming").item())
    if fmt == "parquet":
        write_parquet(lf, target, parquet_plan(lf, None, True))
    elif fmt == "xlsx":
        if n > XLSX_MAX_ROWS:
            return {"ok": False, "error": f"{n:,} rows — more than one Excel sheet holds ({XLSX_MAX_ROWS:,}). "
                                          "Save as CSV or Parquet instead."}
        write_xlsx_book(target, [{"name": sheet, "lf": lf, "rows": n}], {"header": True, "autofilter": True})
    else:
        tmp = target.with_name(target.name + ".part")
        try:
            lf.sink_csv(tmp, separator="\t" if fmt == "txt" else ",")
        except Exception:  # noqa: BLE001 — a plan the streaming sink can't take
            lf.collect().write_csv(tmp, separator="\t" if fmt == "txt" else ",")
        _replace(tmp, target)
    return {"ok": True, "written": [str(target)], "rows": n}


def analysis_frames(result: dict, spec: dict) -> list[tuple[str, pl.DataFrame]]:
    """Each dashboard card and each summary tab as a table of its own — for Parquet,
    where a sheet of stacked cards means nothing. Header rows make the column names (a
    pivot's two: "AED · Sum of AMOUNT"); a column whose every value is a number is
    stored as one; totals are kept, marked in ROW_KIND."""
    out: list[tuple[str, pl.DataFrame]] = []

    def frame(table: dict) -> pl.DataFrame | None:
        text, nums, _f = A.table_rows(table)
        kinds = A.kinds(table)
        heads = [r for r, k in zip(text, kinds) if k == "head"]
        body = [(r, n, k) for r, n, k in zip(text, nums, kinds) if k != "head"]
        width = max([len(r) for r in text] or [0])
        if not width:
            return None
        names = []
        for j in range(width):
            bits = []
            for h in heads:
                c = str(h[j]) if j < len(h) and h[j] not in (None, "") else ""
                if c and (not bits or bits[-1] != c):
                    bits.append(c)
            names.append(" · ".join(bits) or f"col_{j + 1}")
        names = dedupe(names)
        cols: dict[str, pl.Series] = {}
        for j, name in enumerate(names):
            cells = [(r[j] if j < len(r) else "", n[j] if j < len(n) else None) for r, n, _k in body]
            numeric = any(v is not None for _t, v in cells) and all(v is not None or str(t or "").strip() == ""
                                                                    for t, v in cells)
            cols[name] = (pl.Series(name, [v for _t, v in cells], dtype=pl.Float64) if numeric
                          else pl.Series(name, ["" if t is None else str(t) for t, _v in cells], dtype=pl.String))
        df = pl.DataFrame(cols)
        if any(k != "data" for _r, _n, k in body):
            df = df.with_columns(pl.Series("ROW_KIND", [{"grand": "total"}.get(k, k) for _r, _n, k in body]))
        return df

    for t in A.export_tables(result, spec):
        if t["kind"] == "summary":
            got = frame(t["table"])
            if got is not None:
                out.append((t["name"], got))
            continue
        for i, item in enumerate(t["items"], 1):
            got = frame(item["table"])
            if got is not None:
                out.append((item.get("name") or f"{t['name']} {i}", got))
    return out


def _write_grid_csv(grid: list[dict], path: Path, out: dict) -> None:
    sep = resolve_delim(out.get("delimiter") or "comma")
    eol = out.get("line_terminator") or "\n"
    enc = (out.get("encoding") or "utf-8").lower()
    buf = io.StringIO()
    w = _csv.writer(buf, delimiter=sep, lineterminator=eol, quoting=_csv.QUOTE_MINIMAL)
    for row in grid:
        w.writerow([("" if c is None else str(c)) for c in (row.get("cells") or [])])
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(buf.getvalue(), encoding="utf-8-sig" if enc == "utf-8-sig" else enc, errors="replace")
    _replace(tmp, path)


SAMPLE_ROWS = 100          # rows per file the dashboard and previews read, unless asked for every file
SAMPLE_FILES = 200         # files a sample reads at most


def sample_rows(job: dict) -> int:
    try:
        return max(1, min(int(job.get("sample_rows") or SAMPLE_ROWS), 100_000))
    except (TypeError, ValueError):
        return SAMPLE_ROWS


def sample_source(src: "Source", n: int) -> "Source":
    """A source set to read only the start of its file: workbooks stream their first
    rows, big text files their first few MB; Parquet and cached copies read row groups."""
    p = _norm(src.path)
    if is_excel(p):
        if p.suffix.lower() in xlsxfast.FAST_EXT and _cached_sheet(p, src.sheet) is None \
                and bool(_peek_cached(str(p), src.encoding, src.sheet).get("fast")):
            src.sample_rows = max(n, PREVIEW_SAMPLE)
    elif not is_parquet(p):
        src.sample_rows = max(n, PREVIEW_SAMPLE)
    return src


def sample_frame(job: dict, on_progress=None) -> tuple[pl.DataFrame, str, int]:
    """The first N rows (after the setup's filters) of each ticked file, one file at a
    time — what the dashboard shows until it is asked for every file. Nothing reads a
    whole file: a workbook streams its first rows, a big text file its first few MB."""
    files = job.get("files") or []
    if not files:
        raise ValueError("Pick at least one file first.")
    n = sample_rows(job)
    take = files[:SAMPLE_FILES]
    parts, read = [], 0
    for i, f in enumerate(take):
        src = sample_source(Source.from_dict({**(job.get("source") or {}), "path": f}), n)
        if on_progress:
            on_progress({"stage": "read", "file": _norm(f).name, "index": i + 1, "total": len(take)})
        try:
            df = build_pipeline(src, job, for_preview=True).head(n).collect()
        except Exception:  # noqa: BLE001 — one unreadable file doesn't empty the sample
            continue
        read += 1
        parts.append(df.with_columns(pl.lit(i, dtype=pl.UInt32).alias(SRC_COL)))
    if not parts:
        raise ValueError("No file could be read.")
    both = pl.concat(parts, how="diagonal_relaxed")
    if batch_dupes(job) or job.get("distinct"):
        both = across_files(both.lazy(), job).collect()
    df = both.drop(SRC_COL)
    note = (f"sample — the first {n:,} rows of {_norm(take[0]).name}" if read == 1 else
            f"sample — the first {n:,} rows of each of {read} files")
    if len(files) > len(take):
        note += f" (the first {len(take)} of {len(files)} files)"
    return df, f"{note}, {df.height:,} rows", n


def _analysis_frame(job: dict, scope: str = "active", on_progress=None, rows: int = 0) -> tuple[pl.DataFrame, str, int]:
    """The extracted frame the Analysis tab works on: the current file (a sampled
    workbook stays sampled) or, for scope 'all', every ticked file stacked."""
    files = job.get("files") or []
    if not files:
        raise ValueError("Pick at least one file first.")
    if scope == "all":
        raise ValueError("every file is read by every_file_frame()")
    return sample_frame(job, on_progress)


def every_file_frame(job: dict, stage: Path, on_progress=None, cancel=None) -> tuple[pl.LazyFrame, str, int]:
    """Every ticked file, file by file: each goes through the setup into its own staged
    Parquet (one at a time in sequential mode), duplicates and distinct rows are worked
    out from key fingerprints, and the dashboard reads the staged files lazily — so
    memory follows what a card computes, not the size of the data."""
    results = stage_inputs(job, stage, on_progress, cancel)
    good = [r["_path"] for r in results if not r.get("error")]
    if not good:
        raise ValueError("No file could be read.")
    _align_stage(good)
    files = len(good)
    if batch_dupes(job) or job.get("distinct"):
        good = [x for o in dedupe_files([pl.scan_parquet(p) for p in good], job, stage,
                                        (lambda **k: on_progress(k)) if on_progress else None, cancel) for x in o]
    lf = pl.scan_parquet([str(p) for p in good])
    n = int(lf.select(pl.len()).collect().item())
    return lf, f"{files} file{'s' if files != 1 else ''}, {n:,} rows", n


def analyse(job: dict, scope: str = "active", on_progress=None, rows: int = 0) -> dict:
    """What the Analysis tab draws. scope 'active' reads the current file only
    (fast, and a sampled workbook stays sampled); 'all' runs the whole batch."""
    t0 = time.time()
    stage = _stage_dir() if scope == "all" else None
    try:
        if stage is not None:
            lf, note, seen = every_file_frame(job, stage, on_progress)
            res = A.analyse(lf, job)
            return {**res, "scope": scope, "note": note, "sampled": 0, "rows_seen": seen,
                    "elapsed": round(time.time() - t0, 2)}
        df, note, sampled = _analysis_frame(job, scope, on_progress, rows)
        res = A.analyse(df.lazy(), job)
        return {**res, "scope": scope, "note": note, "sampled": sampled, "rows_seen": df.height,
                "elapsed": round(time.time() - t0, 2)}
    except (A.AnalysisError, F.FormulaError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": brief(exc)}
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


def drill(job: dict, scope: str = "active", filters: list[dict] | None = None, limit: int = 500,
          on_progress=None, export: str | None = None) -> dict:
    """The rows behind a clicked bar, slice or pivot cell — after the dashboard's own
    filters when asked (a card that follows them), plus the clicked path. With `export`
    (a .xlsx / .csv / .parquet path), every one of those rows is written there."""
    t0 = time.time()
    stage = _stage_dir() if scope == "all" else None
    try:
        if stage is not None:
            if batch_dupes(job) or job.get("distinct"):
                lf, note, _n = every_file_frame(job, stage, on_progress)
            else:                  # straight through every file: only the matching rows are kept
                prep = prepare(job.get("files") or [], job.get("source"), on_progress)
                lf = pl.concat([build_pipeline(Source.from_dict({**(job.get("source") or {}), "path": f}), job)
                                for f in job.get("files") or [] if str(_norm(f)) not in prep["errors"]],
                               how="diagonal_relaxed")
                note = f"{len(job.get('files') or [])} files"
            if export:
                return {**save_rows(A.detail_rows(lf, list(filters or [])), export), "elapsed": round(time.time() - t0, 2)}
            res = A.detail(lf, list(filters or []), lf.collect_schema().names(), limit)
            return {**res, "note": note, "sampled": 0, "elapsed": round(time.time() - t0, 2)}
        df, note, sampled = _analysis_frame(job, scope, on_progress)
        cols = df.columns
        if export:
            return {**save_rows(A.detail_rows(df.lazy(), list(filters or []), cols), export), "sampled": sampled,
                    "elapsed": round(time.time() - t0, 2)}
        res = A.detail(df.lazy(), list(filters or []), cols, limit)
        return {**res, "note": note, "sampled": sampled, "elapsed": round(time.time() - t0, 2)}
    except (A.AnalysisError, F.FormulaError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": brief(exc)}
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


# ---- the run ---------------------------------------------------------------------

def wants_analysis(job: dict) -> bool:
    an, su = job.get("analysis") or {}, job.get("summaries") or {}
    return bool((an.get("export") and an.get("items")) or (su.get("export") and su.get("tabs")))


def pdf_parts(job: dict) -> list[str]:
    """Which PDF reports the run writes beside the data: the dashboard, the summaries,
    or both — independent of whether they also ride along as sheets."""
    pdf = (job.get("output") or {}).get("pdf") or {}
    an, su = job.get("analysis") or {}, job.get("summaries") or {}
    parts = []
    if pdf.get("dashboard") and [i for i in an.get("items") or [] if i.get("kind") != "slicer"]:
        parts.append("dashboard")
    if pdf.get("summaries") and su.get("tabs"):
        parts.append("summaries")
    return parts


def write_pdfs(res: dict, job: dict, out: dict, stem: str, title: str, subtitle: str = "") -> list[str]:
    """<stem>_dashboard.pdf and <stem>_summaries.pdf — or one <stem>_analysis.pdf when
    the output asks for them together."""
    import pdfout

    parts = pdf_parts(job)
    if not parts:
        return []
    pdf = out.get("pdf") or {}
    kw = dict(title=title, subtitle=subtitle, size=pdf.get("size") or "A4",
              landscape=(pdf.get("orientation") or "landscape") == "landscape")
    folder = _norm(out.get("folder") or ".")
    folder.mkdir(parents=True, exist_ok=True)
    stamp = f"_{datetime.now():%Y%m%d_%H%M%S}" if out.get("timestamp") else ""
    if pdf.get("combined") and len(parts) > 1:
        targets = [(parts, folder / f"{stem}_analysis{stamp}.pdf")]
    else:
        targets = [([p], folder / f"{stem}_{p}{stamp}.pdf") for p in parts]
    written = []
    for which, path in targets:
        try:
            pdfout.analysis_pdf(path, res, which, **kw)
        except PermissionError:
            raise OutputLocked(f"{path.name} is open in another program — close it and run again") from None
        written.append(str(path))
    return written


def _stage_dir() -> Path:
    import shutil

    base = (cache_dir() or Path(tempfile.gettempdir())) / "staging"
    d = base / f"run_{os.getpid()}_{time.time_ns()}"
    d.mkdir(parents=True, exist_ok=True)
    for old in base.glob("run_*"):          # leftovers from a crashed run
        try:
            if old != d and time.time() - old.stat().st_mtime > 86400:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    return d


# --------------------------------------------------------------------------
# across every file — duplicates by key, after each file's own pipeline
# --------------------------------------------------------------------------
# Filters and computed columns work file by file. A ticket that turns up in both
# January's and February's extract is a duplicate only when the files are looked at
# together, so this step runs once over everything the files produced.

DUP_KEEP = [("all", "Every row — just add the columns"), ("dups", "Only rows whose key repeats"),
            ("files", "Only keys found in more than one file"), ("first", "The first row of each key"),
            ("last", "The last row of each key"), ("unique", "Only keys that appear once")]
SRC_COL = "__colsift_src"


def batch_dupes(job: dict) -> dict | None:
    """The job's duplicates-across-files step, or None when it has none."""
    d = job.get("batch_dupes") or {}
    keys = [str(k) for k in d.get("keys") or [] if str(k or "").strip()]
    if not keys or d.get("enabled") is False:
        return None
    keep = d.get("keep") or "all"
    if keep not in {k for k, _ in DUP_KEEP}:
        raise ValueError(f"Duplicates across files: unknown choice “{keep}”")
    return {"keys": keys, "keep": keep, "fold": d.get("fold", True) is not False,
            "count_col": str(d.get("count_col") or "").strip(), "files_col": str(d.get("files_col") or "").strip(),
            "occ_col": str(d.get("occ_col") or "").strip()}


def stacked(parts: list[pl.LazyFrame]) -> pl.LazyFrame:
    """Files one under another, each row tagged with its file's position."""
    return pl.concat([lf.with_columns(pl.lit(i, dtype=pl.UInt32).alias(SRC_COL)) for i, lf in enumerate(parts)],
                     how="diagonal_relaxed")


def across_files(lf: pl.LazyFrame, job: dict) -> pl.LazyFrame:
    """Distinct rows and the duplicates step over everything at once. `lf` may carry
    SRC_COL (from stacked); it is kept for the caller to split on or drop."""
    cols = lf.collect_schema().names()
    data = [c for c in cols if c != SRC_COL]
    if job.get("distinct"):
        lf = lf.unique(subset=data, keep="first", maintain_order=True)
    d = batch_dupes(job)
    if not d:
        return lf
    miss = [k for k in d["keys"] if k not in data]
    if miss:
        raise ValueError(f"Duplicates across files: the output has no column {', '.join(miss)} — "
                         "keep it on the Columns tab (under its new name, if renamed)")
    kk = [f"__dk{i}" for i in range(len(d["keys"]))]
    norm = []
    for k in d["keys"]:
        e = pl.col(k).cast(pl.String).str.strip_chars().fill_null("")
        norm.append(e.str.to_lowercase() if d["fold"] else e)
    lf = lf.with_columns([e.alias(n) for e, n in zip(norm, kk)]).with_row_index("__dr")
    blank = pl.all_horizontal([pl.col(n) == "" for n in kk])        # no key: never a duplicate
    files = pl.col(SRC_COL).n_unique().over(kk) if SRC_COL in cols else pl.lit(1)
    lf = lf.with_columns(
        pl.when(blank).then(1).otherwise(pl.len().over(kk)).cast(pl.Int64).alias("__dc"),
        pl.when(blank).then(1).otherwise(files).cast(pl.Int64).alias("__df"),
        pl.when(blank).then(1).otherwise(pl.col("__dr").rank("ordinal").over(kk)).cast(pl.Int64).alias("__do"))
    keep = {"dups": pl.col("__dc") > 1, "files": pl.col("__df") > 1, "first": pl.col("__do") == 1,
            "last": pl.col("__do") == pl.col("__dc"), "unique": pl.col("__dc") == 1}.get(d["keep"])
    if keep is not None:
        lf = lf.filter(keep)
    adds = [pl.col(src).cast(pl.String).alias(name) for src, name in
            (("__dc", d["count_col"]), ("__df", d["files_col"]), ("__do", d["occ_col"])) if name]
    if adds:
        lf = lf.with_columns(adds)
    return lf.drop(["__dr", "__dc", "__df", "__do", *kk])


# --------------------------------------------------------------------------
# duplicates and distinct rows over every file — without holding the rows
# --------------------------------------------------------------------------
# across_files() above works on frames in memory (a sample). Over every file it would
# hold every row at once. dedupe_files() keeps only a 16-byte fingerprint per key —
# two 64-bit hashes of the cleaned key (or of the whole row, for distinct rows) —
# and works those out in buckets of at most DEDUPE_BUCKET_ROWS keys, then goes back
# over the files one at a time and keeps the rows asked for.

DEDUPE_BUCKET_ROWS = 500_000      # keys worked out at once (measured: 2M a bucket held ~750 MB, 500k ~300 MB)
DEDUPE_SLICE_ROWS = 1_000_000     # rows of one file joined to their flags at once
_U32 = 1 << 32


def _fingerprints(lf: pl.LazyFrame, cols: list[str], have: list[str], fold: bool, whole_row: bool) -> pl.LazyFrame:
    """__r (row number), __h1 / __h2 (the key's two hashes) and __blank for every row."""
    pick = [pl.col(c) if c in have else pl.lit(None, dtype=pl.String) for c in cols]
    if whole_row:
        st, blank = pl.struct([e.alias(f"c{i}") for i, e in enumerate(pick)]), pl.lit(False)
    else:
        norm = []
        for e in pick:
            e = e.cast(pl.String).str.strip_chars().fill_null("")
            norm.append(e.str.to_lowercase() if fold else e)
        st = pl.struct([e.alias(f"k{i}") for i, e in enumerate(norm)])
        blank = pl.all_horizontal([e == "" for e in norm])
    return lf.select(st.hash(11).alias("__h1"), st.hash(29).alias("__h2"), blank.alias("__blank")).with_row_index("__r")


def _sink(lf: pl.LazyFrame, path: Path) -> Path:
    try:
        lf.sink_parquet(path, compression="lz4", row_group_size=STAGE_RG)
    except Exception:  # noqa: BLE001 — a plan the streaming sink can't take
        lf.collect().write_parquet(path, compression="lz4", row_group_size=STAGE_RG)
    return path


def _flag_pass(keyfiles: list[Path], keep: str, want_occ: bool, sub: Path, tag: str, cancel=None) -> list[list[Path]]:
    """Per file, flags for each row: __r, __keep, __dc (rows with the key), __df (files
    with it), __do (its occurrence number). Memory: the keys of one bucket."""
    total = sum(int(pl.scan_parquet(k).select(pl.len()).collect().item()) for k in keyfiles)
    buckets = max(1, -(-total // DEDUPE_BUCKET_ROWS))
    pos = pl.col("__f").cast(pl.UInt64) * _U32 + pl.col("__r").cast(pl.UInt64)
    keyed = lambda i: pl.scan_parquet(keyfiles[i]).with_columns(pl.lit(i, dtype=pl.UInt32).alias("__f"))  # noqa: E731
    keep_blank = keep in ("all", "first", "last", "unique")
    out: list[list[Path]] = [[] for _ in keyfiles]
    for b in range(buckets):
        _check_cancel(cancel)
        inb = ~pl.col("__blank") & ((pl.col("__h1") % buckets) == b)
        pairs = (pl.concat([keyed(i).filter(inb) for i in range(len(keyfiles))])
                 .group_by("__h1", "__h2", "__f").agg(pl.len().alias("c"), pos.min().alias("lo"), pos.max().alias("hi"))
                 .collect())
        stats = pairs.group_by("__h1", "__h2").agg(pl.col("c").sum().alias("n"), pl.len().alias("files"),
                                                   pl.col("lo").min().alias("first"), pl.col("hi").max().alias("last"))
        before = (pairs.sort("__h1", "__h2", "__f")
                  .with_columns((pl.col("c").cum_sum().over(["__h1", "__h2"]) - pl.col("c")).alias("before"))
                  .select("__h1", "__h2", "__f", "before")) if want_occ else None
        del pairs
        n, files = pl.col("n"), pl.col("files")
        kept = {"all": pl.lit(True), "dups": n > 1, "files": files > 1, "first": pl.col("__pos") == pl.col("first"),
                "last": pl.col("__pos") == pl.col("last"), "unique": n == 1}[keep]
        for i in range(len(keyfiles)):
            j = keyed(i).filter(inb).with_columns(pos.alias("__pos")).join(
                stats.lazy(), on=["__h1", "__h2"], how="left", maintain_order="left")
            occ = pl.lit(1, dtype=pl.Int64)
            if before is not None:
                j = j.join(before.lazy().filter(pl.col("__f") == i).drop("__f"), on=["__h1", "__h2"], how="left",
                           maintain_order="left")
                occ = (pl.col("before") + pl.int_range(pl.len()).over(["__h1", "__h2"]) + 1).cast(pl.Int64)
            flags = j.select("__r", kept.alias("__keep"), n.cast(pl.Int64).alias("__dc"),
                             files.cast(pl.Int64).alias("__df"), occ.alias("__do"))
            out[i].append(_sink(flags, sub / f"{tag}{i:05d}_{b:03d}.parquet"))
    for i in range(len(keyfiles)):            # a blank key never repeats
        blanks = keyed(i).filter(pl.col("__blank")).select(
            "__r", pl.lit(keep_blank).alias("__keep"), pl.lit(1, dtype=pl.Int64).alias("__dc"),
            pl.lit(1, dtype=pl.Int64).alias("__df"), pl.lit(1, dtype=pl.Int64).alias("__do"))
        out[i].append(_sink(blanks, sub / f"{tag}{i:05d}_blank.parquet"))
    return out


def dedupe_files(frames: list[pl.LazyFrame], job: dict, stage: Path, notify=None, cancel=None,
                 separately: bool = False, write: bool = True) -> list:
    """Distinct rows (the first of each) and the duplicates step over every file, the
    rows never all in memory. `frames` are re-readable (staged Parquet, or pipelines
    over cached files); `separately` makes distinct rows per file. Returns, per input,
    the list of files holding its kept rows (in order) — or, with write=False, how
    many rows each keeps."""
    d, distinct = batch_dupes(job), bool(job.get("distinct"))
    sub = stage / f"dd_{time.time_ns()}"
    sub.mkdir(parents=True, exist_ok=True)
    names = [lf.collect_schema().names() for lf in frames]
    union: list[str] = []
    for ns in names:
        union += [c for c in ns if c not in union]
    if d:
        miss = [k for k in d["keys"] if k not in union]
        if miss:
            raise ValueError(f"Duplicates across files: the output has no column {', '.join(miss)} — "
                             "keep it on the Columns tab (under its new name, if renamed)")
    say = notify or (lambda **k: None)
    flags: list[list[Path]] | None = None
    if distinct:
        say(stage="build", part="distinct rows")
        keyfiles = [_sink(_fingerprints(lf, union, ns, False, True), sub / f"rk{i:05d}.parquet")
                    for i, (lf, ns) in enumerate(zip(frames, names))]
        if separately:
            flags = [_flag_pass([k], "first", False, sub, f"rf{i:05d}_", cancel)[0] for i, k in enumerate(keyfiles)]
        else:
            flags = _flag_pass(keyfiles, "first", False, sub, "rf", cancel)
    if d:
        say(stage="build", part="duplicates across files")
        keyfiles = []
        for i, (lf, ns) in enumerate(zip(frames, names)):
            _check_cancel(cancel)
            fp = _fingerprints(lf, d["keys"], ns, d["fold"], False)
            if flags is not None:          # only the rows distinct kept
                fp = fp.join(pl.scan_parquet(flags[i]).filter(pl.col("__keep")).select("__r"), on="__r",
                             how="semi", maintain_order="left")
            keyfiles.append(_sink(fp, sub / f"dk{i:05d}.parquet"))
        flags = _flag_pass(keyfiles, d["keep"], bool(d["occ_col"]), sub, "df", cancel)
    if flags is None:
        raise ValueError("Nothing to de-duplicate")
    if not write:
        return [int(pl.scan_parquet(f).select(pl.col("__keep").sum()).collect().item()) for f in flags]
    outs = []
    adds = [(src, name) for src, name in (("__dc", (d or {}).get("count_col")), ("__df", (d or {}).get("files_col")),
                                          ("__do", (d or {}).get("occ_col"))) if name]
    for i, (lf, f) in enumerate(zip(frames, flags)):
        _check_cancel(cancel)
        say(stage="build", part=f"file {i + 1} of {len(frames)}")
        rows = int(lf.select(pl.len()).collect().item())
        mine = []
        for k in range(max(1, -(-rows // DEDUPE_SLICE_ROWS))):     # a slice of the file and its flags at a time
            lo, hi = k * DEDUPE_SLICE_ROWS, (k + 1) * DEDUPE_SLICE_ROWS
            fl = pl.scan_parquet(f).filter((pl.col("__r") >= lo) & (pl.col("__r") < hi))
            res = (lf.with_row_index("__r").slice(lo, DEDUPE_SLICE_ROWS)
                   .join(fl, on="__r", how="inner", maintain_order="left").filter(pl.col("__keep")))
            if adds:
                res = res.with_columns([pl.col(src).cast(pl.String).alias(name) for src, name in adds])
            mine.append(_sink(res.drop(["__r", "__keep", "__dc", "__df", "__do"]), sub / f"out{i:05d}_{k:04d}.parquet"))
        outs.append(mine)
    return outs


def _materialised(lf: pl.LazyFrame, stage: Path, name: str) -> pl.LazyFrame:
    """Work a plan out once into the staging folder: written in chunks later, a window
    over every file must not be recomputed for each chunk."""
    path = stage / f"{name}_{time.time_ns()}.parquet"
    try:
        lf.sink_parquet(path, compression="lz4", row_group_size=STAGE_RG)
    except Exception:  # noqa: BLE001 — a plan the streaming sink can't take
        lf.collect(engine="streaming").write_parquet(path, compression="lz4", row_group_size=STAGE_RG)
    return pl.scan_parquet(path)


def _align_stage(paths: list[Path]) -> None:
    """Give every staged file the same columns in the same order, so the combined
    output is one multi-file Parquet scan that can be sliced in chunks cheaply."""
    schemas = [pl.scan_parquet(pth).collect_schema().names() for pth in paths]
    union: list[str] = []
    for names in schemas:
        union += [n for n in names if n not in union]
    for pth, names in zip(paths, schemas):
        if names != union:
            tmp = pth.with_suffix(".align.parquet")
            pl.scan_parquet(pth).select([pl.col(c) if c in names else pl.lit(None, dtype=pl.String).alias(c)
                                        for c in union]).sink_parquet(tmp, row_group_size=STAGE_RG)
            os.replace(tmp, pth)


def convert_to_parquet(job: dict, on_progress=None, cancel=None) -> dict:
    """Convert to Parquet: each file as the source settings read it (sheet, header row,
    separator) — every column, no filters — saved as <name>.parquet in `folder`, with
    numbers and dates typed and IDs left as text. Parquet files are skipped."""
    t0 = time.time()
    job = apply_params(job)
    files = [f for f in job.get("files") or [] if f]
    folder = job.get("folder") or (job.get("output") or {}).get("folder")
    if not files:
        return {"ok": False, "error": "Tick at least one file."}
    if not folder:
        return {"ok": False, "error": "Choose an output folder on the Output tab."}
    dest_dir = _norm(folder)
    dest_dir.mkdir(parents=True, exist_ok=True)
    notify = (lambda **k: on_progress(k)) if on_progress else (lambda **k: None)
    detect = job.get("detect", True) is not False
    written, per_file, used = [], [], set()
    for i, f in enumerate(files, 1):
        _check_cancel(cancel)
        p = _norm(f)
        notify(stage="read", file=p.name, index=i, total=len(files))
        if is_parquet(p):
            per_file.append({"file": p.name, "rows": None, "note": "already Parquet — left as it is"})
            continue
        try:
            src = Source.from_dict({**(job.get("source") or {}), "path": str(p)})
            if is_excel(p) and cache_on():
                build_sheet_cache(str(p), src.sheet)
            lf = load_lazy(src)
            stem = _unique(_safe_name(p.stem, 120), used)
            dest = dest_dir / f"{stem}.parquet"
            notify(stage="write", part=dest.name)
            write_parquet(lf, dest, parquet_plan(lf, None, detect))
            sch = pl.scan_parquet(dest).collect_schema()
            n = int(pl.scan_parquet(dest).select(pl.len()).collect().item())
            typed = [c for c, t in sch.items() if t != pl.String]
            written.append(str(dest))
            per_file.append({"file": p.name, "rows": n, "note": f"{len(typed)} of {len(sch)} columns typed" if typed else None})
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 — one bad file doesn't stop the rest
            per_file.append({"file": p.name, "rows": None, "error": brief(exc)})
    errors = [f"{x['file']} — {x['error']}" for x in per_file if x.get("error")]
    return {"ok": bool(written) or not errors, "written": written, "files": per_file, "errors": errors,
            "rows": sum(x.get("rows") or 0 for x in per_file), "elapsed": round(time.time() - t0, 2),
            "error": errors[0] if errors and not written else None}


def _write_log(out: dict, job: dict, per_file: list, written: list, errors: list,
               warnings: list, total: int, elapsed: float, checks: list[str] | None = None) -> str:
    path = _norm(out["folder"]) / f"{_safe_name(out.get('basename') or 'extract')}_log.txt"
    lines = [f"ColSift run log — {datetime.now():%Y-%m-%d %H:%M:%S}", "",
             f"Filters:    {describe_filters(job.get('filters'))}",
             f"Processing: {'one file at a time' if _sequential(job) else 'several files at once'}",
             f"Format:     {(out.get('format') or 'csv').upper()}"]
    if wants_analysis(job):
        an, su = job.get("analysis") or {}, job.get("summaries") or {}
        bits = ([f"{len(an.get('items') or [])} dashboard item(s)"] if an.get("export") else []) + \
               ([f"{len(su.get('tabs') or [])} summary tab(s)"] if su.get("export") else [])
        lines.append(f"Analysis:   {', '.join(bits)}")
    lines += ["", "Input files:"]
    for f in per_file:
        state = f"ERROR  {f['error']}" if f.get("error") else f"{f.get('rows') or 0:>12,} rows"
        lines.append(f"  {f['file']:<48} {state}" + (f"   · {f['note']}" if f.get("note") else ""))
    lines += ["", "Written:"] + [f"  {w}" for w in written] + ["", f"Rows written: {total:,}", f"Elapsed: {elapsed}s"]
    lines += checks or []
    if warnings:
        lines += ["", "Warnings:"] + [f"  {w}" for w in warnings]
    if errors:
        lines += ["", "Errors:"] + [f"  {e}" for e in errors]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


class StoppedOnError(Exception):
    """A file failed and the job says stop_on_error. Carries the rows staged so far."""

    def __init__(self, message: str, results: list[dict]):
        super().__init__(message)
        self.results = results


def stage_inputs(job: dict, stage: Path, on_progress=None, cancel=None, prefix: str = "",
                 label: str = "") -> list[dict]:
    """Every input of a job through the pipeline into its own Parquet file under
    `stage` — one at a time in 'sequential' mode, so only one file's working set is in
    memory. Returns one row per input: {file, rows, note} plus "_path", or {file, rows:
    0, error}. Used by run() and by workspaces, which stage several setups side by side."""
    files = job.get("files") or []
    sequential = _sequential(job)
    notify = (lambda **k: on_progress(k)) if on_progress else (lambda **k: None)
    tag = f"{label}: " if label else ""
    prep = {"errors": {}} if sequential else prepare(files, job.get("source"), on_progress)

    def stage_one(i: int, f: str) -> dict:
        p = _norm(f)
        if str(p) in prep["errors"]:
            raise RuntimeError(prep["errors"][str(p)])
        src = Source.from_dict({**(job.get("source") or {}), "path": str(p)})
        if is_excel(p) and cache_on():
            build_sheet_cache(str(p), src.sheet)        # this workbook's one full parse
        notes: list[str] = []
        dst = stage / f"{prefix}{i:05d}.parquet"
        build_pipeline(src, job, notes=notes, distinct=False).sink_parquet(dst, compression="lz4", row_group_size=STAGE_RG)
        n = pl.scan_parquet(dst).select(pl.len()).collect().item()
        return {"file": p.name, "path": str(p), "rows": int(n), "note": "; ".join(notes) or None, "_path": dst}

    def failed(f: str, exc: BaseException) -> dict:
        msg = ("Not enough memory for this file — close other programs, or process it on its own"
               if isinstance(exc, MemoryError) else brief(exc))
        return {"file": _norm(f).name, "path": str(_norm(f)), "rows": 0, "error": msg}

    results: list[dict] = [{}] * len(files)
    if sequential:
        for i, f in enumerate(files):
            _check_cancel(cancel)
            notify(stage="read", file=tag + _norm(f).name, index=i + 1, total=len(files))
            try:
                results[i] = stage_one(i, f)
            except Cancelled:
                raise
            except BaseException as exc:  # noqa: BLE001 — MemoryError included
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                results[i] = failed(f, exc)
                if job.get("stop_on_error"):
                    raise StoppedOnError(f"{tag}{results[i]['file']} — {results[i]['error']}",
                                         [r for r in results if r]) from None
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=max(1, min(4, os.cpu_count() or 2))) as ex:
            futs = {ex.submit(stage_one, i, f): i for i, f in enumerate(files)}
            for done, fut in enumerate(as_completed(futs), 1):
                i = futs[fut]
                notify(stage="read", file=tag + _norm(files[i]).name, index=done, total=len(files))
                try:
                    results[i] = fut.result()
                except Exception as exc:  # noqa: BLE001
                    results[i] = failed(files[i], exc)
        _check_cancel(cancel)
    return results


def run(job: dict, on_progress=None, cancel=None) -> dict:
    """Two phases. Stage: each input goes through the pipeline and streams to its own
    Parquet file — in 'sequential' mode strictly one file at a time, so only one
    file's working set (for a workbook, its one unavoidable parse) is ever in memory.
    Write: outputs are cut into parts and read back from the staged data in chunks.
    Row counts per input come from the staged files, so they are always exact."""
    import shutil

    t0 = time.time()
    job = apply_params(job)
    files = job.get("files") or []
    if not files:
        return {"ok": False, "error": "No files selected."}
    out = dict(job.get("output") or {})
    if not out.get("folder"):
        return {"ok": False, "error": "Choose an output folder."}
    fmt = (out.get("format") or "csv").lower()
    per_input = (out.get("mode") or "combine") != "combine"
    notify = (lambda **k: on_progress(k)) if on_progress else (lambda **k: None)

    stage = _stage_dir()
    per_file: list[dict] = []
    written: list[str] = []
    try:
        try:
            results = stage_inputs(job, stage, on_progress, cancel)
        except StoppedOnError as st:
            per_file = [{k: v for k, v in r.items() if k != "_path"} for r in st.results]
            return {"ok": False, "error": str(st), "files": per_file}

        per_file = [{k: v for k, v in r.items() if k != "_path"} for r in results]
        errors = [f"{r['file']} — {r['error']}" for r in results if r.get("error")]
        good = [(r["file"], r["_path"]) for r in results if not r.get("error")]
        if not good:
            return {"ok": False, "error": "Nothing to write — every file failed.", "files": per_file, "errors": errors}

        deduped = None
        if batch_dupes(job) or job.get("distinct"):
            # distinct rows and duplicates across files: two passes over the staged
            # files, holding only each key's fingerprint, then each file's kept rows
            # written out on their own — never every row in memory at once
            pths = [p for _, p in good]
            if not per_input or batch_dupes(job):
                _align_stage(pths)
            deduped = dedupe_files([pl.scan_parquet(p) for p in pths], job, stage, notify, cancel,
                                   separately=per_input and not batch_dupes(job))
            flat = [x for o in deduped for x in o]
            if batch_dupes(job):
                kept = sum(int(pl.scan_parquet(o).select(pl.len()).collect().item()) for o in deduped if o)
                read = sum(int(r.get("rows") or 0) for r in results if not r.get("error"))
                label = dict(DUP_KEEP)[batch_dupes(job)["keep"]].split(" —")[0].lower()
                dup_note = f"Duplicates across files ({label}): {kept:,} of the {read:,} rows read were kept"
            if per_input:
                groups = [(Path(name).stem + str(out.get("suffix") or ""), o, name)
                          for (name, _), o in zip(good, deduped)]
            else:
                groups = [(out.get("basename") or "extract", flat, "")]
        elif per_input:
            groups = [(Path(name).stem + str(out.get("suffix") or ""), [pth], name) for name, pth in good]
        else:
            _align_stage([pth for _, pth in good])
            groups = [(out.get("basename") or "extract", [pth for _, pth in good], "")]
        warnings: list[str] = [dup_note] if batch_dupes(job) and deduped is not None else []
        total_rows = 0
        analysis_back = None
        # the setup's checks, over everything this run read, before anything is written
        checks = None
        if job.get("_checks"):
            notify(stage="build", part="checks")
            if deduped is not None:            # what is written: after distinct rows and duplicates
                whole = pl.concat([pl.scan_parquet(o) for o in deduped if o], how="diagonal_relaxed")
            else:
                whole = stacked([pl.scan_parquet(p) for _, p in good]).drop(SRC_COL)
            checks = job["_checks"](whole)
            if checks["stop"]:
                return {"ok": False, "stopped": True, "error": checks["error"], "files": per_file, "errors": errors,
                        "checks": checks["results"], "elapsed": round(time.time() - t0, 2)}
            warnings += checks["warnings"]
        for stem, paths, label in groups:
            _check_cancel(cancel)
            if isinstance(paths, pl.LazyFrame):
                lf = paths
            else:
                lf = pl.scan_parquet(paths if len(paths) > 1 else paths[0])
            total = lf.select(pl.len()).collect().item()
            if total == 0 and not out.get("write_empty"):
                continue
            total_rows += total
            extra: list[dict] = []
            back = bool(job.get("_return_analysis")) and len(groups) == 1
            if wants_analysis(job) or pdf_parts(job) or back:
                notify(stage="analyse", part=stem)
                try:
                    res = A.analyse(lf, job)
                    if back:          # the window shows this dashboard after the run
                        analysis_back = {**res, "note": f"{label or 'All files'}, {total:,} rows"}
                    if wants_analysis(job):
                        extra = analysis_grids(res, job)
                    warnings += [f"{i['name']}: {i['error']}" for i in res["items"] if i.get("error")]
                    warnings += [f"{t['name']}: {t['error']}" for t in res["tabs"] if t.get("error")]
                    warnings += res.get("notes") or []
                    if pdf_parts(job):
                        notify(stage="write", part=f"{stem} PDF")
                        written += write_pdfs(res, job, out, stem, (out.get("pdf") or {}).get("title") or stem,
                                              f"{label or 'All files'} · {total:,} rows")
                except (A.AnalysisError, F.FormulaError) as exc:
                    warnings.append(f"Analysis skipped — {exc}")
            if checks and checks.get("grid") and len(groups) == 1:
                extra = [*extra, dict(checks["grid"])]      # a Checks sheet beside the data
            notify(stage="write", rows=0, total=total, part=stem)
            written += write_parts(lf, total, out, stem, fmt, cancel,
                                   lambda off, tot, part: notify(stage="write", rows=off, total=tot, part=part),
                                   extra)
            if out.get("formats"):
                warnings += format_warnings(lf, out["formats"], f"{label}: " if label else "")
        if checks and checks.get("grid") and len(groups) > 1 and written:
            stem = f"{_safe_name(out.get('basename') or 'extract')}_{checks['grid']['name']}"
            path = _out_path(out, stem, "xlsx" if fmt == "parquet" else fmt)
            if fmt in ("xlsx", "parquet"):
                write_xlsx_book(path, [dict(checks["grid"])], out, cancel)
            else:
                _write_grid_csv(checks["grid"]["grid"], path, out)
            written.append(str(path))
        elapsed = round(time.time() - t0, 2)
        log = _write_log(out, job, per_file, written, errors, warnings, total_rows, elapsed,
                         checks.get("log") if checks else None) if out.get("log") else None
        if not written:
            return {"ok": False, "error": "Every file matched 0 rows — nothing was written.", "files": per_file,
                    "errors": errors, "elapsed": elapsed}
        res = {"ok": True, "written": written, "rows": total_rows, "files": per_file, "errors": errors,
               "warnings": warnings, "log": log, "elapsed": elapsed}
        if analysis_back is not None:
            res["analysis"] = analysis_back
        if checks:
            res["checks"] = checks["results"]
        return res
    except Cancelled:
        for w in written:
            try:
                Path(w).unlink()
            except OSError:
                pass
        return {"ok": False, "cancelled": True, "error": "Cancelled — nothing from this run was kept.",
                "files": per_file}
    except (OutputLocked, ValueError) as exc:
        return {"ok": False, "error": str(exc), "files": per_file}
    finally:
        shutil.rmtree(stage, ignore_errors=True)


# --------------------------------------------------------------------------
# lookup — hash search for specific values
# --------------------------------------------------------------------------

def _needles(text: str, case_sensitive: bool) -> list[str]:
    seen, out = set(), []
    for part in re.split(r"[\r\n\t]+|,(?=\s)|;", str(text or "")):
        v = part.strip().strip('"').strip("'")
        if not v:
            continue
        k = v if case_sensitive else v.lower()
        if k not in seen:
            seen.add(k)
            out.append(v)
    return out


def _scope_columns(scope: str, column: str, job: dict, available: list[str]) -> list[str]:
    if scope == "column":
        return [column] if column in available else []
    if scope == "kept":
        picked = [c["name"] for c in (job.get("columns") or [])
                  if c.get("include", True) and c.get("name") in available]
        return picked or available
    return available


def _key_expr(e: pl.Expr, norm: dict, fold: bool) -> pl.Expr:
    """A cell as Find compares it: optionally 123.0 -> 123, no spaces or symbols,
    no leading zeros, and lower case when the values have case."""
    if norm.get("intlike"):
        e = e.str.replace(r"^(-?\d+)\.0+$", "${1}")
    if norm.get("symbols"):
        e = e.str.replace_all(r"[^\p{L}\p{N}]", "")
    if norm.get("zeros"):
        e = e.str.replace(r"^0+(.)", "${1}")
    return e.str.to_lowercase() if fold else e


def _key_py(v: str, norm: dict, fold: bool) -> str:
    if norm.get("intlike"):
        v = re.sub(r"^(-?\d+)\.0+$", r"\1", v)
    if norm.get("symbols"):
        v = re.sub(r"[\W_]", "", v)
    if norm.get("zeros"):
        v = re.sub(r"^0+(.)", r"\1", v)
    return v.lower() if fold else v


FIND_MODES = ("exact", "contains", "starts", "ends")


def _find_plans(job: dict, params: dict, on_progress=None, key: bool = False) -> dict:
    """What Find and Export matches share: the values to look for, cleaned the same
    way as the cells, and per file a lazy plan of the matching rows with
    MATCHED_IN, SOURCE_FILE (and, with `key`, MATCH_KEY: the cleaned value matched)."""
    files = job.get("files") or []
    if not files:
        return {"ok": False, "error": "Tick at least one file."}
    cs = bool(params.get("case_sensitive"))
    norm = {k: bool(params.get(k)) for k in ("intlike", "symbols", "zeros")}
    needles = _needles(params.get("values", ""), cs)
    if not needles:
        return {"ok": False, "error": "Type at least one value to look for."}
    # Ticket and doc numbers have no letters, so lower-casing every cell of every
    # column buys nothing. Only fold case when a search value actually has case.
    fold = not cs and any(n.lower() != n.upper() for n in needles)
    lookup: dict[str, str] = {}
    for n in needles:
        k = _key_py(n, norm, fold)
        if k:
            lookup.setdefault(k, n)
    probe = list(lookup)
    if not probe:
        return {"ok": False, "error": "Nothing left to look for once the values are cleaned."}
    mode = params.get("mode", "exact")
    mode = mode if mode in FIND_MODES else "exact"
    scope = params.get("scope", "all")

    prep = prepare(files, job.get("source"), on_progress, workers=1 if _sequential(job) else None)
    per_file, plans, errors = [], [], []
    fast_files = 0
    for f in files:
        p = _norm(f)
        if str(p) in prep["errors"]:
            per_file.append({"file": p.name, "hits": 0, "error": prep["errors"][str(p)]})
            continue
        src = Source.from_dict({**(job.get("source") or {}), "path": str(p)})
        try:
            available = _schema_names(src)
            cols = _scope_columns(scope, params.get("column", ""), job, available)
            if not cols:
                per_file.append({"file": p.name, "hits": 0, "error": "Column not in this file."})
                continue
            need = set(cols) | needed_columns(job, available)
            lf = None
            # cleaned values need not appear in the raw line, so the line scan is off then
            if params.get("linescan", True) and mode in FIND_MODES and not any(norm.values()) \
                    and len(cols) >= LINESCAN_MIN_COLS:
                lf = _line_candidates(src, probe, fold, available, need)
                if lf is not None:
                    fast_files += 1
            if lf is None:
                lf = load_lazy(src, need)
            keys = [_key_expr(pl.col(c).fill_null(""), norm, fold) for c in cols]
            tests = []
            for col in keys:
                if mode == "exact":
                    tests.append(col.is_in(probe))
                elif mode == "starts":
                    tests.append(pl.any_horizontal([col.str.starts_with(v) for v in probe]))
                elif mode == "ends":
                    tests.append(pl.any_horizontal([col.str.ends_with(v) for v in probe]))
                else:
                    tests.append(col.str.contains_any(probe))
            extra = [pl.coalesce([pl.when(t).then(pl.lit(c)) for c, t in zip(cols, tests)]).alias("MATCHED_IN"),
                     pl.lit(p.name).alias("SOURCE_FILE")]
            if key:
                extra.append(pl.coalesce([pl.when(t).then(k) for k, t in zip(keys, tests)]).alias("MATCH_KEY"))
            matched = lf.filter(pl.any_horizontal(tests)).with_columns(extra)
            plans.append({"i": len(per_file), "lf": matched, "cols": cols})
            per_file.append({"file": p.name, "hits": 0})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{p.name} — {brief(exc)}")
            per_file.append({"file": p.name, "hits": 0, "error": brief(exc)})
    return {"ok": True, "needles": needles, "lookup": lookup, "probe": probe, "fold": fold, "norm": norm,
            "mode": mode, "plans": plans, "per_file": per_file, "errors": errors, "fast_files": fast_files}


def find(job: dict, params: dict, on_progress=None) -> dict:
    """Look up specific values across the selected files.

    Exact mode builds a hash set and lets polars probe it — the same cost whether you
    hand it one ticket number or fifty thousand. Every file's probe runs in one
    parallel batch; a second batch only happens for files that overflow the row cap.
    """
    t0 = time.time()
    ctx = _find_plans(job, params, on_progress)
    if not ctx["ok"]:
        return ctx
    needles, lookup, probe, fold, norm = ctx["needles"], ctx["lookup"], ctx["probe"], ctx["fold"], ctx["norm"]
    plans, per_file, errors = ctx["plans"], ctx["per_file"], ctx["errors"]
    probe_set = set(probe)
    limit = int(params.get("limit") or 500)
    want_missing = bool(params.get("missing", True)) and ctx["mode"] == "exact"

    # Pass 1 — limit+1 rows from every file at once. If a file did not fill the cap,
    # its height IS its hit count and its rows are the whole story.
    heads = _collect_many([pl_["lf"].head(limit + 1) for pl_ in plans], _sequential(job))
    overflow = []
    for plan, res in zip(plans, heads):
        if isinstance(res, Exception):
            per_file[plan["i"]]["error"] = brief(res)
            plan["df"] = None
            continue
        plan["df"] = res
        if res.height > limit:
            overflow.append(plan)
        else:
            per_file[plan["i"]]["hits"] = res.height

    # Pass 2 — only the files that overflowed: exact count, plus values for "missing".
    if overflow:
        counts = _collect_many([o["lf"].select(pl.len()) for o in overflow], _sequential(job))
        for o, res in zip(overflow, counts):
            per_file[o["i"]]["hits"] = 0 if isinstance(res, Exception) else int(res.item())
        if want_missing:
            full = _collect_many([o["lf"].select(o["cols"]) for o in overflow], _sequential(job))
            for o, res in zip(overflow, full):
                o["vals"] = None if isinstance(res, Exception) else res

    found: set[str] = set()
    hit_rows: list[list[str]] = []
    header: list[str] = []
    for plan in plans:
        df = plan.get("df")
        if df is None:
            continue
        if want_missing:
            src_df = plan.get("vals") if plan in overflow else df
            if src_df is not None and src_df.height:
                vals = (src_df.select([_key_expr(pl.col(c).fill_null(""), norm, fold).alias(c)
                                       for c in plan["cols"] if c in src_df.columns])
                        .unpivot(value_name="__v").get_column("__v").drop_nulls())
                found |= set(vals.unique().to_list()) & probe_set
        if df.height and len(hit_rows) < limit:
            header = header or df.columns
            room = limit - len(hit_rows)
            aligned = df.select([pl.col(c) if c in df.columns else pl.lit(None).alias(c)
                                 for c in header]) if df.columns != header else df
            hit_rows += [["" if v is None else str(v) for v in r]
                         for r in aligned.head(room).iter_rows()]

    total = sum(x["hits"] for x in per_file)
    missing = [lookup[k] for k in probe if k not in found] if want_missing else []

    return {
        "ok": True, "total": total, "searched": len(needles),
        "files": per_file, "columns": header, "rows": hit_rows,
        "found": len(probe) - len(missing), "missing": missing,
        "capped": total > len(hit_rows), "errors": errors,
        "line_scanned": ctx["fast_files"],
        "elapsed": round(time.time() - t0, 2),
    }


def find_export(job: dict, params: dict, on_progress=None, cancel=None) -> dict:
    """Export matches: every matching row of every ticked file (no row cap), with
    SOURCE_FILE, MATCHED_IN and MATCH_KEY, and the values that were not found — in
    the Output tab's folder and format. A workbook gets a Matches and a Not found
    sheet; CSV / TXT two files; Parquet the matches, and the list in a workbook."""
    t0 = time.time()
    job = apply_params(job)
    out = dict(job.get("output") or {})
    if not out.get("folder"):
        return {"ok": False, "error": "Choose an output folder on the Output tab."}
    ctx = _find_plans(job, params, on_progress, key=True)
    if not ctx["ok"]:
        return ctx
    plans, per_file = ctx["plans"], ctx["per_file"]
    if not plans:
        return {"ok": False, "error": ctx["errors"][0] if ctx["errors"] else "No file could be searched.",
                "files": per_file}
    fmt = (out.get("format") or "xlsx").lower()
    notify = (lambda **k: on_progress(k)) if on_progress else (lambda **k: None)
    stage = _stage_dir()
    written: list[str] = []
    try:
        staged = []
        for n, plan in enumerate(plans, 1):
            _check_cancel(cancel)
            notify(stage="read", file=per_file[plan["i"]]["file"], index=n, total=len(plans))
            dst = stage / f"m{n:05d}.parquet"
            try:
                plan["lf"].sink_parquet(dst, compression="lz4", row_group_size=STAGE_RG)
            except Exception:  # noqa: BLE001
                plan["lf"].collect(engine="streaming").write_parquet(dst, compression="lz4", row_group_size=STAGE_RG)
            per_file[plan["i"]]["hits"] = int(pl.scan_parquet(dst).select(pl.len()).collect().item())
            staged.append(dst)
        both = pl.concat([pl.scan_parquet(x) for x in staged], how="diagonal_relaxed")
        lead = ["SOURCE_FILE", "MATCHED_IN", "MATCH_KEY"]
        both = both.select([*lead, *[c for c in both.collect_schema().names() if c not in lead]])
        total = int(both.select(pl.len()).collect().item())
        missing = []
        if ctx["mode"] == "exact":
            got = set(both.select(pl.col("MATCH_KEY").unique()).collect()["MATCH_KEY"].drop_nulls().to_list())
            missing = [ctx["lookup"][k] for k in ctx["probe"] if k not in got]
        base = _safe_name(out.get("basename") or "lookup") + "_matches"
        miss = {"name": "Not found", "fmts": [],
                "grid": [{"cells": ["NOT_FOUND"], "nums": [None], "kind": "head"}] +
                        [{"cells": [v], "nums": [None], "kind": "data"} for v in missing]}
        notify(stage="write", rows=0, total=total, part=base)
        out_w = {**out, "split": {"by": "none"}}
        if fmt == "xlsx":
            parts = max(1, -(-total // XLSX_MAX_ROWS))
            sheets = [{"name": "Matches" if parts == 1 else f"Matches_{i + 1}",
                       "lf": both.slice(i * XLSX_MAX_ROWS, XLSX_MAX_ROWS),
                       "rows": min(XLSX_MAX_ROWS, total - i * XLSX_MAX_ROWS)} for i in range(parts)]
            path = _out_path(out_w, base, "xlsx")
            write_xlsx_book(path, sheets + ([miss] if ctx["mode"] == "exact" else []), out_w, cancel)
            written.append(str(path))
        else:
            written += write_parts(both, total, out_w, base, fmt, cancel)
            if ctx["mode"] == "exact":
                mfmt = "xlsx" if fmt == "parquet" else fmt
                path = _out_path(out_w, base.replace("_matches", "_not_found"), mfmt)
                if mfmt == "xlsx":
                    write_xlsx_book(path, [miss], out_w, cancel)
                else:
                    _write_grid_csv(miss["grid"], path, out_w)
                written.append(str(path))
        return {"ok": True, "written": written, "rows": total, "files": per_file, "errors": ctx["errors"],
                "searched": len(ctx["needles"]), "missing": missing, "found": len(ctx["probe"]) - len(missing),
                "elapsed": round(time.time() - t0, 2)}
    except Cancelled:
        for w in written:
            try:
                Path(w).unlink()
            except OSError:
                pass
        return {"ok": False, "cancelled": True, "error": "Cancelled — nothing was kept.", "files": per_file}
    except (OutputLocked, ValueError) as exc:
        return {"ok": False, "error": str(exc), "files": per_file}
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def key_list(path: str, column: str = "", sheet: str | None = None, source: dict | None = None) -> dict:
    """Values to look for, from a column of an Excel, CSV or Parquet file: the named
    column, else one that looks like a key (DOC, TICKET, REF, INVOICE, …_NO), else
    the first. Its labels row is found the same way as for any other file."""
    p = _norm(path)
    if not p.exists():
        return {"ok": False, "error": f"File not found: {p}"}
    try:
        src = Source.from_dict({**(source or {}), "path": str(p), "sheet": sheet or None,
                                "auto_header": True, "has_header": True})
        lf = load_lazy(src)
        names = lf.collect_schema().names()
        if not names:
            return {"ok": False, "error": f"No columns in {p.name}"}
        want = (column or "").strip().lower()
        col = next((c for c in names if c.strip().lower() == want), None) if want else None
        col = col or next((c for c in names if re.search(r"doc|ticket|tkt|ref|invoice|key|(^|_)no$|number", c, re.I)),
                          names[0])
        s = lf.select(pl.col(col)).collect()[col].drop_nulls().str.strip_chars()
        s = s.filter(s != "")
        vals = s.to_list()
        return {"ok": True, "file": p.name, "columns": names, "column": col, "count": len(vals),
                "unique": int(s.n_unique()) if len(vals) else 0, "values": vals[:500_000],
                "sheets": sheet_names(str(p))}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": brief(exc)}


def column_stats(job: dict, column: str, scope: str = "active", on_progress=None) -> dict:
    """What a column holds, as read (before filters): rows, blanks, distinct values,
    the 10 most common, and the range when it is all numbers or dates. `scope`
    "active" reads the open file; "all" every ticked file."""
    t0 = time.time()
    files = job.get("files") or []
    if scope != "all":
        files = [job.get("active") or (files[0] if files else "")]
    files = [f for f in files if f]
    if not files or not column:
        return {"ok": False, "error": "Pick a file and a column."}
    parts, skipped = [], []
    for f in files:
        src = Source.from_dict({**(job.get("source") or {}), "path": str(_norm(f))})
        try:
            if column not in _schema_names(src):
                skipped.append(_norm(f).name)
                continue
            parts.append(load_lazy(src, {column}).select(pl.col(column)))
        except Exception as exc:  # noqa: BLE001
            skipped.append(f"{_norm(f).name} ({brief(exc, 80)})")
    if not parts:
        return {"ok": False, "error": f"No file has the column {column}."}
    lf = pl.concat(parts, how="vertical_relaxed")
    c = pl.col(column)
    num = F.clean_number(c)
    st = lf.select(pl.len().alias("rows"), c.null_count().alias("blank"), c.n_unique().alias("distinct"),
                   num.is_not_null().sum().alias("numeric"), num.min().alias("nmin"), num.max().alias("nmax"),
                   num.sum().alias("nsum"), num.mean().alias("nmean"),
                   c.str.len_chars().min().alias("lmin"), c.str.len_chars().max().alias("lmax"),
                   (c.str.contains(r"[/\-.A-Za-z]") & F.parse_date(c).is_not_null()).sum().alias("dates"),
                   F.parse_date(c).min().alias("dmin"), F.parse_date(c).max().alias("dmax"),
                   ).collect(engine="streaming").row(0, named=True)
    filled = st["rows"] - st["blank"]
    distinct = int(st["distinct"]) - (1 if st["blank"] else 0)
    top = (lf.filter(c.is_not_null()).group_by(column).agg(pl.len().alias("n"))
           .sort(["n", column], descending=[True, False]).head(10).collect(engine="streaming"))
    out = {"ok": True, "column": column, "files": len(parts), "skipped": skipped,
           "rows": int(st["rows"]), "blank": int(st["blank"]), "filled": int(filled), "distinct": distinct,
           "unique_key": filled > 0 and distinct == filled,
           "length": [st["lmin"], st["lmax"]] if filled else None,
           "top": [[str(v), int(n)] for v, n in top.iter_rows()],
           "elapsed": round(time.time() - t0, 2)}
    if filled and st["numeric"] == filled:
        out.update(kind="number", min=st["nmin"], max=st["nmax"], sum=st["nsum"], mean=st["nmean"])
    elif filled and st["dates"] == filled:
        out.update(kind="date", min=str(st["dmin"]), max=str(st["dmax"]))
    else:
        out["kind"] = "text"
    return out


# --------------------------------------------------------------------------
# profiles
# --------------------------------------------------------------------------

_PROFILE_DIR: Path | None = None


def profile_dir() -> Path:
    """1. COLSIFT_PROFILES  2. profiles\\ next to the exe  3. the user profile.
    Program Files installs are read-only, so 3 is a real case, not a formality."""
    global _PROFILE_DIR
    if _PROFILE_DIR is not None:
        return _PROFILE_DIR
    env = os.environ.get("COLSIFT_PROFILES")
    for cand in filter(None, (Path(env) if env else None,
                              app_dir() / "profiles",
                              Path.home() / ".colsift" / "profiles")):
        if writable(cand):
            _PROFILE_DIR = cand
            return cand
    raise RuntimeError("Nowhere writable to keep setups — set COLSIFT_PROFILES.")


def save_profile(name: str, job: dict) -> dict:
    safe = re.sub(r"[^A-Za-z0-9 _.()-]", "_", (name or "profile").strip()) or "profile"
    p = profile_dir() / f"{safe}.json"
    payload = {k: v for k, v in job.items() if k != "files"}
    payload["_saved"] = datetime.now().isoformat(timespec="seconds")
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"ok": True, "name": safe, "path": str(p)}


def _profile_files() -> dict[str, Path]:
    """Saved setups by name. 2.0's first cut kept workspaces in profiles\\workspaces;
    they are setups too now, listed alongside (a name saved here wins)."""
    out: dict[str, Path] = {}
    legacy = profile_dir() / "workspaces"
    if legacy.is_dir():
        out.update({p.stem: p for p in legacy.glob("*.json")})
    out.update({p.stem: p for p in profile_dir().glob("*.json")})
    return out


def _groups_in(p: Path) -> int:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return len(d.get("groups") or []) if isinstance(d, dict) and d.get("groups") is not None else 1


def list_profiles() -> list[dict]:
    return sorted(
        ({"name": n, "path": str(p), "groups": _groups_in(p),
          "modified": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")}
         for n, p in _profile_files().items()),
        key=lambda x: x["name"].lower(),
    )


def load_profile(name: str) -> dict:
    """The saved JSON as it is ("job") and as a setup with its groups ("setup")."""
    p = _profile_files().get(name)
    if p is None:
        return {"ok": False, "error": f"No setup named {name}"}
    raw = json.loads(p.read_text(encoding="utf-8"))
    import workspace as W
    return {"ok": True, "job": raw, "setup": W.from_any(raw, name)}


def delete_profile(name: str) -> dict:
    for p in (profile_dir() / f"{name}.json", profile_dir() / "workspaces" / f"{name}.json"):
        if p.exists():
            p.unlink()
    return {"ok": True}


# ---- moving setups between machines -------------------------------------------
# One setup exports as its plain job JSON (so `engine.py --job` still runs it, with
# --folder supplying the files); several export as a bundle that can also carry
# workspaces. Import takes any of those, or a workspace file on its own.

BUNDLE_KIND = "colsift.bundle"
_SETUP_KEYS = {"columns", "source", "filters", "add_columns", "output", "analysis", "summaries"}


def export_profiles(names: list[str], path: str, workspaces: list[str] | None = None) -> dict:
    names = [n for n in names or [] if n]
    wsn = [n for n in workspaces or [] if n]
    if not names and not wsn:
        return {"ok": False, "error": "Nothing picked to export."}
    target = Path(path)
    if len(names) == 1 and not wsn:
        r = load_profile(names[0])
        if not r["ok"]:
            return r
        payload = {**r["job"], "_name": names[0]}
    else:
        payload = {"kind": BUNDLE_KIND, "version": 1, "exported": datetime.now().isoformat(timespec="seconds"),
                   "setups": {}, "workspaces": {}}
        for n in names:
            r = load_profile(n)
            if r["ok"]:
                payload["setups"][n] = r["job"]
        if wsn:
            import workspace as W
            for n in wsn:
                r = W.load(n)
                if r["ok"]:
                    payload["workspaces"][n] = r["workspace"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"ok": True, "path": str(target), "setups": len(names), "workspaces": len(wsn)}


def _free_name(name: str, taken: set[str]) -> str:
    cand, i = name, 2
    while cand.lower() in taken:
        cand = f"{name} ({i})"
        i += 1
    taken.add(cand.lower())
    return cand


def import_profiles(path: str, overwrite: bool = False) -> dict:
    """Read a setup, a bundle or a workspace file into the profiles folder. A name
    already in use gets " (2)" unless overwrite is on."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"Could not read {p.name}: {exc}"}
    if not isinstance(data, dict):
        return {"ok": False, "error": f"{p.name} isn't a ColSift setup file."}
    import workspace as W
    setups: dict[str, dict] = {}
    spaces: dict[str, dict] = {}
    if data.get("kind") == BUNDLE_KIND:
        setups = {str(k): v for k, v in (data.get("setups") or {}).items() if isinstance(v, dict)}
        spaces = {str(k): v for k, v in (data.get("workspaces") or {}).items() if isinstance(v, dict)}
    elif data.get("kind") in (W.WS_KIND, W.SETUP_KIND) or data.get("groups") is not None:
        spaces = {str(data.get("_name") or data.get("name") or p.stem): data}
    elif _SETUP_KEYS & set(data):
        setups = {str(data.get("_name") or p.stem): data}
    else:
        return {"ok": False, "error": f"{p.name} isn't a ColSift setup, bundle or workspace."}
    # everything lands as a setup in the one list; a 2.0 workspace is a setup with groups
    taken = {x["name"].lower() for x in list_profiles()}
    done_s = []
    for name, job in list(setups.items()) + list(spaces.items()):
        job = {k: v for k, v in job.items() if k not in ("_name", "files")}
        nm = name if overwrite else _free_name(re.sub(r"[^A-Za-z0-9 _.()-]", "_", name).strip() or "setup", taken)
        done_s.append(save_profile(nm, job)["name"])
    return {"ok": True, "setups": done_s, "workspaces": []}


# --------------------------------------------------------------------------
# headless
# --------------------------------------------------------------------------

def _cli(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="colsift", description="Extract columns from big extracts.")
    ap.add_argument("--job", help="job JSON file")
    ap.add_argument("--profile", help="saved profile name")
    ap.add_argument("--folder", help="input folder (overrides job files)")
    ap.add_argument("--pattern", default="", help="filename wildcard, e.g. TAX_*.xlsx")
    ap.add_argument("--out", help="output folder override")
    ap.add_argument("--count", action="store_true", help="count matches, write nothing")
    ap.add_argument("--workspace", help="saved workspace name — runs every group, step and report")
    ap.add_argument("--workspace-file", help="workspace JSON file")
    ap.add_argument("--recursive", action="store_true", help="with --folder: include subfolders")
    ap.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                    help="a run parameter's value, e.g. --set PERIOD=2026-09 (repeat for several)")
    a = ap.parse_args(argv)
    given = {}
    for kv in a.set:
        k, sep, v = kv.partition("=")
        if not sep or not k.strip():
            ap.error(f"--set needs NAME=VALUE, got {kv!r}")
        given[k.strip()] = v

    if a.workspace or a.workspace_file:
        import workspace as W
        wargs = (["--workspace", a.workspace] if a.workspace else ["--file", a.workspace_file])
        wargs += (["--folder", a.folder] if a.folder else []) + (["--out", a.out] if a.out else [])
        wargs += ["--recursive"] if a.recursive else []
        return W._cli(wargs)

    if a.job:
        job = json.loads(Path(a.job).read_text(encoding="utf-8"))
    elif a.profile:
        r = load_profile(a.profile)
        if not r["ok"]:
            print(r["error"], file=sys.stderr)
            return 2
        job = r["job"]
    else:
        ap.error("need --job or --profile")

    if job.get("params"):
        vals = param_values(job, given)
        print("parameters: " + ", ".join(f"{k}={v}" for k, v in vals.items()), file=sys.stderr)
        job = apply_params(job, values=vals)
    if job.get("groups") is not None and not a.count:
        # a setup with groups: every group's ColSift work, the combine steps, one export
        import checks as C
        import workspace as W
        ws = W.from_any(job, a.profile or "")
        if a.folder:
            # the folder replaces the files the setup was saved with: groups keep files of
            # the same name, rules re-sort the rest; a lone hand-picked group takes them all
            files = [f["path"] for f in list_folder(a.folder, a.recursive, pattern=a.pattern)["files"]]
            live = [g for g in ws["groups"] if g["enabled"]]
            if len(live) == 1 and (live[0]["match"].get("mode") or "manual") == "manual" and not live[0]["folders"]:
                live[0]["files"] = files
            else:
                ws = W.rebind(ws, files)["workspace"]
        elif ws.get("folders"):
            # the folders the setup was saved with ({PERIOD} filled in): what they hold now
            print("folders: " + "; ".join(d["path"] for d in ws["folders"]), file=sys.stderr)
            ws = W.rebind(ws, W.list_files(ws["folders"]))["workspace"]
        if a.out:
            ws["output"]["folder"] = a.out
        res = W.run_setup(ws, on_progress=lambda p: print(f"  {p}", file=sys.stderr))
        _cli.last = res                      # a scheduled run logs what it wrote
        print(json.dumps(res, indent=2, default=str))
        for line in C.log_lines(res.get("checks") or [])[1:]:
            print(line, file=sys.stderr)
        # 3: a check stopped the run, so a scheduled script can tell it from a failure
        return 0 if res.get("ok") else 3 if res.get("stopped") else 1
    if job.get("groups") is not None:        # --count on a setup: its first group
        import workspace as W
        ws = W.from_any(job)
        job = W.group_job(ws, ws["groups"][0])

    if a.folder:
        job["files"] = [f["path"] for f in list_folder(a.folder, a.recursive, pattern=a.pattern)["files"]]
        rule = job.get("match") or {}
        if not a.pattern and (rule.get("mode") or "manual") != "manual":
            import workspace as W        # the setup's own file rule picks its files
            job["files"] = [f for f in job["files"] if W.match_rule(
                f, rule, W._file_columns(f, job) if rule.get("mode") == "layout" else None, job)]
            print(f"{len(job['files'])} file(s) match the setup's rule ({rule.get('mode')}: {rule.get('value')})",
                  file=sys.stderr)
    if a.out:
        job.setdefault("output", {})["folder"] = a.out

    if a.count:
        print("filters:", describe_filters(job.get("filters")), file=sys.stderr)
        r = count_rows(job)
        print(json.dumps(r, indent=2))
        return 0

    res = run(job, on_progress=lambda p: print(f"  {p}", file=sys.stderr))
    _cli.last = res
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))


# --------------------------------------------------------------------------
# peek every ticked file — layout check before a batch runs
# --------------------------------------------------------------------------

def peek_all(files: list[str], source: dict | None, rows: int = 5, reference: list[str] | None = None) -> dict:
    ref = [c for c in (reference or []) if c]
    out = []
    for f in files:
        p = _norm(f)
        item: dict[str, Any] = {"file": p.name, "path": str(p), "kind": file_kind(p)}
        try:
            st = p.stat()
            item["size_h"] = human_size(st.st_size)
            src = Source.from_dict({**(source or {}), "path": str(p)}).resolved()
            names = _schema_names(src)
            pk = _peek_cached(str(p), src.encoding, src.sheet)
            top = (src.header_row if src.has_header else 0) + src.skip_after_header
            if is_parquet(p):                     # the row count is in the file's footer
                data = [list(r) for r in (pk.get("cells") or [])[1:1 + rows]]
                item["rows_est"] = max(0, int(pk.get("rows_est") or 1) - 1)
                item["rows_exact"] = True
            elif is_excel(p):
                data = [list(r) for r in (pk.get("cells") or [])[top:top + rows]]
                cached = _cached_sheet(p, src.sheet)
                if cached is not None:
                    item["rows_est"] = max(0, pl.scan_parquet(cached).select(pl.len()).collect().item() - top)
                    item["rows_exact"] = True
                else:
                    est = pk.get("rows_est")
                    item["rows_est"] = None if est is None else max(0, est - top + (1 if src.has_header else 0) - 1)
                    item["rows_exact"] = False
            else:
                sep, lines = resolve_delim(src.delimiter), pk.get("lines") or []
                data = [next(_csv.reader([ln], delimiter=sep, quotechar=src.quote_char or '"')) if ln else []
                        for ln in lines[top:top + rows]]
                body = lines[top:]
                avg = sum(len(x) + 1 for x in body) / len(body) if body else 0
                item["rows_est"] = max(0, int(st.st_size / avg) - top) if avg else None
                item["rows_exact"] = False
                item["delimiter"] = src.delimiter
            item.update(ok=True, header_row=src.header_row if src.has_header else None, columns=names,
                        rows=[["" if v is None else str(v) for v in r] for r in data])
            if ref:
                have, want = set(names), set(ref)
                item["missing"] = [c for c in ref if c not in have]
                item["extra"] = [c for c in names if c not in want]
        except Exception as exc:  # noqa: BLE001
            item.update(ok=False, error=brief(exc))
        out.append(item)
    return {"ok": True, "files": out}
