"""Parquet wherever a table can be saved: the rows behind a bar, the dashboard and
summary tables, a small table from the interface — typed, and the same rows as Excel/CSV."""

from pathlib import Path

import openpyxl
import polars as pl
import pytest

import engine as E
import workspace as W
from conftest import cols, rule


def sales_job(f, **extra):
    return {"files": [str(f["jan"]), str(f["feb"])], "columns": cols("DOC_NO", "TAX_CODE", "AMOUNT", "ISSUE_DATE"),
            "filters": rule("TAX_CODE", "in_list", "XT, YQ, YR, ZR"), **extra}


def test_save_rows_in_each_format(tmp_path):
    lf = pl.DataFrame({"DOC_NO": ["0001", "0002"], "AMOUNT": ["10.50", "20"], "WHEN": ["01/02/2026", "03/02/2026"]}).lazy()
    pq = E.save_rows(lf, tmp_path / "r.parquet")
    got = pl.read_parquet(pq["written"][0])
    assert pq["rows"] == 2 and got.schema == {"DOC_NO": pl.String, "AMOUNT": pl.Float64, "WHEN": pl.Date}
    assert got["DOC_NO"].to_list() == ["0001", "0002"], "IDs keep their zeros"
    assert E.save_rows(lf, tmp_path / "r.csv")["rows"] == 2 and (tmp_path / "r.csv").read_text().startswith("DOC_NO,AMOUNT,WHEN")
    assert "\t" in (E.save_rows(lf, tmp_path / "r.txt") and (tmp_path / "r.txt").read_text().splitlines()[0])
    E.save_rows(lf, tmp_path / "r.xlsx")
    assert [c.value for c in openpyxl.load_workbook(tmp_path / "r.xlsx").active[1]] == ["DOC_NO", "AMOUNT", "WHEN"]
    assert E.save_rows(lf, tmp_path / "r.json")["ok"] is False
    assert not list(tmp_path.glob("*.part")), "nothing half-written left behind"


def test_too_many_rows_for_excel_is_said_not_written(tmp_path, monkeypatch):
    monkeypatch.setattr(E, "XLSX_MAX_ROWS", 3)
    r = E.save_rows(pl.DataFrame({"A": ["1", "2", "3", "4"]}).lazy(), tmp_path / "big.xlsx")
    assert r["ok"] is False and "CSV or Parquet" in r["error"] and not (tmp_path / "big.xlsx").exists()


def test_every_row_behind_a_bar_saved(data, tmp_path):
    tmp, f = data
    job = sales_job(f)
    shown = E.drill(job, "all", [{"column": "TAX_CODE", "values": ["YQ"]}], limit=5)
    assert shown["ok"] and shown["shown"] == 5 and shown["total"] == 18
    r = E.drill(job, "all", [{"column": "TAX_CODE", "values": ["YQ"]}], limit=5, export=str(tmp_path / "yq.parquet"))
    got = pl.read_parquet(r["written"][0])
    assert r["ok"] and r["rows"] == got.height == 18, "every row, not the 5 shown"
    assert set(got["TAX_CODE"]) == {"YQ"} and got.schema["AMOUNT"] == pl.Float64
    s = E.drill(job, "active", [{"column": "TAX_CODE", "values": ["XT"]}], export=str(tmp_path / "xt.csv"))
    assert s["ok"] and s["rows"] > 0 and (tmp_path / "xt.csv").read_text().splitlines()[0].startswith("DOC_NO")


def test_a_setup_s_rows_behind_a_bar_saved(data, tmp_path):
    tmp, f = data
    ws = {"groups": [{"name": "Sales", "files": [str(f["jan"]), str(f["feb"])], "setup": {"columns": cols("DOC_NO", "TAX_CODE", "AMOUNT")}}],
          "output": {"folder": str(tmp / "out"), "format": "csv"}}
    ws = W.normalize(ws)
    rep = {"table": "Sales", "analysis": {"items": []}}
    r = W.drill(ws, rep, "all", [{"column": "TAX_CODE", "values": ["YR"]}], export=str(tmp_path / "yr.parquet"))
    assert r["ok"] and pl.read_parquet(r["written"][0]).height == r["rows"] == 18


def analysed(f):
    job = {"files": [str(f["jan"])], "analysis": {"items": [
        {"id": "b", "kind": "breakdown", "name": "By code", "by": {"column": "TAX_CODE"},
         "values": [{"column": "AMOUNT", "agg": "sum"}, {"column": "AMOUNT", "agg": "count"}]},
        {"id": "k", "kind": "kpi", "name": "Total", "values": [{"column": "AMOUNT", "agg": "sum"}]}]},
        "summaries": {"tabs": [{"id": "t", "name": "Code by currency", "pivot": {
            "rows": [{"column": "TAX_CODE"}], "cols": [{"column": "CURRENCY"}], "values": [{"column": "AMOUNT", "agg": "sum"}]}}]}}
    return E.analyse(job, "active")


def test_dashboard_and_summary_tables_as_parquet(data):
    tmp, f = data
    res = analysed(f)
    frames = dict(E.analysis_frames(res, {"analysis": {"export": True}, "summaries": {"export": True}}))
    assert list(frames) == ["By code", "Total", "Code by currency"]
    by = frames["By code"]
    assert by.columns == ["TAX_CODE", "Sum of AMOUNT", "Count — filled cells of AMOUNT", "ROW_KIND"]
    assert by.schema["Sum of AMOUNT"] == pl.Float64 and by.filter(pl.col("ROW_KIND") == "total").height == 1
    data_rows = by.filter(pl.col("ROW_KIND") == "data")
    assert abs(data_rows["Sum of AMOUNT"].sum() - by.filter(pl.col("ROW_KIND") == "total")["Sum of AMOUNT"][0]) < 1e-9
    pv = frames["Code by currency"]
    assert pv.columns[:4] == ["Sum of AMOUNT · TAX_CODE", "AED · Sum of AMOUNT", "USD · Sum of AMOUNT", "Grand Total · Sum of AMOUNT"]


def test_export_analysis_writes_a_parquet_file_per_table(data, tmp_path):
    import app
    app._load_modules()
    tmp, f = data
    r = app.Api().export_analysis({"result": analysed(f), "parts": ["dashboard", "summaries"], "format": "parquet",
                                   "path": str(tmp_path / "month.parquet")})
    names = sorted(p.split("/")[-1].split("\\")[-1] for p in r["written"])
    assert r["ok"] and names == ["month_By code.parquet", "month_Code by currency.parquet", "month_Total.parquet"]
    assert pl.read_parquet(tmp_path / "month_Total.parquet")["Sum of AMOUNT"].dtype == pl.Float64


def test_a_small_table_in_the_format_chosen(tmp_path):
    import datamgr as D
    r = D.write_rows({"columns": ["FILE", "AMOUNT"], "rows": [["a.pdf", "1,250.00"], ["b.pdf", "3"]], "path": str(tmp_path / "t.parquet")})
    got = pl.read_parquet(r["path"])
    assert got.schema == {"FILE": pl.String, "AMOUNT": pl.Float64} and got["AMOUNT"].to_list() == [1250.0, 3.0]


def test_the_save_dialog_offers_the_chosen_type_first():
    import app
    assert app._save_types("parquet")[0] == "Parquet (*.parquet)"
    assert app._save_types("csv", "xlsx", "csv", "parquet") == ("CSV (*.csv)", "Excel workbook (*.xlsx)", "Parquet (*.parquet)")

    class Fake:
        def save_dialog(self, p):
            assert p["types"][0] == "Parquet (*.parquet)" and p["filename"].endswith(".parquet")
            return {"path": "/x/rows.xlsx"}            # typed the wrong ending: the format chosen wins
    assert Path(app._ask_path(Fake(), "rows.parquet", "", "parquet")) == Path("/x/rows.parquet")
