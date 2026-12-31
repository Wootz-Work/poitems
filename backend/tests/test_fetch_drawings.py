"""The BOM tool's /fetch-drawings: rows kept in the secure drawings store (no old Drawing link)."""
import importlib
import os
import re
import sys
import types
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import po_assemblies as pa  # noqa: E402

LINK, FILE_ID, NAME = pa.DWG["drawing"], pa.DWG["fileId"], pa.DWG["fileName"]
GLIDE_LINK = "https://storage.googleapis.com/glide-prod.appspot.com/uploads-v2/x/pub/B-1%20top.pdf"
REAL_ASYNC_CLIENT = httpx.AsyncClient


def old_extract_drawing_number(url):
    """main.py's extract_drawing_number before this change, to check the old-link path is unchanged."""
    if not url:
        return ""
    match = re.search(r"/([^/]+)\.pdf$", url, re.IGNORECASE)
    return match.group(1) if match else ""


def drawing_row(link=None, file_id=None, name=None, project="Proj", part="ASM-1"):
    row = {"$rowID": "r1", pa.DWG["project"]: project, pa.DWG["partNumber"]: part, pa.DWG["partName"]: "Frame"}
    for column, value in ((LINK, link), (FILE_ID, file_id), (NAME, name)):
        if value is not None:
            row[column] = value
    return row


def test_link_drawing_number_is_unchanged():
    for url in [
        None, "", GLIDE_LINK, "https://x.test/a/A-2.PDF", "https://x.test/a/a.png", "https://x.test/a.pdf?x=1",
        "no-slash.pdf", "https://res.cloudinary.com/c/raw/upload/v1/missing-pdfs/C-3",
    ]:
        assert pa.link_drawing_number(url) == old_extract_drawing_number(url)


@pytest.mark.parametrize("dv_on", [False, True])
def test_link_only_row_is_listed_as_before(dv_on):
    assert pa.bom_drawing_entry(drawing_row(link=GLIDE_LINK), dv_on) == {
        "project": "Proj", "partNumber": "ASM-1", "partName": "Frame",
        "drawingLink": GLIDE_LINK, "drawingNumber": "B-1%20top", "fileId": None,
    }


@pytest.mark.parametrize("dv_on", [False, True])
def test_secure_store_only_row_is_named_by_its_file_name(dv_on):
    entry = pa.bom_drawing_entry(drawing_row(file_id="f-1", name="PCR-2 child.pdf"), dv_on)
    # Before: drawingNumber "" (no link). Now the file's name, URL-encoded like a link's, which the page decodes.
    assert entry["drawingNumber"] == "PCR-2%20child"
    assert unquote(entry["drawingNumber"]) == "PCR-2 child"
    assert entry["fileId"] == "f-1"
    assert entry["drawingLink"] is None  # no file-service link is made


@pytest.mark.parametrize("dv_on", [False, True])
def test_row_with_both_keeps_the_old_links_number_switch_on_or_off(dv_on):
    # A migrated row's stored name is its latest update's ("B-1 rev2"), not the drawing number Glide uses.
    row = drawing_row(link="https://x.test/B-1.pdf", file_id="f-2", name="B-1 rev2.pdf")
    assert pa.bom_drawing_entry(row, dv_on)["drawingNumber"] == "B-1"
    assert pa.bom_drawing_entry(row, dv_on)["fileId"] == "f-2"


def test_file_id_without_a_name_falls_back_to_the_link():
    assert pa.bom_drawing_entry(drawing_row(link="https://x.test/B-1.pdf", file_id="f-2", name=" "), True)[
        "drawingNumber"] == "B-1"
    entry = pa.bom_drawing_entry(drawing_row(file_id="f-2"), True)
    assert (entry["drawingNumber"], entry["fileId"]) == ("", "f-2")


@pytest.mark.parametrize("dv_on", [False, True])
def test_name_without_a_file_id_is_not_used(dv_on):
    assert pa.bom_drawing_entry(drawing_row(name="X-1.pdf"), dv_on)["drawingNumber"] == ""
    assert pa.bom_drawing_entry(drawing_row(link="https://x.test/B-1.pdf", name="X-1.pdf"), dv_on)[
        "drawingNumber"] == "B-1"


def test_file_names_survive_the_pages_decoding():
    # The page runs decodeURIComponent on every drawingNumber: a stray "%" would throw and empty its whole list.
    for name in ["50% A#2 rev?.pdf", "Ø12 shaft/plate.PDF", "a+b&c=d.pdf", "plain"]:
        number = pa.bom_drawing_entry(drawing_row(file_id="f", name=name), True)["drawingNumber"]
        assert re.fullmatch(r"(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2})*", number)
        assert unquote(number) == pa.file_name_number(name)


def test_bom_drawing_rows_filters_by_project_and_part_exactly():
    rows = [
        drawing_row(link="https://x.test/B-1.pdf"),
        drawing_row(file_id="f-1", name="C-2.pdf"),
        drawing_row(),  # no file at all: listed with no name, as before
        drawing_row(link="https://x.test/D-4.pdf", project="Other"),
        drawing_row(link="https://x.test/E-5.pdf", part="asm-1"),
    ]
    out = pa.bom_drawing_rows(rows, "Proj", "ASM-1", dv_on=False)
    assert [r["drawingNumber"] for r in out] == ["B-1", "C-2", ""]


# --- The endpoint in main.py ------------------------------------------------------------

@pytest.fixture
def main(monkeypatch):
    pytest.importorskip("fpdf")
    pytest.importorskip("cloudinary")
    for name in ("cv2", "numpy", "requests"):  # OCR deps, not used by /fetch-drawings
        try:
            importlib.import_module(name)
        except ImportError:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.delitem(sys.modules, "main", raising=False)
    module = importlib.import_module("main")
    yield module
    sys.modules.pop("main", None)


def fetch(main, monkeypatch, rows):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=[{"rows": rows}])

    mock = httpx.MockTransport(handler)
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda *a, **kw: REAL_ASYNC_CLIENT(*a, transport=mock, **kw))
    res = TestClient(main.app).post("/fetch-drawings", json={"project": "Proj", "part": "ASM-1"})
    assert res.status_code == 200
    assert {str(c.url) for c in calls} == {"https://api.glideapp.io/api/function/queryTables"}  # Glide only
    return res.json()["rows"]


def test_fetch_drawings_lists_secure_store_rows(main, monkeypatch):
    monkeypatch.delenv("DV_FILES_URL", raising=False)
    monkeypatch.delenv("DV_FILES_SECRET", raising=False)
    rows = [
        drawing_row(link=GLIDE_LINK),
        drawing_row(file_id="f-1", name="PCR-2 child.pdf"),
        drawing_row(link="https://x.test/B-2.pdf", file_id="f-2", name="B-2 rev2.pdf"),
        drawing_row(link="https://x.test/Z-9.pdf", project="Other"),
    ]
    out = fetch(main, monkeypatch, rows)
    assert [(r["drawingNumber"], r["fileId"]) for r in out] == [
        ("B-1%20top", None), ("PCR-2%20child", "f-1"), ("B-2", "f-2"),
    ]

    monkeypatch.setenv("DV_FILES_URL", "https://files.test")
    monkeypatch.setenv("DV_FILES_SECRET", "s")
    monkeypatch.setenv("DV_FILES_USER", "robot@wootz.work")
    out = fetch(main, monkeypatch, rows)
    assert [r["drawingNumber"] for r in out] == ["B-1%20top", "PCR-2%20child", "B-2"]
