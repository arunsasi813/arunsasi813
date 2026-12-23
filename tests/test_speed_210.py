"""2.11's faster paths give the same answers: parallel zip, the width scan, day order."""

import zipfile
import zlib

import openpyxl
import polars as pl
import pytest

import analysis as A
import engine as E


def test_blocks_deflated_on_threads_are_one_ordinary_stream():
    blocks = [bytes([i % 251]) * (50_000 + i) + str(i).encode() * 99 for i in range(40)] + [b""]
    c = E.ParallelDeflate(1, 4)
    raw = b"".join(c.compress(b) for b in blocks) + c.flush()
    d = zlib.decompressobj(-15)
    assert d.decompress(raw) == b"".join(blocks) and d.eof and d.unused_data == b""


@pytest.mark.parametrize("threads", [1, 4])
def test_a_big_sheet_reads_back_whole(tmp_path, monkeypatch, threads):
    monkeypatch.setattr(E, "XLSX_THREADS", threads)
    n = 30_000
    df = pl.DataFrame({c: [f"{c}{i} & é" for i in range(n)] for c in "ABCDEFGH"})
    p = E.write_xlsx_book(tmp_path / "b.xlsx", [{"name": "S", "lf": df.lazy(), "rows": n}], {"header": True})
    assert zipfile.ZipFile(p).testzip() is None
    rows = list(openpyxl.load_workbook(p, read_only=True)["S"].iter_rows(values_only=True))
    assert len(rows) == n + 1 and rows[-1] == tuple(f"{c}{n - 1} & é" for c in "ABCDEFGH")


@pytest.mark.parametrize("nl", ["\n", "\r\n"])
@pytest.mark.parametrize("sep", [",", "|", "\t"])
def test_the_widest_line_wherever_it_is(tmp_path, nl, sep):
    for wide_at in (3, 9_000, 39_999):
        p = tmp_path / f"w{wide_at}{len(nl)}{ord(sep)}.txt"
        p.write_bytes(nl.join(["title" + sep * 30, "a" + sep + "b"] + [
            sep.join("x" * (9 if i == wide_at else 2)) for i in range(40_000)]).encode())
        assert E._data_width(p, 2, sep, '"') == 9, "the title above the data doesn't count"
        assert E._data_width(p, 0, sep, '"') == 31


def test_the_line_count_agrees_with_plain_python():
    import random
    r = random.Random(3)
    block = "\n".join("," * r.randint(0, 40) + "é" * r.randint(0, 9) for _ in range(20_000)).encode() + b"\n\xff\xfe,,\n\n"
    assert E._most_in_a_line(block, b",") == max(ln.count(b",") for ln in block.split(b"\n"))
    odd = b"\x01\x02\x1f" + block                      # no character free to stand in: Python counts
    assert E._most_in_a_line(odd, b",") == max(ln.count(b",") for ln in odd.split(b"\n"))


@pytest.mark.parametrize("as_facet", [False, True])
def test_days_run_in_calendar_order(as_facet):
    days = ["01/09/2019", "15/01/2019", "02/01/2019", "31/12/2018", "", "28/02/2020"]
    lf = pl.DataFrame({"D": days, "V": ["1"] * 6}).lazy()
    want = ["2018-12-31", "2019-01-02", "2019-01-15", "2019-09-01", "2020-02-28"]
    if as_facet:
        got = [v["value"] for v in A.facets(lf, {"column": "D", "group": "day"}, ["D", "V"])["values"]]
    else:
        t = A.pivot(lf, {"rows": [{"column": "D", "group": "day"}], "values": [{"column": "V", "agg": "sum"}]})
        got = [r[0] for r, k in zip(A.table_rows(t)[0], A.kinds(t)) if k == "data"]
    assert got[:5] == want and len(got) == 6, got
