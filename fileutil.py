"""Reading and creating files: PDF, Word, Excel, CSV and text."""
import csv
import re
from pathlib import Path

from config import FILES_DIR

ARABIC_RE = re.compile(r"[؀-ۿ]")
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".py", ".js", ".html", ".xml", ".log", ".yaml", ".yml", ".ini"}


def user_dir(chat_id: int) -> Path:
    d = FILES_DIR / str(chat_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def safe_path(chat_id: int, filename: str) -> Path:
    """Keep every file inside the user's own folder (no ../ tricks)."""
    name = Path(filename).name.strip() or "file.txt"
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    return user_dir(chat_id) / name


def list_files(chat_id: int):
    d = user_dir(chat_id)
    return [{"name": p.name, "size_kb": round(p.stat().st_size / 1024, 1)}
            for p in sorted(d.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True) if p.is_file()]


def extract_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        parts = []
        for i, page in enumerate(reader.pages, 1):
            parts.append(f"--- صفحة {i} ---\n{page.extract_text() or ''}")
        return "\n".join(parts)
    if ext == ".docx":
        import docx
        d = docx.Document(str(path))
        lines = [p.text for p in d.paragraphs]
        for t in d.tables:
            for row in t.rows:
                lines.append(" | ".join(c.text for c in row.cells))
        return "\n".join(lines)
    if ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
        lines = []
        for ws in wb.worksheets:
            lines.append(f"=== شيت: {ws.title} ===")
            for row in ws.iter_rows(values_only=True):
                if any(v is not None for v in row):
                    lines.append(" | ".join("" if v is None else str(v) for v in row))
        return "\n".join(lines)
    if ext in TEXT_EXT or ext == "":
        return path.read_text(encoding="utf-8", errors="replace")
    raise ValueError(f"نوع الملف {ext} غير مدعوم للقراءة")


# ---------- creating files ----------
def _set_rtl(paragraph):
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    ppr = paragraph._p.get_or_add_pPr()
    bidi = OxmlElement("w:bidi")
    bidi.set(qn("w:val"), "1")
    ppr.append(bidi)
    for run in paragraph.runs:
        rpr = run._r.get_or_add_rPr()
        rtl = OxmlElement("w:rtl")
        rtl.set(qn("w:val"), "1")
        rpr.append(rtl)


def _add_inline(paragraph, text):
    """Supports **bold** inside a line."""
    for i, chunk in enumerate(re.split(r"\*\*", text)):
        if chunk:
            paragraph.add_run(chunk).bold = (i % 2 == 1)


def create_docx(path: Path, content: str, title: str | None = None):
    import docx
    d = docx.Document()
    rtl = bool(ARABIC_RE.search(content))
    if title:
        p = d.add_heading(title, level=0)
        if rtl:
            _set_rtl(p)
    table_rows = []

    def flush_table():
        if not table_rows:
            return
        cols = max(len(r) for r in table_rows)
        t = d.add_table(rows=0, cols=cols)
        t.style = "Table Grid"
        for r in table_rows:
            cells = t.add_row().cells
            for i, v in enumerate(r):
                cells[i].text = v
        table_rows.clear()

    for raw in content.splitlines():
        line = raw.rstrip()
        if line.strip().startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                table_rows.append(cells)
            continue
        flush_table()
        if not line.strip():
            continue
        m = re.match(r"^(#{1,4})\s+(.*)", line)
        if m:
            p = d.add_heading(m.group(2), level=len(m.group(1)))
        elif re.match(r"^\s*[-*•]\s+", line):
            p = d.add_paragraph(style="List Bullet")
            _add_inline(p, re.sub(r"^\s*[-*•]\s+", "", line))
        elif re.match(r"^\s*\d+[.)]\s+", line):
            p = d.add_paragraph(style="List Number")
            _add_inline(p, re.sub(r"^\s*\d+[.)]\s+", "", line))
        else:
            p = d.add_paragraph()
            _add_inline(p, line)
        if rtl:
            _set_rtl(p)
    flush_table()
    d.save(str(path))


def create_xlsx(path: Path, rows: list, sheet_name: str = "Sheet1"):
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name[:31]
    for r in rows:
        ws.append([_num(v) for v in r])
    if rows:
        for c in ws[1]:
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="DDEBF7")
        for col in ws.columns:
            width = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 60)
        if any(ARABIC_RE.search(str(v)) for r in rows for v in r):
            ws.sheet_view.rightToLeft = True
    wb.save(str(path))


def _num(v):
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        try:
            return int(s) if re.fullmatch(r"-?\d+", s) else float(s) if re.fullmatch(r"-?\d+\.\d+", s) else v
        except ValueError:
            return v
    return v


def create_csv(path: Path, rows: list):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(rows)
