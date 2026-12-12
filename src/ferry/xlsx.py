"""A tiny .xlsx writer (one sheet, text and numbers, bold header, column widths). No dependencies."""

from __future__ import annotations

import zipfile
from xml.sax.saxutils import escape


NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def _col(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _clean(v) -> str:
    # XML 1.0 forbids most control characters; names from other systems may contain them
    ok = lambda o: (o >= 32 or o in (9, 10)) and not 0xD800 <= o <= 0xDFFF and o not in (0xFFFE, 0xFFFF)  # noqa: E731
    return escape("".join(ch for ch in str(v) if ok(ord(ch))), {'"': "&quot;"})


def _sheet_xml(rows: list[list], widths: list[int] | None, bold_rows) -> str:
    out = []
    for r, row in enumerate(rows):
        cells = []
        for c, v in enumerate(row):
            ref, style = f"{_col(c)}{r + 1}", ' s="1"' if r in bold_rows else ""
            if isinstance(v, bool) or v is None:
                v = "" if v is None else ("yes" if v else "no")
            if isinstance(v, (int, float)):
                cells.append(f'<c r="{ref}"{style}><v>{v}</v></c>')
            else:
                # text that starts with = + - @ would run as a formula in Excel: keep it as plain inline text
                cells.append(f'<c r="{ref}"{style} t="inlineStr"><is><t xml:space="preserve">{_clean(v)}</t></is></c>')
        out.append(f'<row r="{r + 1}">{"".join(cells)}</row>')
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths or []))
    return (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet {NS}>'
            f'<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" state="frozen"/></sheetView></sheetViews>'
            f'{"<cols>" + cols + "</cols>" if cols else ""}<sheetData>{"".join(out)}</sheetData></worksheet>')



def _sheet_name(name) -> str:
    """Excel's rules: at most 31 characters, none of []:*?/\\ ; cut before escaping so no entity is cut in half."""
    plain = "".join(ch for ch in str(name) if ch not in "[]:*?/\\").strip() or "Sheet"
    return _clean(plain[:31])


def write(path, sheet_name: str, rows: list[list], widths: list[int] | None = None, bold_rows: tuple[int, ...] = (0,)) -> None:
    """One sheet; rows[0] is the header. Numbers (int/float) become numeric cells, everything else text."""
    write_book(path, [(sheet_name, rows, widths, bold_rows)])


def write_book(path, sheets: list[tuple]) -> None:
    """Several sheets: [(name, rows, widths, bold_rows), ...]."""
    ns = NS
    n = len(sheets)
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        + "".join(f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                  for i in range(n)) +
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook {ns} '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
        + "".join(f'<sheet name="{_sheet_name(sh[0])}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, sh in enumerate(sheets))
        + '</sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(f'<Relationship Id="rId{i + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                  f'Target="worksheets/sheet{i + 1}.xml"/>' for i in range(n))
        + f'<Relationship Id="rId{n + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet {ns}>'
        '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
        '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs></styleSheet>',
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
        for i, (_, rows, widths, bold) in enumerate(sheets):
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", _sheet_xml(rows, widths, bold))
