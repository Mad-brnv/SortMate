from __future__ import annotations
import json
from pathlib import Path

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".yaml", ".yml", ".xml",
    ".html", ".htm", ".log", ".ini", ".cfg", ".conf", ".py", ".js", ".ts", ".tsx",
    ".jsx", ".css", ".scss", ".sql", ".bat", ".cmd", ".ps1", ".sh", ".toml", ".tex",
    ".rtf", ".srt", ".vtt", ".eml", ".ics", ".properties", ".gradle", ".java", ".cs",
    ".cpp", ".h", ".hpp", ".go", ".rs", ".php", ".rb", ".swift", ".kt", ".dart",
}
SENSITIVE_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".ppk", ".asc"}
SENSITIVE_NAMES = {".env", ".npmrc", ".pypirc", "id_rsa", "id_ed25519", "credentials", "credentials.json"}


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1251", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clip(text: str, limit: int) -> str:
    text = text.replace("\x00", "")
    return text if len(text) <= limit else text[:limit] + "\n[Обрезано по лимиту приложения]"


def read_file_summary(path: Path, max_file_bytes: int, max_chars: int = 10000) -> tuple[str, str]:
    suffix, name = path.suffix.lower(), path.name.lower()
    if suffix in SENSITIVE_EXTENSIONS or name in SENSITIVE_NAMES or name.startswith(".env") or any(x in name for x in ("secret", "credential", "access_token")):
        return "metadata_only", "Файл похож на файл с секретами; содержимое не передаётся модели."
    try:
        size = path.stat().st_size
        if size > max_file_bytes:
            return "metadata_only", f"Файл превышает лимит чтения ({size} байт); используется только метаинформация."
        if suffix in TEXT_EXTENSIONS:
            text = _decode(path.read_bytes())
            if suffix == ".json":
                try:
                    text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
                except Exception:
                    pass
            return "text", _clip(text, max_chars)
        if suffix == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(str(path))
            text = "\n".join((p.extract_text() or "") for p in reader.pages[:12])
            return "pdf", _clip(text, max_chars)
        if suffix == ".docx":
            from docx import Document
            doc = Document(str(path))
            bits = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables[:10]:
                for row in table.rows[:25]:
                    bits.append(" | ".join(c.text for c in row.cells))
            return "docx", _clip("\n".join(bits), max_chars)
        if suffix in {".xlsx", ".xlsm"}:
            from openpyxl import load_workbook
            wb = load_workbook(path, read_only=True, data_only=True)
            bits = []
            for ws in wb.worksheets[:8]:
                bits.append(f"[Лист: {ws.title}]")
                for row in ws.iter_rows(max_row=25, max_col=12, values_only=True):
                    vals = [str(v)[:200] if v is not None else "" for v in row]
                    if any(vals): bits.append(" | ".join(vals))
            wb.close()
            return "spreadsheet", _clip("\n".join(bits), max_chars)
        if suffix == ".pptx":
            from pptx import Presentation
            deck = Presentation(str(path))
            bits = []
            for i, slide in enumerate(deck.slides[:20], 1):
                bits.append(f"[Слайд {i}]")
                for shape in slide.shapes:
                    if getattr(shape, "has_text_frame", False) and shape.text.strip(): bits.append(shape.text)
            return "presentation", _clip("\n".join(bits), max_chars)
        if suffix == ".odt":
            import zipfile, xml.etree.ElementTree as ET
            with zipfile.ZipFile(path) as z: raw = z.read("content.xml")
            root = ET.fromstring(raw)
            bits = [n.text for n in root.iter() if n.text and n.text.strip()]
            return "odt", _clip(" ".join(bits), max_chars)
        return "metadata_only", "Формат не поддерживается для чтения; доступно только имя, расширение, размер и путь."
    except Exception as exc:
        return "metadata_only", f"Не удалось извлечь содержимое ({type(exc).__name__})."
