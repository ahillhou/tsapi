"""
Read the rows of an uploaded .xlsx or .csv file (standard library only).

An .xlsx file is a zip of XML parts; only the first sheet's cell values
are read (no formulas, styles or macros run). Uploaded files are capped
in size before and after unzipping so a bad file can't fill memory.
"""

import csv
import io
import re
import xml.etree.ElementTree as ET
import zipfile

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_UNZIPPED_BYTES = 200 * 1024 * 1024

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


class SpreadsheetError(ValueError):
    """The file isn't a readable .xlsx or .csv."""


def read_rows(filename: str, content: bytes) -> list[list[str]]:
    """Rows of cell text (empty cells as ""), header row included."""

    if len(content) > MAX_UPLOAD_BYTES:
        raise SpreadsheetError(f"File is over {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")

    if content[:2] == b"PK":
        return _xlsx_rows(content)

    if (filename or "").lower().endswith((".xlsx", ".xlsm")):
        raise SpreadsheetError("Not a readable .xlsx file")

    return _csv_rows(content)


def _csv_rows(content: bytes) -> list[list[str]]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252", errors="replace")
    return [row for row in csv.reader(io.StringIO(text))]


def _col(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def _text(element) -> str:
    return "".join(t.text or "" for t in element.iter(f"{_NS}t"))


def _xlsx_rows(content: bytes) -> list[list[str]]:
    try:
        z = zipfile.ZipFile(io.BytesIO(content))
        if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED_BYTES:
            raise SpreadsheetError("File is too large once unzipped")

        names = set(z.namelist())
        workbook = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        targets = {r.get("Id"): r.get("Target") for r in rels}
        first = workbook.find(f"{_NS}sheets")[0]
        part = targets[first.get(_REL_ID)].lstrip("/")
        part = part if part.startswith("xl/") else "xl/" + part

        shared = []
        if "xl/sharedStrings.xml" in names:
            shared = [_text(si) for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall(f"{_NS}si")]

        rows = []
        for row in ET.fromstring(z.read(part)).iter(f"{_NS}row"):
            values = {}
            for cell in row.findall(f"{_NS}c"):
                kind = cell.get("t")
                v = cell.find(f"{_NS}v")
                if kind == "s" and v is not None:
                    value = shared[int(v.text)]
                elif kind == "inlineStr":
                    value = _text(cell)
                else:
                    value = v.text if v is not None else ""
                values[_col(cell.get("r"))] = value or ""
            rows.append([values.get(i, "") for i in range(max(values) + 1)] if values else [])
        return rows
    except SpreadsheetError:
        raise
    except (zipfile.BadZipFile, KeyError, IndexError, ValueError, AttributeError, ET.ParseError) as exc:
        raise SpreadsheetError(f"Not a readable .xlsx file ({type(exc).__name__})") from None
