"""Drive the real interface in a browser, end to end.

    python tests/ui_smoke.py [--shots DIR] [--only folders,dash,...] [--headed]

Starts devserver.py on a private port with private setups and cache folders, builds
a small month of extracts in two folders, and walks through the features a person
uses: folders, groups, columns and filters per group, combine steps, relationships,
dashboards (one per table and the overview across tables), the run, setups.
Screenshots of each stage go to --shots. Not part of pytest: it needs Chromium.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from conftest import write_codes, write_refunds, write_sales  # noqa: E402

TOKEN = "test-token"
CHROME = os.environ.get("COLSIFT_CHROME", "/opt/pw-browsers/chromium")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_data(tmp: Path) -> dict:
    jan, feb = tmp / "data" / "jan", tmp / "data" / "feb"
    jan.mkdir(parents=True)
    feb.mkdir(parents=True)
    write_sales(jan / "sales_JAN.csv", 1)
    write_sales(feb / "sales_FEB.csv", 2, start=36)
    write_codes(jan / "codes.xlsx")
    write_refunds(feb / "refunds_FEB.txt")
    return {"jan": jan, "feb": feb, "out": tmp / "out"}


class UI:
    def __init__(self, page, shots: Path | None):
        self.page = page
        self.shots = shots
        self.n = 0
        self.answers: list[str] = []          # what the next prompt() dialogs are answered with

    def on_dialog(self, dlg) -> None:
        if dlg.type == "prompt" and self.answers:
            dlg.accept(self.answers.pop(0))
        else:
            dlg.accept()                       # confirm() and prompt() answer yes / the suggestion

    def shot(self, name: str) -> None:
        if self.shots:
            self.n += 1
            self.page.screenshot(path=str(self.shots / f"{self.n:02d}_{name}.png"))

    def js(self, expr: str):
        return self.page.evaluate(expr)

    def msg(self) -> str:
        return self.page.inner_text("#msg")

    def wait_msg(self, text: str, timeout: int = 30000) -> None:
        self.page.wait_for_function(f"document.querySelector('#msg').textContent.includes({json.dumps(text)})",
                                    timeout=timeout)

    def then(self, text: str, action) -> None:
        """Do something and wait until the status line says `text` (the line is reset first)."""
        self.js("document.querySelector('#msg').textContent = ''")
        action()
        self.wait_msg(text)

    def tab(self, p: str) -> None:
        """A tab, through its module (Extract, Analytics, Data, PDF) when that isn't open."""
        mod = self.js(f"PANE_MOD[{json.dumps(p)}]")
        if self.js("S.mod") != mod or mod in ("analytics", "pdf"):
            self.page.click(f"#modBar [data-m={mod}]")
        if mod in ("extract", "data"):
            self.page.click(f"button.tab[data-p={p}]")

    def folders(self, *paths) -> None:
        """What Browse / ＋ would do, minus the native dialog the browser can't show."""
        self.js(f"setFolders({json.dumps([str(p) for p in paths])}); refreshFiles()")
        self.page.wait_for_function("S.files.length > 0 && !document.querySelector('#msg').textContent.includes('Loading')")
        self.page.wait_for_timeout(300)

    def files_shown(self) -> list[str]:
        return self.js("[...document.querySelectorAll('#filelist .file .nm')].map(e => e.textContent)")


# --------------------------------------------------------------------------
# sections
# --------------------------------------------------------------------------

def folders_and_loading(ui: UI, d: dict) -> None:
    page = ui.page
    ui.folders(d["jan"])
    page.wait_for_selector("#filelist .file")
    assert sorted(ui.files_shown()) == ["codes.xlsx", "sales_JAN.csv"], ui.files_shown()
    assert page.locator("#filelist .fold").count() == 0, "one folder, one group: the plain list"
    # ＋ another folder: the list turns into folders, closed until clicked
    ui.js(f"setFolders([...S.folders.map(f => f.path), {json.dumps(str(d['feb']))}]); refreshFiles()")
    page.wait_for_function("S.files.length === 4")
    page.wait_for_selector("#filelist .fold")
    assert page.locator("#filelist .fold").count() == 2
    assert ui.js("S.sel.size") == 4, "files of a newly added folder are ticked for the one group"
    page.click("#filelist .fold:nth-child(1) .fnm")          # collapse jan, if open
    ui.js("S.foldOpen = {}; drawFiles()")
    assert ui.files_shown() == [], "several folders: shown at folder level"
    page.click(f"#filelist .fold[data-fold='{d['feb']}'] .fnm")
    assert sorted(ui.files_shown()) == ["refunds_FEB.txt", "sales_FEB.csv"]
    ui.shot("folders")
    # untick February's folder for the group with its folder checkbox
    page.click(f"#filelist .fold[data-fold='{d['feb']}'] input[data-fchk]")
    assert ui.js("S.sel.size") == 2
    page.click(f"#filelist .fold[data-fold='{d['feb']}'] input[data-fchk]")
    assert ui.js("S.sel.size") == 4

    # a second group, with February's folder given to it
    page.click("#groupBar [data-gmenu]")
    page.click("#groupBar [data-gadd=blank]")
    page.wait_for_selector("#groupBar .gchip.on:has-text('Group 2')")
    page.select_option(f"#filelist .fold[data-fold='{d['feb']}'] select[data-fgroup]", label="→ Group 2")
    ui.wait_msg("now belongs to")
    files2 = ui.js("WS.groups[1].files.map(p => p.split(/[\\\\/]/).pop()).sort()")
    assert files2 == ["refunds_FEB.txt", "sales_FEB.csv"], files2
    assert ui.js("WS.groups[1].folders.length") == 1
    ui.shot("folder_to_group")

    # save; then open only January and load it: nothing from February may appear
    page.fill("#profileName", "Two folders")
    ui.then("Saved", lambda: page.click("#saveProfile"))
    saved = json.loads((Path(os.environ["COLSIFT_PROFILES"]) / "Two folders.json").read_text())
    assert [x["path"] for x in saved["folders"]] == [str(d["jan"]), str(d["feb"])], saved.get("folders")
    ui.then("New setup", lambda: page.click("#newProfile"))
    ui.folders(d["jan"])
    assert sorted(ui.files_shown()) == ["codes.xlsx", "sales_JAN.csv"]
    page.select_option("#profileList", "Two folders")
    ui.then("Loaded", lambda: page.click("#loadProfile"))
    # the folder tied to Group 2 is part of the setup, so it opens with it
    page.wait_for_function("S.folders.length === 2")
    listed = set(ui.js("S.files.map(f => f.path)"))
    assert all(p in listed for g in ui.js("WS.groups.map(g => g.files)") for p in g), "no file outside the open folders"
    assert len(listed) == 4

    # a setup saved with files from a folder that isn't open: they are left out, and said so
    ui.js("WS.groups[1].folders = []; S.foldOpen = {}")
    page.fill("#profileName", "Loose")
    ui.then("Saved", lambda: page.click("#saveProfile"))
    ui.then("New setup", lambda: page.click("#newProfile"))
    ui.folders(d["jan"])
    page.select_option("#profileList", "Loose")
    ui.then("Loaded", lambda: page.click("#loadProfile"))
    assert sorted(ui.files_shown()) == ["codes.xlsx", "sales_JAN.csv"], ui.files_shown()
    assert ui.js("S.files.length") == 2, "a loaded setup never adds files that aren't in the open folders"
    said = ui.msg().lower()          # the file list's note, or the load's own line after it
    assert any(x in said for x in ("not in these folders", "not found here", "not in the open folders")), ui.msg()
    ui.shot("loaded_without_stale_files")
    # ＋ February brings the saved assignments back
    ui.js(f"setFolders([...S.folders.map(f => f.path), {json.dumps(str(d['feb']))}]); refreshFiles()")
    page.wait_for_function("S.files.length === 4")
    page.wait_for_function("WS.groups[1].files.length === 2")


def new_setup(ui: UI) -> None:
    """New: a fresh setup object. Waited for by the setup itself — a file read finishing
    meanwhile can replace the "New setup" status line before it is seen."""
    page = ui.page
    ui.js("window.__ws_before = WS")
    page.click("#newProfile")
    page.wait_for_function("WS !== window.__ws_before && !WS.name && WS.groups.length === 1 && !S.busy")
    page.wait_for_timeout(300)


def group_card(ui: UI, n: int, name: str, mode: str = "", value: str = "") -> None:
    """Name group n on the Combine tab and give it a file rule."""
    page = ui.page
    card = f"#wsGroups .gcard:nth-child({n})"
    page.fill(f"{card} input[data-k=name]", name)
    page.dispatch_event(f"{card} input[data-k=name]", "change")
    if mode:
        page.select_option(f"{card} select[data-k=mode]", mode)
        page.fill(f"{card} input[data-k=value]", value)
        page.dispatch_event(f"{card} input[data-k=value]", "input")
        page.dispatch_event(f"{card} input[data-k=value]", "change")


def three_groups(ui: UI, d: dict) -> None:
    """Sales (sales_*), Codes (.xlsx), Refunds (refund…) sorted by their rules, Sales
    keeping three columns with AMOUNT > 300."""
    page = ui.page
    new_setup(ui)
    ui.folders(d["jan"], d["feb"])
    ui.tab("ws")
    group_card(ui, 1, "Sales", "pattern", "sales_*")
    for name, mode, value in (("Codes", "ext", ".xlsx"), ("Refunds", "contains", "refund")):
        page.click("#groupBar [data-gmenu]")
        page.click("#groupBar [data-gadd=blank]")
        n = ui.js("WS.groups.length")
        page.wait_for_selector(f"#wsGroups .gcard:nth-child({n})")
        group_card(ui, n, name, mode, value)
    ui.then("Sorted", lambda: page.click("#wsAuto"))
    got = ui.js("Object.fromEntries(WS.groups.map(g => [g.name, g.files.map(p => p.split(/[\\\\/]/).pop()).sort()]))")
    assert got == {"Sales": ["sales_FEB.csv", "sales_JAN.csv"], "Codes": ["codes.xlsx"], "Refunds": ["refunds_FEB.txt"]}, got
    ui.js("switchGroup(WS.groups[0].id)")
    page.wait_for_function("document.querySelector('#peekFile').textContent.startsWith('sales_')")
    page.wait_for_function("S.allCols.length === 5")
    ui.tab("cols")
    page.click("#cNone")
    for c in ("DOC_NO", "TAX_CODE", "AMOUNT"):
        page.locator(f"#collist .col:has(.nm:text-is('{c}')) input[data-k=inc]").check()
    ui.tab("filt")
    page.click("#rules .qg.root > .gh [data-k=addrule]")
    page.select_option("#rules .rule select[data-k=col]", "AMOUNT")
    page.select_option("#rules .rule select[data-k=op]", "gt")
    page.fill("#rules .rule input[data-k=val]", "300")
    page.dispatch_event("#rules .rule input[data-k=val]", "input")
    ui.js("syncBack(); wsSchemaRefresh(true)")
    page.wait_for_function("(S.wsSchema?.tables || []).length === 3")


def add_visual(ui: UI, q: str) -> None:
    """＋ Add visual ▾, then the kind."""
    ui.page.click("#anAddBtn")
    ui.page.click(f"#anAddMenu [data-q={q}]")


def kpi_value(ui: UI, table: str) -> float:
    return ui.js(f"""(() => {{ const it = AT().analysis.items.find(i => i.kind === 'kpi' && i.table === {json.dumps(table)});
        const r = (S.anData?.items || []).find(x => x.id === it.id); return r.table.rows[0].nums.slice(-1)[0]; }})()""")


def overview_dashboard(ui: UI, d: dict) -> None:
    page = ui.page
    three_groups(ui, d)
    ui.tab("anal")
    page.select_option("#anSource", "o:")
    page.wait_for_selector("#anAddFrom", state="visible")
    for table, q in (("Sales", "kpi"), ("Refunds", "kpi"), ("Sales", "slicer")):
        page.select_option("#anAddFrom", table)
        ui.then("Analysis ready", lambda q=q: add_visual(ui, q))
    assert ui.js("AT().analysis.items.map(i => i.table)") == ["Sales", "Refunds", "Sales"]
    assert page.locator("#anCards .srcchip").all_inner_texts() == ["Sales", "Refunds", "Sales"]
    assert abs(kpi_value(ui, "Refunds") - (-59.75)) < 1e-6
    ui.shot("overview")
    # a slicer on Sales' TAX_CODE narrows the Refunds card too — Refunds has TAX_CODE as well
    ui.then("Analysis ready", lambda: page.locator("#anCards .slicer label:has-text('YQ') input").check())
    assert abs(kpi_value(ui, "Refunds") - (-47.25)) < 1e-6
    ui.shot("overview_sliced")
    # the card editor says which table it reads, and can switch it
    page.locator("#anCards .card.item").nth(1).locator("[data-act=edit]").click()
    assert page.locator("#anCards select[data-f=table]").input_value() == "Refunds"
    page.locator("#anCards .card.item").nth(1).locator("[data-act=edit]").click()
    page.wait_for_timeout(600)

    # Run all dashboards: every file, every dashboard, nothing written
    ui.then("worked out over every file", lambda: page.click("#anRunDash"))
    assert ui.js("document.querySelector('#anMode').textContent") == "Every file"
    assert not d["out"].exists()

    # a run that hands its dashboards back, with the Overview in the workbook
    page.click("#anExportBtn")
    page.check("#anExport")
    ui.tab("out")
    page.fill("#outFolder", str(d["out"]))
    page.dispatch_event("#outFolder", "change")
    page.select_option("#outFormat", "xlsx")
    page.dispatch_event("#outFormat", "change")
    page.check("#runDash")
    ui.then("Dashboards refreshed from the run", lambda: page.click("#btnRun"))
    page.wait_for_selector("#p-anal.on")
    assert "the run" in page.inner_text("#anNote"), page.inner_text("#anNote")
    import openpyxl
    book = next(d["out"].glob("*.xlsx"))
    wb = openpyxl.load_workbook(book)
    assert {"Sales", "Codes", "Refunds", "Overview"} <= set(wb.sheetnames), wb.sheetnames
    assert ui.page.inner_text("#memInfo").startswith("Memory ")
    ui.shot("after_run")


def duplicates_across_files(ui: UI, d: dict) -> None:
    """The Filters tab's duplicates card: a key, keep only keys in several files, counts."""
    page = ui.page
    new_setup(ui)
    jan, feb = d["jan"].parent / "dup_jan", d["jan"].parent / "dup_feb"
    for p, body in ((jan, "DOC_NO,AMOUNT\nA1,10\nA2,20\n"), (feb, "DOC_NO,AMOUNT\nA2,21\nA3,30\n")):
        p.mkdir(exist_ok=True)
        (p / f"{p.name}.csv").write_text(body, encoding="utf-8")
    ui.folders(jan, feb)
    page.wait_for_function("S.allCols.length === 2")
    ui.tab("filt")
    page.select_option("#dupAdd", "DOC_NO")
    page.select_option("#dupKeep", "files")
    page.check("#dupCount")
    page.check("#dupFiles")
    assert "Preview looks within the first file" in page.inner_text("#dupNote")
    ui.tab("out")
    page.fill("#outFolder", str(d["out"] / "dups"))
    page.dispatch_event("#outFolder", "change")
    page.select_option("#outFormat", "csv")
    page.dispatch_event("#outFormat", "change")
    page.uncheck("#runDash")
    ui.then("Done", lambda: page.click("#btnRun"))
    out = next((d["out"] / "dups").glob("*.csv")).read_text(encoding="utf-8").split()
    assert out == ["DOC_NO,AMOUNT,DUP_COUNT,DUP_FILES", "A2,20,2,2", "A2,21,2,2"], out
    ui.shot("duplicates")


def parameters(ui: UI, d: dict) -> None:
    """{MONTH} in the folder and the output, {PERIOD} from today, one asked at the run."""
    import datetime as dt
    page = ui.page
    new_setup(ui)
    ui.tab("out")
    page.click("#paramAdd")                                   # PERIOD: last month, yyyy-mm
    page.click("#paramAdd")                                   # MONTH: a fixed value
    page.wait_for_selector("#paramRows [data-pi='1']")
    assert ui.js("WS.params.map(p => p.name)") == ["PERIOD", "MONTH"]
    row = "#paramRows [data-pi='1']"
    page.fill(f"{row} input[data-pk=value]", "jan")
    page.dispatch_event(f"{row} input[data-pk=value]", "change")
    page.wait_for_function("S.paramValues.MONTH === 'jan'")
    today = dt.date.today()
    last = (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    assert ui.js("S.paramValues.PERIOD") == last
    assert page.inner_text("#paramRows [data-pi='0'] .chip2") == f"= {last}"

    tpl = str(d["jan"].parent / "{MONTH}")
    ui.folders(tpl)
    assert ui.js("S.folders[0].path") == str(d["jan"]) and ui.js("S.folders[0].tpl") == tpl
    assert sorted(ui.files_shown()) == ["codes.xlsx", "sales_JAN.csv"], ui.files_shown()
    # another month: the same setup now reads February's folder
    page.fill(f"{row} input[data-pk=value]", "feb")
    page.dispatch_event(f"{row} input[data-pk=value]", "change")
    page.wait_for_function("S.folders[0] && S.folders[0].path.endsWith('feb') && S.files.length === 2 && "
                           "S.files.every(f => /FEB/.test(f.name))")
    ui.shot("parameters")

    # asked at each run, used in the output folder and name
    page.select_option(f"{row} select[data-pk=mode]", "ask")
    page.wait_for_function("WS.params[1].mode === 'ask'")
    page.fill("#outFolder", str(d["out"] / "p_{MONTH}"))
    page.dispatch_event("#outFolder", "change")
    page.fill("#outName", "report_{PERIOD}")
    page.dispatch_event("#outName", "change")
    page.select_option("#outFormat", "csv")
    page.dispatch_event("#outFormat", "change")
    page.uncheck("#runDash")
    ui.answers = ["feb"]
    ui.then("Done", lambda: page.click("#btnRun"))
    assert ui.answers == [], "the run asked for {MONTH}"
    # every run leaves a report beside the run history, linked from the result
    rep = Path(page.get_attribute("#runResults [data-openf]", "data-openf"))
    html = rep.read_text(encoding="utf-8")
    assert rep.exists() and "Run report" in html and "by hand" in html and "{MONTH}" in html and "feb" in html
    written = sorted(x.name for x in (d["out"] / "p_feb").iterdir())
    assert written and all(n.startswith(f"report_{last}") for n in written), written

    # saved as written: the folder keeps {MONTH}, the parameters travel with the setup
    page.fill("#profileName", "Monthly")
    ui.then("Saved", lambda: page.click("#saveProfile"))
    saved = json.loads((Path(os.environ["COLSIFT_PROFILES"]) / "Monthly.json").read_text())
    assert [x["path"] for x in saved["folders"]] == [tpl], saved["folders"]
    assert [p["name"] for p in saved["params"]] == ["PERIOD", "MONTH"]
    assert saved["output"]["folder"].endswith("p_{MONTH}")
    ui.then("New setup", lambda: page.click("#newProfile"))
    assert ui.js("WS.params.length") == 0
    page.select_option("#profileList", "Monthly")
    ui.then("Loaded", lambda: page.click("#loadProfile"))
    assert ui.js("WS.params.map(p => p.name)") == ["PERIOD", "MONTH"]


def run_checks(ui: UI, d: dict) -> None:
    """Checks on the Output tab: Check now, a Stop check that writes nothing, then as a warning."""
    page = ui.page
    three_groups(ui, d)
    ui.tab("out")
    out = d["out"] / "checked"
    page.fill("#outFolder", str(out))
    page.dispatch_event("#outFolder", "change")
    page.select_option("#outFormat", "xlsx")
    page.dispatch_event("#outFormat", "change")
    page.uncheck("#runDash")
    page.click("#checkAdd")                                   # Sales has at least 1 row
    page.click("#checkAdd")
    r1 = "#checkRows [data-ci='1']"
    page.select_option(f"{r1} select[data-ck=kind]", "found")
    page.select_option(f"{r1} select[data-ck=table]", "Sales")
    page.select_option(f"{r1} select[data-ck=col]", "TAX_CODE")
    page.select_option(f"{r1} select[data-ck=table2]", "Codes")
    assert ui.js("WS.checks.map(c => [c.kind, c.table, (c.cols || []).join(), c.table2 || ''])") == \
        [["rows", "Sales", "", ""], ["found", "Sales", "TAX_CODE", "Codes"]]
    ui.then("Checks: 1 pass, 1 fail", lambda: page.click("#checkNow"))
    assert "a run now would write nothing" in ui.msg()
    assert page.inner_text("#checkRows [data-ci='0'] .ckres").startswith("✓")
    assert "ZR" in page.inner_text(f"{r1} .ckres"), page.inner_text(f"{r1} .ckres")
    ui.shot("checks")
    assert not out.exists(), "Check now writes nothing"

    ui.then("Stopped before writing", lambda: page.click("#btnRun"))
    assert not out.exists() or not any(out.iterdir())
    assert "Checks — 1 of 2 pass" in page.inner_text("#runResults")
    ui.shot("checks_stopped")

    ui.tab("out")
    page.select_option(f"{r1} select[data-ck=on_fail]", "warn")
    ui.then("1 check warned", lambda: page.click("#btnRun"))
    import openpyxl
    wb = openpyxl.load_workbook(next(out.glob("*.xlsx")))
    rows = list(wb["Checks"].iter_rows(values_only=True))
    assert [r[2] for r in rows[1:]] == ["PASS", "FAIL (warning)"], rows

    page.fill("#profileName", "Checked")
    ui.then("Saved", lambda: page.click("#saveProfile"))
    ui.then("New setup", lambda: page.click("#newProfile"))
    assert ui.js("WS.checks.length") == 0
    page.select_option("#profileList", "Checked")
    ui.then("Loaded", lambda: page.click("#loadProfile"))
    assert ui.js("WS.checks.map(c => c.on_fail)") == ["stop", "warn"]


def parquet_and_lookup(ui: UI, d: dict) -> None:
    """A Parquet source, column stats, Convert to Parquet, Parquet output, and Find with
    a list from a file, cleaned keys and Export every match."""
    import polars as pl
    page = ui.page
    new_setup(ui)
    src = d["jan"].parent / "pq_src"
    src.mkdir(exist_ok=True)
    pl.DataFrame({"DOC_NO": ["000123", "000456", "000789"], "AMOUNT": [10.5, 20.0, 30.25],
                  "TAX_CODE": ["YQ", "XT", "YQ"]}).write_parquet(src / "tickets.parquet")
    (src / "more.csv").write_text("DOC_NO,AMOUNT,TAX_CODE\n000999,5,YR\n", encoding="utf-8")
    (d["jan"].parent / "wanted.csv").write_text("Ticket\n123\n999\n555\n", encoding="utf-8")
    ui.folders(src)
    assert sorted(ui.files_shown()) == ["more.csv", "tickets.parquet"], ui.files_shown()
    page.click("#filelist .file:has(.nm:text-is('tickets.parquet'))")
    page.wait_for_function("S.allCols.length === 3 && S.active && S.active.endsWith('tickets.parquet')")
    # the preview and the dashboard read the file clicked, not the first one ticked (more.csv)
    page.click("#btnPreview")
    page.wait_for_function("document.querySelector('#resInfo').textContent.includes('tickets.parquet')")
    assert "3 rows" in page.inner_text("#resInfo"), page.inner_text("#resInfo")
    ui.tab("anal")
    # the dashboard reads a sample: the first rows of each ticked file, the clicked one first
    ui.then("Analysis ready — the first 100 rows of each of 2 files", lambda: add_visual(ui, "kpi"))
    assert ui.js("document.querySelector('#anMode').textContent") == "Sample · 100 rows per file"
    ui.tab("cols")
    page.click("#collist .col:has(.nm:text-is('AMOUNT')) [data-k=stats]")
    page.wait_for_selector("#colStats .cs-range")
    assert page.inner_text("#colStats .cs-range").startswith("Min 10.5"), page.inner_text("#colStats")
    page.click("#colStatsAll")
    page.wait_for_function("document.querySelector('#colStats .cs-sum')?.textContent.startsWith('4 rows in 2 files')")
    ui.shot("column_stats")

    out = d["out"] / "pq"
    ui.tab("out")
    page.fill("#outFolder", str(out))
    page.dispatch_event("#outFolder", "change")
    ui.tab("conv")
    ui.then("Converted", lambda: page.click("#pqConvert"))
    assert (out / "more.parquet").exists() and not (out / "tickets.parquet").exists()
    assert "skipped" in page.inner_text("#dmResults")
    ui.tab("out")
    page.select_option("#outFormat", "parquet")
    page.dispatch_event("#outFormat", "change")
    assert not page.is_visible("#txtOpts")
    page.uncheck("#runDash")
    ui.then("Done", lambda: page.click("#btnRun"))
    got = pl.read_parquet(next(out.glob("extract*.parquet")))
    assert got.height == 4 and got.schema["AMOUNT"] == pl.Float64 and got.schema["DOC_NO"] == pl.String

    ui.tab("find")
    ui.js(f"loadKeyFile({json.dumps(str(d['jan'].parent / 'wanted.csv'))})")
    page.wait_for_function("document.querySelector('#findVals').value.split('\\n').length === 3")
    assert page.inner_text("#findListInfo").startswith("3 values")
    page.select_option("#findScope", "column")
    page.wait_for_timeout(200)
    page.select_option("#findCol", "DOC_NO")
    page.check("#findZeros")
    ui.then("hits", lambda: page.click("#doFind"))
    assert "1 of 3 not found" in page.inner_text("#findMissBox"), page.inner_text("#findMissBox")
    ui.js("S.output.format = 'xlsx'")
    ui.then("Exported 2 matching rows", lambda: page.click("#findExport"))
    assert (out / "extract_matches.xlsx").exists()
    page.select_option("#findFmt", "parquet")
    ui.then("Exported 2 matching rows", lambda: page.click("#findExport"))
    pq = list(out.glob("extract_matches*.parquet"))
    assert pq and pl.read_parquet(pq[0]).height == 2, pq
    ui.shot("find_export")


def studio_visual(ui: UI, d: dict) -> None:
    """A Studio card: measures over the dashboard's rows, a bar list bound to a column,
    the designer opening over the window and saving back, slicers narrowing it."""
    page = ui.page
    new_setup(ui)
    src = d["jan"].parent / "studio_src"
    src.mkdir(exist_ok=True)
    (src / "sales_JAN.csv").write_bytes((d["jan"] / "sales_JAN.csv").read_bytes())
    ui.folders(src)
    page.wait_for_function("S.allCols.length === 5")
    ui.tab("anal")
    ui.then("Analysis ready", lambda: add_visual(ui, "slicer"))
    ui.then("Analysis ready", lambda: add_visual(ui, "studio"))
    card = "#anCards .card.item:nth-child(2)"
    frame = page.frame_locator(f"{card} iframe.msv")
    total = sum(35.5 + (k * 37) % 900 for k in range(36))
    frame.locator(".ms-kv").first.wait_for()
    assert frame.locator(".ms-kv").first.inner_text() == f"{total:,.0f}", frame.locator(".ms-kv").first.inner_text()
    assert frame.locator(".ms-kv").nth(1).inner_text() == "36"
    assert frame.locator("text=YQ").count() >= 1, "the bar list draws a row per TAX_CODE"
    ui.shot("studio_card")
    # a slicer narrows the Studio card like any other
    ui.then("Analysis ready", lambda: page.locator("#anCards .slicer label:has-text('YQ') input").check())
    page.wait_for_function("""() => { const f = document.querySelector('#anCards iframe.msv');
        return f && f.contentDocument && [...f.contentDocument.querySelectorAll('.ms-kv')].some(x => x.textContent === '9'); }""")
    # bindings: rename a measure, and the design's references show what is not set
    page.locator(f"{card} [data-act=edit]").click()
    page.wait_for_selector(f"{card} [data-f=mname]")
    assert page.locator(f"{card} [data-bid] select[data-f=mscol]").input_value() == "TAX_CODE"
    page.locator(f"{card} [data-act=edit]").click()
    # the designer opens over the window, shows the real numbers, and saves back
    page.locator(f"{card} [data-act=msedit]").first.click()
    page.wait_for_selector("#msEd", state="visible")
    ed = page.frame_locator("#msEdFrame")
    ed.locator(".top .acts button:has-text('Use in ColSift')").wait_for()
    pv = ed.frame_locator("#pv")
    pv.locator(".ms-kv").first.wait_for()
    assert pv.locator(".ms-kv").nth(1).inner_text() == "9", "the designer previews the dashboard's numbers"
    ui.shot("studio_designer")
    ui.then("Studio visual saved", lambda: ed.locator(".top .acts button:has-text('Use in ColSift')").click())
    assert not page.is_visible("#msEd")
    ui.then("DAX copied", lambda: page.evaluate("msCopyDax(AT().analysis.items.find(x => x.kind === 'studio'))"))
    # the visual as a web page, with the numbers on screen (the YQ slice)
    page.locator(f"{card} [data-act=cmenu]").click()
    page.locator(f"{card} [data-act=mshtml]").click()
    # the file, not the status line: the refresh the designer's save asked for can
    # replace "Saved … as a web page" a few milliseconds later
    saved_dir = Path(os.environ["COLSIFT_SAVED"])
    for _ in range(300):
        if saved_dir.exists() and list(saved_dir.glob("*.html")):
            break
        time.sleep(0.1)
    saved_page = next(saved_dir.glob("*.html")).read_text(encoding="utf-8")
    assert saved_page.count("<iframe") == 1 and "3,281" in saved_page and "ms-kv" in saved_page
    # the preview pages through the file
    ui.tab("res")
    page.fill("#prevRows", "10")
    page.click("#doPreview")
    page.wait_for_function("document.querySelector('#resInfo').textContent.startsWith('Rows 1–10')")
    page.click("#prevNext")
    page.wait_for_function("document.querySelector('#resInfo').textContent.startsWith('Rows 11–20')")
    assert not page.is_disabled("#prevBack")
    page.fill("#prevRows", "200")
    ui.tab("anal")
    # saved with the setup, drawn again after loading it
    page.fill("#profileName", "Studio")
    ui.then("Saved", lambda: page.click("#saveProfile"))
    saved = json.loads((Path(os.environ["COLSIFT_PROFILES"]) / "Studio.json").read_text())
    items = saved["groups"][0]["setup"]["analysis"]["items"]
    st = next(x for x in items if x["kind"] == "studio")
    assert st["project"]["blocks"] and [m["name"] for m in st["measures"]] == ["Total AMOUNT", "Rows"]
    ui.then("New setup", lambda: page.click("#newProfile"))
    page.select_option("#profileList", "Studio")
    ui.then("Loaded", lambda: page.click("#loadProfile"))
    ui.tab("anal")
    page.wait_for_function("""() => { const f = document.querySelector('#anCards iframe.msv');
        return f && f.contentDocument && f.contentDocument.querySelectorAll('.ms-kv').length >= 2; }""", timeout=60000)


def dashboard_basics(ui: UI, d: dict) -> None:
    """The dashboard as a newcomer meets it: a suggested layout from the columns, the
    sample badge and its size, every file on request, and each card's ⋯ menu and editor."""
    page = ui.page
    new_setup(ui)
    src = d["jan"].parent / "basics_src"
    src.mkdir(exist_ok=True)
    (src / "sales_JAN.csv").write_bytes((d["jan"] / "sales_JAN.csv").read_bytes())
    ui.folders(src)
    page.wait_for_function("S.allCols.length === 5")
    ui.tab("anal")
    page.wait_for_selector("#anCards .anempty [data-sug]")
    ui.wait_msg("Analysis ready")
    ui.then("Analysis ready", lambda: page.click("#anCards .anempty [data-sug]"))
    kinds = ui.js("AT().analysis.items.map(i => [i.kind, i.chart || '', (i.by || {}).column || ''])")
    assert kinds == [["slicer", "", "TAX_CODE"], ["kpi", "", ""], ["kpi", "", ""], ["breakdown", "bar", "TAX_CODE"],
                     ["trend", "line", "ISSUE_DATE"], ["breakdown", "donut", "CURRENCY"]], kinds
    page.wait_for_function("(S.anData?.items || []).length === 6 && S.anData.items.every(r => !r.error)")
    mode = "document.querySelector('#anMode').textContent"
    assert ui.js(mode) == "Sample · 100 rows per file"
    ui.shot("suggested_dashboard")
    # a smaller sample: the numbers come from the first 10 rows
    page.fill("#anSample", "10")
    ui.then("Analysis ready — the first 10 rows of sales_JAN.csv, 10 rows", lambda: page.dispatch_event("#anSample", "change"))
    assert ui.js(mode) == "Sample · 10 rows per file"
    ui.then("Analysis ready — 1 file", lambda: page.click("#anRunAll"))
    assert ui.js(mode) == "Every file"
    # the ⋯ menu: width and remove; the editor folds its extras away
    card = "#anCards .card.item:nth-child(4)"
    page.hover(card)
    page.locator(f"{card} [data-act=cmenu]").click()
    page.locator(f"{card} .wpick [data-w=full]").click()
    assert "full" in page.get_attribute(card, "class")
    page.locator(f"{card} [data-act=edit]").click()
    assert page.locator(f"{card} [data-f=bsort]").count() == 0
    page.locator(f"{card} [data-act=more]").click()
    assert page.locator(f"{card} [data-f=bsort]").input_value() == "value_desc"
    ui.shot("card_editor")
    page.locator(f"{card} [data-act=edit]").click()
    page.hover("#anCards .card.item:nth-child(6)")
    page.locator("#anCards .card.item:nth-child(6) [data-act=cmenu]").click()
    page.locator("#anCards .card.item:nth-child(6) [data-act=del]").click()
    assert ui.js("AT().analysis.items.length") == 5
    WS_sample = ui.js("setupPayload().sample_rows")
    assert WS_sample == 10, WS_sample
    # the rows behind a bar — every one, not just those shown — and the dashboard's tables, as Parquet
    import polars as pl
    saved = Path(os.environ["COLSIFT_SAVED"])
    # (once the dashboard has worked itself out again over every file — it starts 450 ms after a change)
    page.wait_for_timeout(900)
    page.wait_for_function("!S.anBusy", timeout=60000)
    ui.js("openDrill([{column: 'TAX_CODE', values: ['YQ']}], 'YQ rows')")
    page.wait_for_function("document.querySelector('#drillInfo').textContent.includes('9 rows')")
    page.click("#drillSaveBtn")
    page.click("#drillSaveMenu [data-save=parquet]")
    page.wait_for_selector("#drillInfo:has-text('Saved')")
    got = pl.read_parquet(saved / "YQ rows.parquet")
    assert got.height == 9 and set(got["TAX_CODE"]) == {"YQ"} and got.schema["AMOUNT"] == pl.Float64, got
    page.click("#drillClose")
    page.click("#anExportBtn")
    ui.then("Exported", lambda: page.click("#anExportMenu [data-exp='parquet:both']"))
    tables = sorted(saved.glob("*_analysis_*.parquet"))
    assert len(tables) >= 3, tables
    assert any(pl.Float64 in pl.read_parquet(t).schema.values() for t in tables), "numbers stored as numbers"


def formula_helper(ui: UI, d: dict) -> None:
    """Writing a formula: the side list of columns (the added ones above included) to
    click — the same column as often as needed — or drag in, and suggestions as you type."""
    page = ui.page
    new_setup(ui)
    src = d["jan"].parent / "fx_src"
    src.mkdir(exist_ok=True)
    (src / "sales_JAN.csv").write_bytes((d["jan"] / "sales_JAN.csv").read_bytes())
    ui.folders(src)
    page.wait_for_function("S.allCols.length === 5")
    ui.tab("add")
    page.click("#addFormula")
    page.fill('#adds input[data-a=name][data-i="0"]', "DOUBLE")
    page.dispatch_event('#adds input[data-a=name][data-i="0"]', "change")
    first = '#adds textarea[data-i="0"]'
    page.click(first)
    page.wait_for_selector("#refPanel.on #refBody [data-col=AMOUNT]")
    page.click("#refBody [data-col=AMOUNT]")
    page.click('#refBody [data-fxop=" * "]')
    page.click("#refBody [data-col=AMOUNT]")
    assert page.input_value(first) == "AMOUNT * AMOUNT", page.input_value(first)
    assert page.inner_text("#refBody [data-col=AMOUNT] i") == "×2"
    page.wait_for_function("document.querySelector('#fxmsg0').textContent.startsWith('✓')")

    # a second formula: the first one is offered too, and typing suggests
    page.click("#addFormula")
    page.fill('#adds input[data-a=name][data-i="1"]', "LABEL")
    page.dispatch_event('#adds input[data-a=name][data-i="1"]', "change")
    second = '#adds textarea[data-i="1"]'
    page.click(second)
    page.wait_for_selector("#refBody .fxchip.added[data-col=DOUBLE]")
    page.keyboard.type("dou")
    page.wait_for_selector("#fxSug .fxs.on")
    assert page.inner_text("#fxSug .fxs.on b") == "DOUBLE"
    page.keyboard.press("Enter")
    page.keyboard.type(" & tax")
    page.wait_for_function("document.querySelector('#fxSug .fxs.on b')?.textContent === 'TAX_CODE'")
    page.keyboard.press("Tab")
    page.keyboard.type(" & [cur")
    page.wait_for_function("document.querySelector('#fxSug .fxs.on b')?.textContent === 'CURRENCY'")
    ui.shot("formula_suggestions")
    page.keyboard.press("Enter")
    page.keyboard.type(" & ro")                    # a function: ROUND(
    page.wait_for_function("[...document.querySelectorAll('#fxSug .fxs b')].some(b => b.textContent === 'ROUND')")
    page.keyboard.press("Escape")
    assert not page.is_visible("#fxSug")
    page.keyboard.type("und(DOUBLE, 0)")
    want = "DOUBLE & TAX_CODE & [CURRENCY] & round(DOUBLE, 0)"
    assert page.input_value(second) == want, page.input_value(second)
    # drag a column into the formula: after the text …
    page.keyboard.type(" & ")
    box = page.locator(second).bounding_box()
    page.drag_and_drop("#refBody [data-col=ISSUE_DATE]", second,
                       target_position={"x": box["width"] - 8, "y": box["height"] - 6})
    page.wait_for_function(f"document.querySelector({json.dumps(second)}).value.includes('ISSUE_DATE')")
    assert page.input_value(second) == want + " & ISSUE_DATE", page.input_value(second)
    page.wait_for_function("document.querySelector('#fxmsg1').textContent.startsWith('✓')")
    assert ui.js("S.add_columns[1].value") == want + " & ISSUE_DATE"
    # … and onto the middle of a name: it lands after the name, never inside it
    assert ui.js("fxSnap('AMOUNT*2', 3, 'TAX')") == [" TAX", 6]
    assert ui.js("fxSnap('[Pax Name] & 1', 4, 'X')") == [" X", 10]
    ui.shot("formula_columns")
    # the result: an added column used by the one below it
    page.click("#refClose")
    ui.tab("res")
    ui.then("Preview ready", lambda: page.click("#doPreview"))
    heads = page.locator("#gridwrap th").all_inner_texts()
    assert "LABEL" in [h.strip() for h in heads], heads
    # a dashboard value written as a formula: the card redraws on each change, the box keeps going
    ui.tab("anal")
    ui.then("Analysis ready", lambda: add_visual(ui, "kpi"))
    card = "#anCards .card.item:nth-child(1)"
    page.hover(card)
    page.locator(f"{card} [data-act=edit]").click()
    page.select_option(f"{card} [data-f=vcolumn]", "__expr")
    vexpr = f"{card} input[data-f=vexpr]"
    page.click(vexpr)
    page.wait_for_selector("#refPanel.on #refBody .fxchip[data-col=LABEL]")
    page.click("#refBody [data-col=AMOUNT]")
    page.click('#refBody [data-fxop=" * "]')
    page.click("#refBody [data-col=DOUBLE]")
    page.wait_for_function("AT().analysis.items[0].values[0].expr === 'AMOUNT * DOUBLE'")
    assert page.input_value(vexpr) == "AMOUNT * DOUBLE"
    # a filter formula: the file's columns only — filters run before the added ones are made
    ui.tab("filt")
    ui.js("S.filters.children.push({...newRule(), op: 'formula'}); drawRules()")
    page.click("#rules input[data-fx]")
    page.wait_for_selector("#refPanel.on #refBody .fxchip[data-col=TAX_CODE]")
    assert page.locator("#refBody .fxchip[data-col=DOUBLE]").count() == 0
    assert "before the added columns" in page.inner_text("#refBody")
    page.click("#refBody [data-col=TAX_CODE]")
    page.click('#refBody [data-fxop=" = "]')
    page.click('#refBody [data-fxop=\'""\']')
    page.keyboard.type("YQ")
    assert page.input_value("#rules input[data-fx]") == 'TAX_CODE = "YQ"'
    # a Combine step: its table's columns, and its new columns above
    ui.tab("ws")
    ui.js("""S.wsView = 'steps'; WS.steps.push({id: uid(), kind: 'transform', enabled: true, name: 'Tidy', input: WS.groups[0].name, where: '',
             add_columns: [{name: 'FIRST', value: 'AMOUNT'}, {name: 'SECOND', value: ''}]}); wsDraw(); wsSchemaRefresh()""")
    page.wait_for_function("(S.wsSchema?.tables || []).some(t => t.columns.includes('AMOUNT'))")
    page.click('#wsSteps [data-ai="1"] input[data-k=aval]')
    page.wait_for_selector("#refPanel.on #refBody .fxchip.added[data-col=FIRST]")
    page.click("#refBody [data-col=FIRST]")
    page.click('#refBody [data-fxop=" + "]')
    page.click("#refBody [data-col=AMOUNT]")
    assert ui.js("WS.steps.at(-1).add_columns[1].value") == "FIRST + AMOUNT"
    page.click("#wsSteps input[data-k=where]")
    page.wait_for_function("document.querySelector('#refBody').textContent.includes('keep rows where')")
    assert page.locator("#refBody .fxchip[data-col=FIRST]").count() == 0


def make_pdfs(folder: Path) -> None:
    """Two PDFs with known text, from ColSift's own PDF writer."""
    sys.path.insert(0, str(ROOT))
    import pdfout
    doc = pdfout.PDF("A4", landscape=False)
    for p in range(1, 4):
        doc.new_page()
        doc.text(50, 50, f"Statement page {p}", 16)
        for r in range(10):
            k = (p - 1) * 10 + r
            doc.text(50, 100 + r * 18, f"2026-01-{r + 1:02d}", 10)
            doc.text(160, 100 + r * 18, f"176{1000000 + k:07d}", 10)
            doc.text(330, 100 + r * 18, f"{100 + k * 7.5:.2f}", 10)
    doc.save(folder / "statement.pdf")
    other = pdfout.PDF("A4", landscape=True)
    for p in range(1, 3):
        other.new_page()
        other.text(60, 60, f"Annex {p}", 20)
    other.save(folder / "annex.pdf")


def data_module(ui: UI, d: dict) -> None:
    """The Data module: browse a file through a view, count, combine into one Parquet,
    export the view — on the files ticked on the left."""
    import polars as pl
    page = ui.page
    new_setup(ui)
    src = d["jan"].parent / "dm_src"
    src.mkdir(exist_ok=True)
    (src / "sales_JAN.csv").write_bytes((d["jan"] / "sales_JAN.csv").read_bytes())
    (src / "sales_FEB.csv").write_bytes((d["feb"] / "sales_FEB.csv").read_bytes())
    pl.DataFrame({"DOC_NO": [f"P{i}" for i in range(300)], "AMOUNT": [i * 1.5 for i in range(300)],
                  "TAX_CODE": ["YQ", "YR", "XT"] * 100}).write_parquet(src / "more.parquet")
    ui.folders(src)
    page.wait_for_function("S.files.length === 3")
    ui.tab("browse")
    page.click("#filelist .file:has(.nm:text-is('more.parquet'))")
    page.wait_for_selector("#dmGrid table")
    assert page.inner_text("#dmPage").startswith("1–200 of 300"), page.inner_text("#dmPage")
    assert "number" in page.inner_text("#dmCols"), "Parquet's own types are shown"
    ui.then("rows 201", lambda: page.click("#dmNext"))
    # a view: one tax code, biggest amount first, two columns
    page.click("#dmAddF")
    page.select_option("#dmFilters [data-k=column]", "TAX_CODE")
    page.fill("#dmFilters [data-k=value]", "YR")
    page.dispatch_event("#dmFilters [data-k=value]", "input")
    page.select_option("#dmSort", "AMOUNT")
    page.check("#dmDesc")
    page.uncheck("#dmCols [data-dc=TAX_CODE]")
    ui.then("rows 1–100", lambda: page.click("#dmApply"))
    assert page.locator("#dmGrid thead th").all_inner_texts()[1:] == ["DOC_NO\ntext", "AMOUNT\nnumber"]
    assert page.inner_text("#dmGrid tbody tr:first-child").split("\t")[1:] == ["P298", "447.0"]
    ui.shot("data_browse")
    # the same view counted over the ticked files: the CSVs have no TAX_CODE = YR rows? they do: 9 + 9
    ui.then("This view leaves", lambda: page.click("#dmCount"))
    assert "This view leaves 118 rows" in ui.msg(), ui.msg()
    # Save as → Parquet, right from Browse: this file through the view, every row
    out_b = d["out"] / "dm_browse"
    ui.js(f"S.output.folder = {json.dumps(str(out_b))}")
    page.click("#dmSaveBtn")
    ui.then("Saved", lambda: page.click("#dmSaveMenu [data-save=parquet]"))
    view = pl.read_parquet(next(out_b.glob("*_view.parquet")))
    assert view.columns == ["DOC_NO", "AMOUNT"] and view.schema["AMOUNT"] == pl.Float64 and view["DOC_NO"][0] == "P298", view
    # combine every ticked file into one Parquet file, then export the view to Excel
    out = d["out"] / "dm"
    ui.tab("conv")
    ui.js(f"S.output.folder = {json.dumps(str(out))}; dmConvDraw()")
    ui.then("One Parquet file", lambda: page.click("#dmCombine"))
    got = pl.read_parquet(out / "combined.parquet")
    assert got.height == 372 and got.columns[-1] == "SOURCE_FILE" and got.schema["AMOUNT"] == pl.Float64
    page.select_option("#exFmt", "xlsx")
    ui.then("Exported 118 rows", lambda: page.click("#dmExport"))
    import openpyxl
    rows = list(openpyxl.load_workbook(out / "export.xlsx").active.iter_rows(values_only=True))
    assert rows[0] == ("DOC_NO", "AMOUNT", "SOURCE_FILE") and len(rows) == 119
    assert "export.xlsx" in page.inner_text("#dmResults")
    ui.shot("data_convert")
    # the view is saved with the setup
    page.fill("#profileName", "DataView")
    ui.then("Saved", lambda: page.click("#saveProfile"))
    saved = json.loads((Path(os.environ["COLSIFT_PROFILES"]) / "DataView.json").read_text())
    assert saved["data_view"]["sort"] == {"column": "AMOUNT", "desc": True}


def compare_and_sql(ui: UI, d: dict) -> None:
    """Data → Compare: two months by DOC_NO; Data → SQL: a GROUP BY and a join, exported."""
    page = ui.page
    new_setup(ui)
    src = d["jan"].parent / "cmp_src"
    src.mkdir(exist_ok=True)
    jan = (d["jan"] / "sales_JAN.csv").read_text(encoding="utf-8").splitlines()
    (src / "a_jan.csv").write_text("\n".join(jan) + "\n", encoding="utf-8")
    # B: the first row's amount changed, the last row gone, one row added
    head, rows = jan[0], jan[1:]
    first = rows[0].split(",")
    first[2] = "999.00"
    new = [",".join(first)] + rows[1:-1] + ["E9999,YQ,12.50,01/01/2026,USD"]
    (src / "b_jan_rev.csv").write_text("\n".join([head] + new) + "\n", encoding="utf-8")
    ui.folders(src)
    page.wait_for_function("S.files.length === 2")
    ui.tab("cmp")
    page.wait_for_function("document.querySelector('#cmKeys [data-ck=DOC_NO]')?.checked")
    assert page.input_value("#cmA").endswith("a_jan.csv") and page.input_value("#cmB").endswith("b_jan_rev.csv")
    ui.then("1 added, 1 removed, 1 changed", lambda: page.click("#cmGo"))
    assert page.locator("#cmOut .tile b").all_inner_texts() == ["1", "1", "1", "34"]
    assert "AMOUNT" in page.inner_text("#cmOut") and "999.00" in page.inner_text("#cmOut")
    ui.shot("compare")
    out = d["out"] / "cmp"
    ui.js(f"S.output.folder = {json.dumps(str(out))}")
    ui.then("written to 1 file", lambda: page.click("#cmExport"))
    import openpyxl
    assert openpyxl.load_workbook(out / "compare.xlsx").sheetnames == ["Summary", "Added", "Removed", "Changed"]
    # SQL
    ui.tab("sql")
    page.wait_for_selector("#sqTables .tn[data-ins=a_jan]")
    page.fill("#sqQuery", "SELECT TAX_CODE, COUNT(*) AS N, SUM(AMOUNT) AS TOTAL FROM files GROUP BY TAX_CODE ORDER BY TAX_CODE")
    ui.then("Query over files", lambda: page.click("#sqRun"))
    assert page.locator("#sqGrid thead th").all_inner_texts() == ["TAX_CODE", "N", "TOTAL"]
    assert page.locator("#sqGrid tbody tr").count() == 4
    page.fill("#sqQuery", "SELECT a.DOC_NO, a.AMOUNT, b.AMOUNT AS NEW FROM a_jan a JOIN b_jan_rev b ON a.DOC_NO = b.DOC_NO WHERE a.AMOUNT <> b.AMOUNT")
    page.select_option("#sqFmt", "csv")
    ui.then("rows written", lambda: page.click("#sqExport"))
    assert (out / "query.csv").read_text(encoding="utf-8-sig").splitlines()[1].startswith("E10000,35.5,999.0")
    ui.shot("sql")


def pdf_module(ui: UI, d: dict) -> None:
    """The PDF module: open from the folders, reorder, rotate, delete, write on a page,
    stamp, protect, save, open it again with its password, split, read a table, search."""
    page = ui.page
    new_setup(ui)
    src = d["jan"].parent / "pdf_src"
    src.mkdir(exist_ok=True)
    make_pdfs(src)
    out = d["out"] / "pdf"
    out.mkdir(parents=True, exist_ok=True)
    # a folder of PDFs only: ColSift lists no data files, the PDF module lists its PDFs
    ui.js(f"setFolders({json.dumps([str(src)])}); refreshFiles(); S.output.folder = {json.dumps(str(out))}")
    ui.answers[:] = []
    ui.tab("pdf")
    page.wait_for_selector("#pdfFrame", state="visible", timeout=30000)
    fr = page.frame_locator("#pdfFrame")
    app = "document.querySelector('#pdfFrame').contentWindow.pdfApp"
    fr.locator("#folderList [data-open]").first.wait_for()
    assert fr.locator("#folderList .nm").all_inner_texts() == ["annex.pdf", "statement.pdf"]
    fr.locator("#folderList [data-open]:has-text('statement.pdf')").click()
    fr.locator("#grid .th").nth(2).wait_for()
    fr.locator("#folderList [data-open]:has-text('annex.pdf')").click()
    fr.locator("#grid .th").nth(4).wait_for()
    # delete statement p2, rotate p1, bring annex p1 to the front
    fr.locator("#grid .th").nth(1).click()
    fr.locator("#tbPages [data-a=del]").click()
    fr.locator("#grid .th").nth(0).click()
    fr.locator("#tbPages [data-a=rotr]").click()
    fr.locator("#grid .th").nth(2).click()
    fr.locator("#tbPages [data-a=first]").click()
    names = lambda: ui.js(f"{app}.state.pages.map(p => p.index + ':' + p.rot + ':' + {app}.state.docs.find(d => d.id === p.doc).name)")  # noqa: E731
    assert names() == ["0:0:annex.pdf", "0:90:statement.pdf", "2:0:statement.pdf", "1:0:annex.pdf"], names()
    fr.locator("#tbPages [data-a=undo]").click()
    assert names()[0] == "0:90:statement.pdf"
    fr.locator("#grid .th").nth(2).click()
    fr.locator("#tbPages [data-a=first]").click()
    ui.shot("pdf_board")
    # write on the rotated page
    fr.locator("#grid .th").nth(1).dblclick()
    fr.locator("#layer").wait_for()
    fr.locator("#edTools [data-t=text]").click()
    box = fr.locator("#layer").bounding_box()
    page.mouse.click(box["x"] + 120, box["y"] + 80)
    page.wait_for_timeout(200)
    page.keyboard.type("APPROVED")
    page.mouse.click(box["x"] + box["width"] - 30, box["y"] + box["height"] - 30)
    fr.locator("#edTools [data-t=cover]").click()
    page.mouse.move(box["x"] + 60, box["y"] + 200)
    page.mouse.down()
    page.mouse.move(box["x"] + 260, box["y"] + 240, steps=5)
    page.mouse.up()
    page.wait_for_timeout(200)
    assert ui.js(f"{app}.state.pages[1].ov.map(o => o.type + ':' + (o.text || ''))") == ["text:APPROVED", "cover:"]
    ui.shot("pdf_edit")
    # stamps and a password, then save (the dev server's save dialog writes to its folder)
    fr.locator(".tab[data-v=tools]").click()
    fr.locator("#pnOn").check()
    fr.locator("#wmOn").check()
    fr.locator("#pwOn").check()
    fr.locator("#pwUser").fill("pw123")
    fr.locator("#saveAll").click()
    fr.locator("#status.ok:has-text('Saved 4 pages')").wait_for(timeout=30000)
    saved = fr.locator("#status").inner_text().split(" — ")[-1]
    assert Path(saved).name == "annex_edited.pdf" and Path(saved).read_bytes()[:5] == b"%PDF-"
    # open it again: it asks for the password; page numbers and the text are in it
    ui.answers[:] = ["pw123"]
    ui.js(f"{app}.openPaths([{json.dumps(saved)}])")
    page.wait_for_function(f"{app}.state.pages.length === 8")
    text = ui.js(f"""(async () => {{ const d = {app}.state.docs.at(-1);
        const out = []; for (let n = 1; n <= d.n; n++) out.push((await {app}.pageLines(d.js, n, 6)).map(c => c.join(' ')).join('|'));
        return out; }})()""")
    assert "Page 2 of 4" in text[1] and "APPROVED" in text[1] and "CONFIDENTIAL" in text[0], text
    assert ui.js(f"{app}.state.docs.at(-1).js.getPage(2).then(p => p.rotate)") == 90
    fr.locator("#docs [data-close]").last.click()
    for box_id in ("#pwOn", "#pnOn", "#wmOn"):
        fr.locator(".tab[data-v=tools]").click()
        fr.locator(box_id).uncheck()
    # split: one PDF a page, into the output folder
    fr.locator(".tab[data-v=pages]").click()
    fr.locator("#tbPages [data-a=split]").click()
    fr.locator("#spGo").click()
    fr.locator("#status.ok:has-text('Split into 4 PDFs')").wait_for(timeout=30000)
    assert sorted(x.name for x in out.glob("part_*.pdf")) == ["part_01.pdf", "part_02.pdf", "part_03.pdf", "part_04.pdf"]
    # redaction: the third page (statement p3) burned to a picture, its text gone from the file
    fr.locator(".tab[data-v=pages]").click()
    fr.locator("#grid .th").nth(2).dblclick()
    fr.locator("#layer").wait_for()
    page.wait_for_timeout(300)
    fr.locator("#edTools [data-t=redact]").click()
    box = fr.locator("#layer").bounding_box()
    page.mouse.move(box["x"] + 20, box["y"] + 20)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] - 20, box["y"] + box["height"] * 0.6, steps=5)
    page.mouse.up()
    fr.locator("#status.ok:has-text('Redaction marked')").wait_for()
    fr.locator(".tab[data-v=convert]").click()
    fr.locator("#redOcr").uncheck()                      # first the page as a bare picture
    fr.locator("#saveAll").click()
    fr.locator("#status.ok:has-text('Saved 4 pages')").wait_for(timeout=30000)
    red = fr.locator("#status").inner_text().split(" — ")[-1]
    ui.js(f"{app}.openPaths([{json.dumps(red)}])")
    page.wait_for_function(f"{app}.state.pages.length === 8")
    text = ui.js(f"""(async () => {{ const d = {app}.state.docs.at(-1); const out = [];
        for (let n = 1; n <= d.n; n++) out.push((await {app}.pageLines(d.js, n, 6)).map(c => c.join(' ')).join('|'));
        return out; }})()""")
    assert text[2] == "" and "1761000025" not in "".join(text), "the redacted page holds no text"
    assert "1761000000" in text[1] and "Annex" in text[0], text
    dark = ui.js(f"""(async () => {{ const d = {app}.state.docs.at(-1), pg = await d.js.getPage(3);
        const vp = pg.getViewport({{scale: 0.5}}), c = document.createElement('canvas'); c.width = vp.width; c.height = vp.height;
        await pg.render({{canvas: c, canvasContext: c.getContext('2d'), viewport: vp}}).promise;
        const px = c.getContext('2d').getImageData(0, 0, c.width, c.height).data; let n = 0;
        for (let i = 0; i < px.length; i += 4) if (px[i] < 60 && px[i + 1] < 60 && px[i + 2] < 60) n++;
        return n / (px.length / 4); }})()""")
    assert 0.4 < dark < 0.75, f"the page is a picture with the box burned in ({dark:.2f} of it black)"
    # OCR (the dev server's stand-in reads "SCANNED TICKET 1761009999" off any picture):
    # search finds it on the burned page, and "Read the scanned pages" makes it searchable
    assert "Ready" in fr.locator("#ocrState").inner_text()
    fr.locator(".tab[data-v=search]").click()
    fr.locator("#sqScope").select_option("open")
    fr.locator("#sqVals").fill("1761009999")
    fr.locator("#sqGo").click()
    fr.locator("#status.ok:has-text('1 hits in 3 files')").wait_for(timeout=30000)
    assert ui.js(f"{app}.state.hits.map(h => h.page + ':' + h.line.replace(/\\s+/g, ' '))") == ["3:SCANNED TICKET 1761009999"]
    fr.locator(".tab[data-v=pages]").click()
    fr.locator("#grid .th").nth(6).click()
    fr.locator(".tab[data-v=convert]").click()
    fr.locator("#ocrGo").click()
    fr.locator("#status.ok:has-text('1 scanned page read — 3 words')").wait_for(timeout=30000)
    assert fr.locator("#grid .th").nth(6).locator(".badge.ocr").count() == 1
    ui.shot("pdf_ocr")
    # a scan's words, once read, can be changed in place like typed ones
    ui.js(f"{app}.openEditor({app}.state.pages[6].id)")
    fr.locator("#edInfo:has-text('Page 7')").wait_for()
    fr.locator("#edTools [data-t=edittext]").click()
    fr.locator("#layer .run").first.click()
    fr.locator("#layer [contenteditable=true]").wait_for()
    page.keyboard.type("READ AND CHANGED")
    page.keyboard.press("Escape")
    page.wait_for_function(f"{app}.state.pages[6].ov[0]?.text === 'READ AND CHANGED'")
    assert ui.js(f"{app}.state.pages[6].ov[0].was") == "SCANNED TICKET"     # a wide gap starts another line
    assert ui.js(f"{app}.state.pages[6].ov[0].color") == "#ffffff", "white on this page's black box"
    fr.locator("#edTools [data-e=undo]").click()
    page.wait_for_function(f"{app}.state.pages[6].ov.length === 0")
    fr.locator(".tab[data-v=pages]").click()
    fr.locator("#tbPages [data-a=extract]").click()
    fr.locator("#status.ok:has-text('Saved 1 page')").wait_for(timeout=30000)
    ocred = fr.locator("#status").inner_text().split(" — ")[-1]
    ui.js(f"{app}.openPaths([{json.dumps(ocred)}])")
    page.wait_for_function(f"{app}.state.pages.length === 9")
    got = ui.js(f"""(async () => {{ const d = {app}.state.docs.at(-1), pg = await d.js.getPage(1);
        const tc = await pg.getTextContent(), it = tc.items.find(i => i.str === '1761009999');
        return {{text: (await {app}.pageLines(d.js, 1, 6)).map(c => c.join(' ')).join('|'),
                 x: it ? (it.transform[4] - pg.view[0]) / (pg.view[2] - pg.view[0]) : -1,
                 y: it ? (pg.view[3] - it.transform[5]) / (pg.view[3] - pg.view[1]) : -1}}; }})()""")
    assert got["text"] == "SCANNED TICKET 1761009999", got
    assert abs(got["x"] - 0.47) < 0.02 and 0.10 < got["y"] < 0.125, f"the hidden words sit where they are seen: {got}"
    fr.locator("#docs [data-close]").last.click()
    fr.locator("#docs [data-close]").last.click()
    # the redacted page again, read back with OCR on save — in four alphabets this time
    ui.js("""api().dev_ocr_words([["ΚΑΛΗΜΕΡΑ", 0.10, 0.70, 0.2], ["Привет", 0.35, 0.70, 0.15],
                                   ["مرحبا", 0.55, 0.70, 0.12], ["1761009999", 0.72, 0.70, 0.2]])""")
    fr.locator(".tab[data-v=convert]").click()
    fr.locator("#redOcr").check()
    fr.locator(".tab[data-v=pages]").click()
    fr.locator("#grid .th").nth(2).click()
    fr.locator("#tbPages [data-a=extract]").click()
    fr.locator("#status.ok:has-text('1 redacted page read back with OCR')").wait_for(timeout=30000)
    back = fr.locator("#status").inner_text().split(" — ")[-1]
    ui.js(f"{app}.openPaths([{json.dumps(back)}])")
    page.wait_for_function(f"{app}.state.pages.length === 5")
    got = ui.js(f"""(async () => {{ const d = {app}.state.docs.at(-1), pg = await d.js.getPage(1), tc = await pg.getTextContent();
        return tc.items.map(i => i.str).filter(Boolean); }})()""")
    assert "1761000025" not in " ".join(got), got
    assert [g for g in got if g.strip()] == ["ΚΑΛΗΜΕΡΑ", "Привет", "مرحبا", "1761009999"], got
    fr.locator("#docs [data-close]").last.click()
    ui.js("api().dev_ocr_words([['SCANNED', 0.10, 0.10, 0.18], ['TICKET', 0.30, 0.10, 0.14], ['1761009999', 0.47, 0.10, 0.25]])")
    ui.js(f"{app}.state.pages[2].ov = []")
    # a table out of the statement pages
    fr.locator(".tab[data-v=convert]").click()
    fr.locator("#tbGo").click()
    fr.locator("#status.ok:has-text('rows in')").wait_for(timeout=30000)
    import openpyxl
    table = Path(fr.locator("#status").inner_text().split(" — ")[-1])
    rows = list(openpyxl.load_workbook(table).active.iter_rows(values_only=True))
    assert rows[0][:5] == ("FILE", "PAGE", "COL_1", "COL_2", "COL_3")
    assert ("statement.pdf", "2", "2026-01-01", "1761000000", "100.00") in [r[:5] for r in rows], rows[:6]
    fr.locator("#tbFmt").select_option("parquet")
    fr.locator("#status").evaluate("e => e.textContent = ''")
    fr.locator("#tbGo").click()
    fr.locator("#status.ok:has-text('rows in')").wait_for(timeout=30000)
    import polars as pl
    ptab = Path(fr.locator("#status").inner_text().split(" — ")[-1])
    assert ptab.suffix == ".parquet" and pl.read_parquet(ptab).columns[:3] == ["FILE", "PAGE", "COL_1"], ptab
    # search inside the PDFs ticked in the folders
    fr.locator(".tab[data-v=search]").click()
    for name in ("annex.pdf", "statement.pdf"):
        fr.locator(f"#folderList [data-tick$='{name}']").check()
    fr.locator("#sqScope").select_option("folder")
    fr.locator("#sqVals").fill("1761000005\n1761000025\n9999999")
    fr.locator("#sqGo").click()
    fr.locator("#status.ok:has-text('2 hits in 2 files')").wait_for(timeout=30000)
    assert "1 of 3 not found: 9999999" in fr.locator("#sqMiss").inner_text()
    ui.shot("pdf_search")
    fr.locator("#sqExport").click()
    fr.locator("#status.ok:has-text('2 hits saved')").wait_for(timeout=30000)


def pdf_editor(ui: UI, d: dict) -> None:
    """The page editor: found from the toolbar, changes words already on the page, marks,
    draws, stamps every page, crops; undo and redo; and the saved PDF says the same."""
    page = ui.page
    new_setup(ui)
    src = d["jan"].parent / "pdf_edit"
    src.mkdir(exist_ok=True)
    make_pdfs(src)
    out = d["out"] / "pdf_edit"
    out.mkdir(parents=True, exist_ok=True)
    ui.js(f"setFolders({json.dumps([str(src)])}); refreshFiles(); S.output.folder = {json.dumps(str(out))}")
    ui.tab("pdf")
    page.wait_for_selector("#pdfFrame", state="visible", timeout=30000)
    fr = page.frame_locator("#pdfFrame")
    app = "document.querySelector('#pdfFrame').contentWindow.pdfApp"
    page.wait_for_function(f"{app}")
    ui.answers[:] = []
    ui.js(f"{app}.state.docs.length && document.querySelector('#pdfFrame').contentDocument.querySelector('#clearBtn').click()")
    # nothing open: the tools are on show, with a way to open a PDF
    fr.locator(".tab[data-v=edit]").click()
    fr.locator("#edOpen").wait_for()
    assert fr.locator("#edTools [data-t]").count() == 21 and fr.locator("#edTools [data-t=edittext]").is_visible()
    ui.js(f"{app}.openPaths([{json.dumps(str(src / 'statement.pdf'))}])")
    page.wait_for_function(f"{app}.state.pages.length === 3")
    assert ui.js(f"{app}.unsaved().changed") is False, "opening is not a change"
    fr.locator(".tab[data-v=pages]").click()
    fr.locator("#tbPages [data-a=edit]").click()
    fr.locator("#layer").wait_for()
    ov = lambda: ui.js(f"{app}.state.pages.find(p => p.id === {app}.state.edit).ov.map(o => o.type + ':' + (o.text || ''))")  # noqa: E731
    tool = lambda t: fr.locator(f"#edTools [data-t={t}]").click()  # noqa: E731

    def drag(x0, y0, x1, y1, shift=False):
        b = fr.locator("#layer").bounding_box()
        k = b["width"] / 595.28                      # in points from the top left corner
        page.mouse.move(b["x"] + x0 * k, b["y"] + y0 * k)
        page.mouse.down()
        if shift:
            page.keyboard.down("Shift")
        page.mouse.move(b["x"] + (x0 + x1) / 2 * k, b["y"] + (y0 + y1) / 2 * k + 6, steps=4)
        page.mouse.move(b["x"] + x1 * k, b["y"] + y1 * k, steps=4)
        page.mouse.up()
        if shift:
            page.keyboard.up("Shift")
        page.wait_for_timeout(120)

    # change words already on the page
    tool("edittext")
    fr.locator("#layer .run").nth(5).wait_for()
    runs = ui.js(f"{app}.runsOf({app}.state.pages[0]).then(r => r.map(x => x.s))")
    assert runs[:4] == ["Statement page 1", "2026-01-01", "1761000000", "100.00"] and len(runs) >= 31, runs
    ui.shot("pdf_edit_text")
    fr.locator("#edBar [data-z=page]").click()
    page.wait_for_timeout(300)
    fr.locator("#layer .run").first.click()
    fr.locator("#layer [contenteditable=true]").wait_for()
    page.keyboard.type("Statement of March")
    page.keyboard.press("Escape")
    page.wait_for_function(f"{app}.state.pages[0].ov[0].text === 'Statement of March'")
    assert "hidden, not removed" in fr.locator("#ovProps").inner_text()
    assert ui.js(f"{app}.state.pages[0].ov[0].cover.color") == "#ffffff"
    # clicked and left alone: nothing is added
    fr.locator("#layer .run").nth(3).click()
    fr.locator("#layer [contenteditable=true]").wait_for()
    page.keyboard.press("Escape")
    page.wait_for_timeout(150)
    assert ov() == ["text:Statement of March"], ov()
    # marks sit on the lines they are dragged over: two lines, two highlights
    tool("highlight")
    drag(155, 92, 240, 122)
    marks = ui.js(f"{app}.state.pages[0].ov.slice(1).map(o => [Math.round(o.ax), Math.round(o.w), Math.round(o.h)])")
    assert len(marks) == 2 and marks[0][0] in range(157, 161) and marks[0][2] == 12, marks
    tool("underline")
    drag(45, 135, 110, 142)
    tool("strike")
    drag(45, 153, 110, 160)
    # drawing
    tool("pen")
    drag(300, 300, 420, 340)
    tool("arrow")
    drag(450, 420, 350, 424, shift=True)
    tool("box")
    drag(320, 480, 420, 520)
    tool("ellipse")
    drag(440, 480, 540, 520)
    tool("note")
    b = fr.locator("#layer").bounding_box()
    page.mouse.click(b["x"] + b["width"] * 0.8, b["y"] + b["height"] * 0.06)
    page.keyboard.type("Ask the bank")
    for t, x in (("check", 0.1), ("cross", 0.2)):
        tool(t)
        page.mouse.click(b["x"] + b["width"] * x, b["y"] + b["height"] * 0.7)
        page.wait_for_timeout(120)
    assert ov()[3:] == ["underline:", "strike:", "pen:", "arrow:", "box:", "ellipse:", "note:Ask the bank", "text:✔", "text:✘"], ov()
    ends = ui.js(f"{app}.state.pages[0].ov.find(o => o.type === 'arrow').pts.map(p => p[1])")
    assert abs(ends[0] - ends[1]) < 0.01, "Shift keeps it level"
    # a stamp, on every page
    tool("stamp")
    fr.locator("#stampDlg [data-stamp=PAID]").click()
    fr.locator("#pCopyTo").fill("all")
    fr.locator("#pCopy").click()
    fr.locator("#status.ok:has-text('Copied to 2 more pages')").wait_for()
    assert ui.js(f"{app}.state.pages.map(p => p.ov.filter(o => o.frame).length)") == [1, 1, 1]
    ui.shot("pdf_editor")
    # undo and redo
    n = len(ov())
    fr.locator("#edTools [data-e=undo]").click()
    fr.locator("#edTools [data-e=undo]").click()
    page.wait_for_function(f"{app}.state.pages[0].ov.length === {n - 1}")
    fr.locator("#edTools [data-e=redo]").click()
    fr.locator("#edTools [data-e=redo]").click()
    page.wait_for_function(f"{app}.state.pages[0].ov.length === {n} && {app}.state.pages[2].ov.length === 1")
    # the next page turned and cropped
    fr.locator("#edNext").click()
    fr.locator("#edInfo:has-text('Page 2 of 3')").wait_for()
    tool("crop")
    drag(30, 20, 400, 400)
    crop = ui.js(f"{app}.state.pages[1].crop.map(Math.round)")
    assert abs(crop[0] - 30) <= 1 and abs(crop[2] - 400) <= 1 and abs(crop[3] - (841.89 - 20)) <= 1, crop
    assert ui.js(f"{app}.unsaved()") == {"changed": True, "writing": False, "pages": 3, "edited": 3}
    fr.locator("#saveAll").click()
    fr.locator("#status.ok:has-text('Saved 3 pages')").wait_for(timeout=30000)
    assert ui.js(f"{app}.unsaved().changed") is False
    saved = fr.locator("#status").inner_text().split(" — ")[-1]
    ui.js(f"{app}.openPaths([{json.dumps(saved)}])")
    page.wait_for_function(f"{app}.state.pages.length === 6")
    got = ui.js(f"""(async () => {{ const d = {app}.state.docs.at(-1), out = [];
        for (let n = 1; n <= 3; n++){{ const pg = await d.js.getPage(n), tc = await pg.getTextContent(), an = await pg.getAnnotations();
          out.push({{text: tc.items.map(i => i.str).join('|'), view: pg.view.map(Math.round), notes: an.map(a => a.contentsObj?.str || a.contents)}}); }}
        return out; }})()""")
    assert "Statement of March" in got[0]["text"] and ["PAID" in g["text"] for g in got] == [True, False, True], got   # page 2's stamp is outside its crop
    assert "|4|" in got[0]["text"] and "|8|" in got[0]["text"], got[0]    # tick and cross, as the symbol font numbers them
    assert got[0]["notes"] == ["Ask the bank"] and got[1]["view"] == crop, got
    ui.js(f"{app}.openEditor({app}.state.pages[3].id)")
    page.wait_for_timeout(600)
    ui.shot("pdf_editor_saved")


def closing_the_window(ui: UI, d: dict) -> None:
    """A click on the X: closes at once with nothing to lose; otherwise says what would be
    lost, and saves it, waits for the run, or leaves it. close_now is recorded, not done."""
    page = ui.page
    closed: list = []
    page.route("**/api/close_now*", lambda r: (closed.append(1), r.fulfill(json={"ok": True})))
    ask = lambda work="": ui.js(f"onCloseAsk({json.dumps({'work': work})})")  # noqa: E731
    app = "document.querySelector('#pdfFrame').contentWindow.pdfApp"
    ui.js(f"(() => {{ try {{ {app}.state.changed = false }} catch (e) {{}} }})()")
    ui.tab("out")
    new_setup(ui)
    ui.js("asMarkSaved()")
    ask()
    page.wait_for_timeout(200)
    assert closed == [1] and not page.is_visible("#closeDlg"), "nothing to lose: no question"
    # an unsaved, unnamed setup
    ui.tab("out")
    page.select_option("#outFormat", "parquet")
    page.dispatch_event("#outFormat", "change")
    ask()
    page.wait_for_selector("#closeDlg.on")
    assert "has not been saved" in page.inner_text("#clWhat") and page.is_visible("#clName") and not page.is_visible("#clLater")
    ui.shot("closing")
    page.keyboard.press("Escape")
    assert not page.is_visible("#closeDlg") and closed == [1]
    # a run still going: it can be waited for
    ask("Convert to Parquet")
    page.wait_for_selector("#clWhat:has-text('Convert to Parquet is still going')")
    assert page.inner_text("#clDrop") == "Stop it and close" and not page.is_visible("#clSave")
    page.click("#clLater")
    page.wait_for_selector("#closeDlg.on", timeout=8000)      # finished; the setup is still unsaved
    assert "still going" not in page.inner_text("#clWhat")
    # save and close, under a name; an existing one needs a second click
    page.fill("#clName", "Closing test")
    page.click("#clSave")
    page.wait_for_function("document.querySelector('#clSaid').textContent.startsWith('Saved')")
    page.wait_for_timeout(200)
    assert closed == [1, 1] and "Closing test" in ui.js("[...document.querySelectorAll('#profileList option')].map(o => o.value)")
    page.click("#clStay")
    # changes to a saved setup and to a PDF, both named
    page.select_option("#outFormat", "csv")
    page.dispatch_event("#outFormat", "change")
    has_pdf = ui.js("PDF_LOADED")
    if has_pdf:
        ui.js(f"{app}.state.pages.length && ({app}.state.changed = true)")
    ask()
    page.wait_for_selector("#clWhat:has-text('“Closing test” has changes')")
    assert not page.is_visible("#clName")
    if has_pdf and ui.js(f"{app}.state.pages.length"):
        assert "PDF module has changes" in page.inner_text("#clWhat") and page.inner_text("#clSave") == "Save both and close"
    page.click("#clDrop")
    page.wait_for_timeout(300)
    assert closed == [1, 1, 1]
    auto = json.loads((Path(os.environ["COLSIFT_PROFILES"]) / "app" / "autosave.json").read_text())
    assert auto["saved"] is False and auto["setup"]["output"]["format"] == "csv", "offered back next time"
    page.click("#clStay")
    # the setting
    ui.js("CL.when = 'never'")
    ask()
    page.wait_for_timeout(200)
    assert len(closed) == 4 and not page.is_visible("#closeDlg")
    ui.js("CL.when = 'always'; asMarkSaved()")
    ui.js(f"(() => {{ try {{ {app}.state.changed = false }} catch (e) {{}} }})()")
    ask()
    page.wait_for_selector("#clWhat:has-text('Everything is saved')")
    page.click("#clStay")
    ui.js("CL.when = 'unsaved'")
    page.unroute("**/api/close_now*")


def scheduled_runs(ui: UI, d: dict) -> None:
    """Schedule a saved setup, start it with Run now (the dev server runs `app.py --run`
    with no window, as Task Scheduler would), see the run, its file and its log."""
    sys.path.insert(0, str(ROOT))
    import engine as E
    import workspace as W
    page = ui.page
    out = d["out"] / "scheduled"
    ws = W.normalize({"name": "Nightly", "folders": [str(d["jan"])],
                      "groups": [{"name": "Sales", "match": {"mode": "pattern", "value": "sales_*"},
                                  "setup": {"columns": [{"name": "DOC_NO", "include": True}, {"name": "TAX_CODE", "include": True}],
                                            "filters": {"type": "group", "mode": "and", "children": [
                                                {"type": "rule", "column": "TAX_CODE", "op": "equals", "value": "YQ"}]}}}],
                      "output": {"folder": str(out), "basename": "nightly", "format": "csv"}})
    E._PROFILE_DIR = None
    E.save_profile("Nightly", ws)
    E.save_profile("Loose", {"name": "Loose", "groups": [{"name": "G", "setup": {}}], "output": {"folder": str(out)}})
    ui.tab("out")
    ui.js("refreshProfiles()")
    page.click("#schedOpen")
    page.wait_for_selector("#sched.on")
    page.select_option("#scSetup", "Loose")
    page.dispatch_event("#scSetup", "change")
    page.wait_for_selector("#scWarn .warn:has-text('without folders or files')")
    page.select_option("#scSetup", "Nightly")
    page.dispatch_event("#scSetup", "change")
    page.wait_for_function("!document.querySelector('#scWarn').textContent")
    page.select_option("#scKind", "weekly")
    page.dispatch_event("#scKind", "change")
    assert page.is_visible("#scDays") and not page.is_visible("#scDay")
    page.uncheck("#scDays input[value=MON]")
    ui.then("Pick the day(s) of the week", lambda: page.click("#scCreate"))
    page.check("#scDays input[value=WED]")
    page.check("#scDays input[value=FRI]")
    page.fill("#scTime", "06:30")
    ui.then("runs every Wednesday, Friday at 06:30", lambda: page.click("#scCreate"))
    page.wait_for_selector("#scList td:has-text('every Wednesday, Friday at 06:30')")
    assert "not run yet" in page.inner_text("#scList")
    ui.then("started", lambda: page.click("#scList [data-scrun='Nightly']"))
    page.wait_for_selector("#scRuns td .ok:has-text('done')", timeout=60000)
    assert "finished" in page.inner_text("#scList")
    written = sorted(x.name for x in out.iterdir())
    assert written == ["nightly.csv"], written
    rows = (out / "nightly.csv").read_text(encoding="utf-8").splitlines()
    assert rows[0].startswith("DOC_NO") and all(",YQ" in r for r in rows[1:]) and len(rows) > 1
    log = ui.js("SC.data.runs.find(r => r.setup === 'Nightly').log")
    assert "the setup “Nightly”" in Path(log).read_text(encoding="utf-8")
    assert page.is_checked("#scNotify") and "notifies" in page.inner_text("#scList")
    assert ui.js("SC.data.runs.find(r => r.setup === 'Nightly').notified") is False   # (no Windows here to show it)
    # the exe moved: the task says so, and Update points it at this one
    ui.js("api().dev_task_moved('Nightly')")
    page.wait_for_function("(async () => { await scLoad(); return !!document.querySelector('#scList .moved'); })()")
    ui.then("now starts this ColSift", lambda: page.click("#scList [data-screp='Nightly']"))
    page.wait_for_function("!document.querySelector('#scList .moved')")
    ui.shot("scheduled_runs")
    page.click("#scClose")
    # a scheduled run while the window is busy elsewhere: the next look says so
    # (what the dialog has shown is seen — opening it marks that much)
    subprocess.run([sys.executable, str(ROOT / "app.py"), "--run", "Nightly"], cwd=str(ROOT), check=True, timeout=300,
                   capture_output=True)
    page.wait_for_function("(async () => { await checkNews(); "
                           "return [...document.querySelectorAll('#newsBar .nb-ok')].some(x => x.textContent.includes('Nightly')); })()")
    assert "1 file" in page.inner_text("#newsBar"), page.inner_text("#newsBar")
    assert ui.js("SC.data.runs.filter(r => r.setup === 'Nightly').length") == 1, "the dialog had shown one run"
    ui.shot("scheduled_news")
    page.click("#newsShow")
    page.wait_for_selector("#sched.on")
    assert not page.is_visible("#newsBar")
    page.click("#scList [data-scdel='Nightly']")
    page.wait_for_selector("#scList .hint:has-text('Nothing scheduled yet')")
    page.click("#scClose")
    ui.js("checkNews()")
    page.wait_for_timeout(300)
    assert not page.is_visible("#newsBar"), "seen when shown"


def settings_and_recovery(ui: UI, d: dict) -> None:
    """Settings: a performance profile, processors, saved and read back; About. Autosave:
    a change the setup was never saved with comes back after the window reloads."""
    page = ui.page
    new_setup(ui)
    page.click("#prOpen")
    page.wait_for_selector("#prefs.on")
    page.wait_for_function("document.querySelector('#prAbout').textContent.includes('ColSift')")
    assert page.is_checked("#prPerf input[value=auto]") and page.is_checked("#prGuard") and page.is_checked("#prAutosave")
    assert "of memory →" in page.inner_text("#prAutoSays")
    page.check("#prPerf input[value=low]")
    page.select_option("#prThreads", "2")
    page.click("#prSave")
    page.wait_for_selector("#prSaid:has-text('Saved — Low memory in force')")
    saved = json.loads((Path(os.environ["COLSIFT_PROFILES"]) / "app" / "settings.json").read_text())
    assert saved["performance"] == "low" and saved["threads"] == 2
    ui.shot("settings")
    page.click("#prClose")
    page.click("#prOpen")
    page.wait_for_selector("#prefs.on")
    assert page.is_checked("#prPerf input[value=low]") and page.input_value("#prThreads") == "2"
    page.check("#prPerf input[value=auto]")
    page.select_option("#prThreads", "0")
    page.click("#prSave")
    page.wait_for_selector("#prSaid:has-text('Saved')")
    page.click("#prClose")
    # Ctrl+K: any tab, action or saved setup from a few letters
    page.keyboard.press("Control+K")
    page.wait_for_selector("#cpal.on")
    page.keyboard.type("compare")
    page.wait_for_selector("#cpList li.on:has-text('Compare')")
    page.keyboard.press("Enter")
    page.wait_for_function("S.mod === 'data' && document.querySelector('#p-cmp').classList.contains('on')")
    assert not page.is_visible("#cpal")
    page.keyboard.press("Control+K")
    page.keyboard.type("settings")
    page.keyboard.press("Enter")
    page.wait_for_selector("#prefs.on")
    page.click("#prClose")
    page.keyboard.press("Control+K")
    page.keyboard.type("zzzq")
    page.wait_for_selector("#cpList .empty:has-text('Nothing matches')")
    ui.shot("palette")
    page.keyboard.press("Escape")
    assert not page.is_visible("#cpal")
    # a change, autosaved, then the window reloads as if ColSift had closed
    ui.tab("out")
    page.select_option("#outFormat", "parquet")
    page.dispatch_event("#outFormat", "change")
    ui.js("asTick()")
    page.wait_for_function("AS.last && AS.last.includes('parquet')")
    auto = json.loads((Path(os.environ["COLSIFT_PROFILES"]) / "app" / "autosave.json").read_text())
    assert auto["saved"] is False and auto["setup"]["output"]["format"] == "parquet"
    page.reload()
    page.wait_for_function("S.meta && S.meta.ops && S.meta.ops.length")
    page.wait_for_selector("#recoverBar:has-text('Unsaved work found')")
    assert ui.js("S.output.format") != "parquet"
    ui.shot("recover")
    page.click("#recRestore")
    page.wait_for_function("S.output.format === 'parquet'")
    assert not page.is_visible("#recoverBar")


SECTIONS = {"folders": folders_and_loading, "dash": overview_dashboard, "dups": duplicates_across_files,
            "params": parameters, "checks": run_checks, "data": parquet_and_lookup, "studio": studio_visual,
            "basics": dashboard_basics, "formulas": formula_helper, "datamod": data_module, "cmpsql": compare_and_sql, "pdf": pdf_module,
            "sched": scheduled_runs, "prefs": settings_and_recovery,
            "pdfedit": pdf_editor, "closing": closing_the_window}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", default="")
    ap.add_argument("--only", default="")
    ap.add_argument("--headed", action="store_true")
    a = ap.parse_args()
    shots = Path(a.shots) if a.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="colsift_ui_"))
    d = make_data(tmp)
    env = {**os.environ, "COLSIFT_PROFILES": str(tmp / "profiles"), "COLSIFT_CACHE": str(tmp / "cache"), "COLSIFT_FAKE_OCR": "1", "COLSIFT_FAKE_SCHED": "1"}
    (tmp / "profiles").mkdir()
    os.environ.update({k: env[k] for k in ("COLSIFT_PROFILES", "COLSIFT_CACHE")})
    os.environ["COLSIFT_SAVED"] = str(tmp / "saved")
    port = free_port()
    srv = subprocess.Popen([sys.executable, str(ROOT / "devserver.py"), "--port", str(port), "--no-browser",
                            "--token", TOKEN, "--save-dir", str(tmp / "saved")], env=env, cwd=str(ROOT),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    from playwright.sync_api import sync_playwright
    errors: list[str] = []
    try:
        time.sleep(1.5)
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=CHROME, headless=not a.headed)
            page = browser.new_page(viewport={"width": 1500, "height": 950})
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.set_default_timeout(30000)
            page.goto(f"http://127.0.0.1:{port}/?t={TOKEN}")
            page.wait_for_function("S.meta && S.meta.ops && S.meta.ops.length")
            ui = UI(page, shots)
            page.on("dialog", ui.on_dialog)
            only = [x for x in a.only.split(",") if x] or list(SECTIONS)
            for name in only:
                print(f"-- {name}", flush=True)
                try:
                    SECTIONS[name](ui, d)
                except Exception:
                    if shots:
                        page.screenshot(path=str(shots / f"FAILED_{name}.png"))
                    print("status line at failure:", ui.msg())
                    raise
            browser.close()
    finally:
        srv.terminate()
        try:
            out = srv.communicate(timeout=5)[0]
        except subprocess.TimeoutExpired:
            srv.kill()
            out = ""
        tracebacks = [b for b in (out or "").split("Traceback")[1:]]
        if tracebacks:
            print("server tracebacks:\n" + "\n".join("Traceback" + t[:1500] for t in tracebacks))
    if errors:
        print("page errors:\n  " + "\n  ".join(errors))
        return 1
    print(f"UI smoke passed{f' — screenshots in {shots}' if shots else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
