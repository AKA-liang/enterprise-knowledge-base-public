"""Bounded native parsing. Original saved values and positions are never synthesized."""

import hashlib
import io
import json
import re
import subprocess
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from app.restart.knowledge_schemas import SourceAnchor

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


class ParseLimited(ValueError):
    def __init__(self, code="PROCESSING_LIMITED"):
        self.code = code
        super().__init__(code)


@dataclass
class Block:
    text: str
    position: dict
    quality: str = "reliable"
    confidence: float | None = None
    table: dict | None = None
    provenance: dict = field(default_factory=dict)


@dataclass
class ParseResult:
    blocks: list[Block]
    profile: str


def xml(data):
    if len(data) > 16 * 1024 * 1024 or b"<!DOCTYPE" in data.upper():
        raise ParseLimited("PARSER_RESOURCE_LIMIT")
    return ET.fromstring(data)


def archive(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    info = z.infolist()
    if (
        len(info) > 20000
        or sum(i.file_size for i in info) > 256 * 1024 * 1024
        or any(i.file_size > 32 * 1024 * 1024 for i in info)
        or len({i.filename for i in info}) != len(info)
    ):
        raise ParseLimited("PARSER_RESOURCE_LIMIT")
    return z


def text_bytes(data):
    for encoding in (
        ["utf-16"] if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ["utf-8-sig", "gb18030"]
    ):
        try:
            text = data.decode(encoding)
            if "\x00" not in text:
                return text, encoding
        except UnicodeError:
            pass
    raise ParseLimited("TEXT_ENCODING_UNSUPPORTED")


def plain(data):
    text, encoding = text_bytes(data)
    return [
        Block(
            line,
            {
                "kind": "paragraph",
                "paragraph_start": n,
                "paragraph_end": n,
                "line_start": n,
                "line_end": n,
            },
            provenance={"encoding": encoding},
        )
        for n, line in enumerate(text.splitlines(), 1)
        if line.strip()
    ]


def docx(data):
    with archive(data) as z:
        root = xml(z.read("word/document.xml"))
        if any(e.tag in {W + "altChunk", W + "object"} for e in root.iter()):
            raise ParseLimited("DOCUMENT_CONTENT_UNSUPPORTED")
        parts = [("word/document.xml", root)]
        for name in sorted(z.namelist()):
            if re.fullmatch(r"word/(?:header|footer)\d+\.xml", name):
                parts.append((name, xml(z.read(name))))
        result = []
        for part, tree in parts:
            for n, p in enumerate(tree.iter(W + "p"), 1):
                text = "".join(
                    e.text or ""
                    if e.tag == W + "t"
                    else "\t"
                    if e.tag == W + "tab"
                    else "\n"
                    if e.tag == W + "br"
                    else ""
                    for e in p.iter()
                )
                if text.strip():
                    result.append(
                        Block(
                            text,
                            {
                                "kind": "paragraph",
                                "paragraph_start": n,
                                "paragraph_end": n,
                                "block_path": f"{part}/p/{n}",
                            },
                        )
                    )
        return result


def pptx(data):
    with archive(data) as z:
        presentation = xml(z.read("ppt/presentation.xml"))
        rels = {
            e.attrib["Id"]: e.attrib["Target"]
            for e in xml(z.read("ppt/_rels/presentation.xml.rels"))
        }
        result = []
        ns = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
        for n, slide in enumerate(presentation.iter(ns + "sldId"), 1):
            target = rels[slide.attrib[R + "id"]]
            name = target.lstrip("/") if target.startswith("/") else "ppt/" + target
            if ".." in Path(name).parts:
                raise ParseLimited("DOCUMENT_CONTENT_UNSUPPORTED")
            tree = xml(z.read(name))
            texts = ["".join(e.text or "" for e in p.iter(A + "t")) for p in tree.iter(A + "p")]
            for ordinal, text in enumerate(texts, 1):
                if text.strip():
                    result.append(
                        Block(
                            text,
                            {"kind": "slide", "slide": n, "block_path": f"slide/{n}/p/{ordinal}"},
                        )
                    )
        return result


def xlsx(data, max_units):
    """Read XML values verbatim; opening this parser never invokes a spreadsheet engine."""
    with archive(data) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            shared = [
                "".join(e.text or "" for e in item.iter(S + "t"))
                for item in xml(z.read("xl/sharedStrings.xml"))
            ]
        rels = {
            e.attrib["Id"]: e.attrib["Target"] for e in xml(z.read("xl/_rels/workbook.xml.rels"))
        }
        result, total = [], 0
        for sheet in xml(z.read("xl/workbook.xml")).iter(S + "sheet"):
            target = rels[sheet.attrib[R + "id"]]
            name = target.lstrip("/") if target.startswith("/") else "xl/" + target
            if ".." in Path(name).parts:
                raise ParseLimited("DOCUMENT_CONTENT_UNSUPPORTED")
            tree = xml(z.read(name))
            cells = {}
            hidden_rows = set()
            hidden_cols = set()
            merges = [m.attrib["ref"] for m in tree.iter(S + "mergeCell")]
            for col in tree.iter(S + "col"):
                if col.attrib.get("hidden") == "1":
                    start, end = int(col.attrib["min"]), int(col.attrib["max"])
                    if end - start > max_units:
                        raise ParseLimited("PARSER_RESOURCE_LIMIT")
                    hidden_cols.update(range(start, end + 1))
            max_row = max_col = 0
            for row in tree.iter(S + "row"):
                if row.attrib.get("hidden") == "1":
                    hidden_rows.add(int(row.attrib["r"]))
                for c in row.findall(S + "c"):
                    row_n, col_n = coordinates(c.attrib["r"])
                    max_row, max_col = max(max_row, row_n), max(max_col, col_n)
                    if max_row * max_col > max_units:
                        raise ParseLimited("PARSER_RESOURCE_LIMIT")
                    raw, formula = c.find(S + "v"), c.find(S + "f")
                    typ = c.attrib.get("t", "n")
                    value = raw.text if raw is not None else None
                    if typ == "s" and value is not None:
                        value = shared[int(value)]
                    if typ == "inlineStr":
                        value = "".join(e.text or "" for e in c.iter(S + "t"))
                    formula_text = None
                    if formula is not None:
                        # Shared/array formula reconstruction would be calculation/inference.
                        if not formula.text or formula.attrib.get("t") in {"shared", "array"}:
                            raise ParseLimited("FORMULA_REPRESENTATION_UNSUPPORTED")
                        formula_text = "=" + formula.text
                    cells[(row_n, col_n)] = cell(
                        value,
                        typ,
                        formula_text,
                        "missing"
                        if formula is not None and value is None
                        else "present"
                        if formula is not None
                        else "not_formula",
                    ) | {"style_ref": c.attrib.get("s")}
            total += max_row * max_col
            if total > max_units:
                raise ParseLimited("PARSER_RESOURCE_LIMIT")
            for row_n in range(1, max_row + 1):
                row_cells = []
                for col_n in range(1, max_col + 1):
                    address = f"{column_name(col_n)}{row_n}"
                    row_cells.append(
                        cells.get((row_n, col_n), cell(None, "empty"))
                        | {
                            "address": address,
                            "hidden_row": row_n in hidden_rows,
                            "hidden_column": col_n in hidden_cols,
                            "merge_range": next(
                                (m for m in merges if in_range(row_n, col_n, m)), None
                            ),
                        }
                    )
                result.append(
                    table_row(
                        sheet.attrib["name"], row_n, row_cells, sheet.attrib.get("state", "visible")
                    )
                )
        return result


def cell(value, typ, formula=None, cached="not_formula"):
    return {
        "value_type": typ,
        "saved_value": value,
        "display_text": "[缺少已保存结果]"
        if cached == "missing"
        else str(value if value is not None else ""),
        "formula": formula,
        "cached_result_state": cached,
    }


def coordinates(address):
    match = re.fullmatch(r"([A-Z]+)([1-9][0-9]*)", address.upper().replace("$", ""))
    if not match:
        raise ParseLimited("SOURCE_POSITION_INVALID")
    col = 0
    for c in match[1]:
        col = col * 26 + ord(c) - 64
    return int(match[2]), col


def column_name(n):
    result = ""
    while n:
        n, r = divmod(n - 1, 26)
        result = chr(65 + r) + result
    return result


def in_range(row, col, value):
    parts = value.split(":")
    r1, c1 = coordinates(parts[0])
    r2, c2 = coordinates(parts[-1])
    return r1 <= row <= r2 and c1 <= col <= c2


def table_row(sheet, n, cells, state="visible"):
    region = f"A{n}:{column_name(len(cells))}{n}"
    return Block(
        "\t".join(c["display_text"] for c in cells),
        {
            "kind": "spreadsheet",
            "sheet": sheet,
            "row_start": n,
            "row_end": n,
            "column_start": 1,
            "column_end": len(cells),
            "cell_range": region,
        },
        table={"cells": cells, "sheet_state": state},
    )


def parse(data, filename, settings, *, work_root=None, native_profile=None):
    suffix = Path(filename).suffix.lower()
    if suffix in {".txt", ".md"}:
        blocks = plain(data)
    elif suffix == ".docx":
        blocks = docx(data)
    elif suffix == ".pptx":
        blocks = pptx(data)
    elif suffix == ".xlsx":
        blocks = xlsx(data, settings.parser_max_units)
    elif suffix == ".xls":
        from app.restart.parsing_office import xls

        blocks = xls(data, settings.parser_max_units)
    elif suffix in {".doc", ".ppt"}:
        from app.restart.parsing_office import old_office

        blocks = old_office(data, suffix, settings, work_root, native_profile)
    elif suffix == ".pdf" or suffix in {".png", ".jpg", ".jpeg", ".tif", ".tiff"}:
        from app.restart.parsing_images import images

        blocks = images(data, suffix, settings)
    else:
        raise ParseLimited("FORMAT_UNSUPPORTED")
    if not blocks:
        raise ParseLimited("NO_SEARCHABLE_CONTENT")
    if (
        len(blocks) > settings.parser_max_units
        or sum(len(b.text) for b in blocks) > settings.parser_max_text_chars
    ):
        raise ParseLimited("PARSER_RESOURCE_LIMIT")
    return ParseResult(blocks, "native-original-v1")


class NativeProcessor:
    restricted = True
    evidence_kind = "real"
    profile = "native-original-v1"
    version_aware = True

    def __init__(self, settings):
        self.settings = settings
        self.ocr_authority = None

    def restricted_for(self, filename):
        return (
            self.settings.ocr_mode != "spark"
            or Path(filename or "").suffix.lower()
            not in {
                ".pdf",
                ".png",
                ".jpg",
                ".jpeg",
                ".tif",
                ".tiff",
                ".doc",
                ".ppt",
            }
            or self.settings.ocr_restricted_service
        )

    def process_version(self, data, *, filename, work_root):
        from contextlib import nullcontext
        from uuid import UUID

        from app.restart.native_profiles import NativeProfileStore

        try:
            owner = str(UUID(Path(work_root).name))
        except (TypeError, ValueError):
            owner = None
        manager = (
            NativeProfileStore(self.settings).allocate(owner)
            if owner and Path(filename).suffix.lower() in {".doc", ".ppt"}
            else nullcontext(None)
        )
        with manager as profile:
            return self._process_version(data, filename, work_root, profile)

    def _process_version(self, data, filename, work_root, native_profile):
        # A child process gives native libraries/converters a hard wall-time bound.
        request = {
            "filename": filename,
            "data": data.hex(),
            "settings": {
                n: str(getattr(self.settings, n))
                if isinstance(getattr(self.settings, n), Path)
                else getattr(self.settings, n)
                for n in (
                    "parser_max_units",
                    "parser_max_text_chars",
                    "parser_timeout_seconds",
                    "office_executable",
                    "ocr_mode",
                    "ocr_reliable_threshold",
                )
            },
            "work_root": str(work_root),
            "native_profile": str(native_profile) if native_profile else None,
        }
        if self.settings.ocr_mode == "spark":
            request["settings"].update(
                {
                    "ocr_base_url": self.settings.ocr_base_url,
                    "ocr_api_key": self.settings.ocr_api_key.get_secret_value(),
                    "ocr_timeout_seconds": self.settings.ocr_timeout_seconds,
                    "ocr_restricted_service": self.settings.ocr_restricted_service,
                    "ocr_authority": self.ocr_authority,
                }
            )
        import sys

        try:
            result = subprocess.run(
                [sys.executable, "-m", "app.restart.parsing"],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                timeout=self.settings.parser_timeout_seconds,
                check=True,
            )
            value = json.loads(result.stdout)
            if "error" in value:
                raise ParseLimited(value["error"])
            return ParseResult([Block(**b) for b in value["blocks"]], value["profile"])
        except (subprocess.SubprocessError, ValueError, KeyError) as exc:
            if isinstance(exc, ParseLimited):
                raise
            raise ParseLimited("PARSER_UNAVAILABLE") from exc


def bound_blocks(result, document_id, version_id):
    output = []
    for block in result.blocks:
        anchor = SourceAnchor(document_id=document_id, version_id=version_id, **block.position)
        # Split within a single source region; never join uncertain and reliable regions.
        for start in range(0, max(len(block.text), 1), 1800):
            output.append(
                {
                    "body": block.text[start : start + 1800],
                    "anchor": anchor.model_dump(mode="json"),
                    "quality": block.quality,
                    "confidence": block.confidence,
                    "table_data": block.table,
                    "provenance": block.provenance,
                }
            )
    return output


def manifest(rows):
    return (
        "restart-db-chunks:v1:"
        + hashlib.sha256(
            json.dumps(rows, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


if __name__ == "__main__":
    import sys
    from types import SimpleNamespace

    value = json.loads(sys.stdin.read())
    try:
        result = parse(
            bytes.fromhex(value["data"]),
            value["filename"],
            SimpleNamespace(**value["settings"]),
            work_root=value["work_root"],
            native_profile=value.get("native_profile"),
        )
        from dataclasses import asdict

        print(json.dumps({"blocks": [asdict(b) for b in result.blocks], "profile": result.profile}))
    except Exception as exc:
        print(
            json.dumps({"error": exc.code if isinstance(exc, ParseLimited) else "PARSING_FAILED"})
        )
