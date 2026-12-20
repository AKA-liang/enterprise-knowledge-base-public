"""Old Office: read BIFF caches directly; verify conversion before exposing anchors."""

import io
import os
import struct
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from app.restart.parsing import (
    Block,
    ParseLimited,
    cell,
    column_name,
    docx,
    pptx,
    table_row,
    xml,
)


def records(stream, start=0):
    while start + 4 <= len(stream):
        kind, size = struct.unpack_from("<HH", stream, start)
        start += 4
        if start + size > len(stream):
            raise ParseLimited("OFFICE_CONTENT_INVALID")
        yield kind, stream[start : start + size]
        start += size


def xls(data, max_units):
    import olefile
    import xlrd
    from xlrd.formula import FMLA_TYPE_CELL, decompile_formula

    with olefile.OleFileIO(io.BytesIO(data)) as ole:
        stream = ole.openstream("Workbook" if ole.exists("Workbook") else "Book").read()
    book = xlrd.open_workbook(file_contents=data, formatting_info=True, on_demand=True)
    if book.biff_version != 80:
        raise ParseLimited("XLS_BIFF_VERSION_UNSUPPORTED")
    offsets = [struct.unpack_from("<I", b)[0] for k, b in records(stream) if k == 0x85]
    result, units = [], 0
    for sheet_n, sheet in enumerate(book.sheets()):
        units += sheet.nrows * sheet.ncols
        if units > max_units:
            raise ParseLimited("PARSER_RESOURCE_LIMIT")
        formulas = {}
        for kind, record in records(stream, offsets[sheet_n]):
            if kind == 0x0A:
                break
            if kind in {0x4BC, 0x221}:
                raise ParseLimited("FORMULA_REPRESENTATION_UNSUPPORTED")
            if kind == 6:
                r, c = struct.unpack_from("<HH", record)
                length = struct.unpack_from("<H", record, 20)[0]
                formula = decompile_formula(
                    book, record[22:], length, FMLA_TYPE_CELL, browx=r, bcolx=c
                )
                if formula is None or "?" in formula:
                    raise ParseLimited("FORMULA_REPRESENTATION_UNSUPPORTED")
                cache = record[6:14]
                missing = cache[6:8] == b"\xff\xff" and cache[0] == 3
                formulas[(r, c)] = ("=" + formula, missing)
        for row in range(sheet.nrows):
            cells = []
            for col in range(sheet.ncols):
                source = sheet.cell(row, col)
                value = repr(source.value) if isinstance(source.value, float) else source.value
                if source.ctype in {xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK}:
                    value = None
                formula, missing = formulas.get((row, col), (None, False))
                if missing:
                    value = None
                xf = book.xf_list[source.xf_index]
                cells.append(
                    cell(
                        value,
                        str(source.ctype),
                        formula,
                        "missing" if missing else "present" if formula else "not_formula",
                    )
                    | {
                        "address": f"{column_name(col + 1)}{row + 1}",
                        "number_format": book.format_map[xf.format_key].format_str,
                        "hidden_row": bool(
                            sheet.rowinfo_map.get(row) and sheet.rowinfo_map[row].hidden
                        ),
                        "hidden_column": bool(
                            sheet.colinfo_map.get(col) and sheet.colinfo_map[col].hidden
                        ),
                        "merge_range": next(
                            (
                                f"{column_name(c1 + 1)}{r1 + 1}:{column_name(c2)}{r2}"
                                for r1, r2, c1, c2 in sheet.merged_cells
                                if r1 <= row < r2 and c1 <= col < c2
                            ),
                            None,
                        ),
                    }
                )
            result.append(
                table_row(sheet.name, row + 1, cells, "hidden" if sheet.visibility else "visible")
            )
    book.release_resources()
    return result


def old_office(data, suffix, settings, work_root, native_profile=None):
    from contextlib import nullcontext

    executable = Path(settings.office_executable) if settings.office_executable else None
    if executable is None or not executable.is_file() or work_root is None:
        raise ParseLimited("OFFICE_CONVERTER_UNAVAILABLE")
    if native_profile:
        allocation = nullcontext(native_profile)
    else:
        root = Path(work_root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        allocation = tempfile.TemporaryDirectory(prefix="office-", dir=root)
    with allocation as directory:
        folder = Path(directory)
        original = folder / ("original" + suffix)
        original.write_bytes(data)
        temporary = folder / "tmp"
        temporary.mkdir(exist_ok=True)
        environment = dict(os.environ)
        environment.update({name: str(temporary) for name in ("TMP", "TEMP", "TMPDIR")})
        modern, flat = ("docx", "fodt") if suffix == ".doc" else ("pptx", "fodp")
        for output in (modern, flat):
            subprocess.run(
                [
                    str(executable),
                    "--headless",
                    "--nologo",
                    "--nodefault",
                    "--norestore",
                    "-env:UserInstallation=" + (folder / ("u-" + output)).as_uri(),
                    "--convert-to",
                    output,
                    "--outdir",
                    str(folder),
                    str(original),
                ],
                capture_output=True,
                env=environment,
                timeout=max(1, settings.parser_timeout_seconds // 3),
                check=True,
            )
        converted = folder / ("original." + modern)
        validation = folder / ("original." + flat)
        if not converted.is_file() or not validation.is_file():
            raise ParseLimited("OFFICE_CONVERSION_FAILED")
        blocks = docx(converted.read_bytes()) if suffix == ".doc" else pptx(converted.read_bytes())
        tree = xml(validation.read_bytes())
        text_ns = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
        draw = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}"
        if suffix == ".ppt":
            body_ns = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
            presentation = tree.find(".//" + body_ns + "presentation")
            pages = list(presentation.findall(draw + "page")) if presentation is not None else []
            if not pages:
                raise ParseLimited("OFFICE_CONTENT_OR_POSITION_UNVERIFIED")
            source_texts = []
            # Master-page templates and automatically generated note page numbers
            # are not slide content. Compare actual imported slide shapes per page.
            for n, page in enumerate(pages, 1):
                texts = [
                    "".join(p.itertext()).strip()
                    for shape in page
                    if not shape.tag.endswith("}notes")
                    for p in shape.iter(text_ns + "p")
                ]
                expected = [b.text.strip() for b in blocks if b.position["slide"] == n]
                if Counter(t for t in texts if t) != Counter(expected):
                    raise ParseLimited("OFFICE_CONTENT_OR_POSITION_UNVERIFIED")
                source_texts.extend(texts)
        else:
            source_texts = ["".join(p.itertext()).strip() for p in tree.iter(text_ns + "p")]
        # Two serialized imports must retain every nonempty content paragraph.
        # A mismatch (including unsupported embedded objects or lost cells)
        # makes the entire version limited, never a partially searchable conversion.
        if Counter(s for s in source_texts if s) != Counter(b.text.strip() for b in blocks):
            raise ParseLimited("OFFICE_CONTENT_OR_POSITION_UNVERIFIED")
        if suffix == ".ppt" and (
            not pages or any(b.position["slide"] > len(pages) for b in blocks)
        ):
            raise ParseLimited("OFFICE_CONTENT_OR_POSITION_UNVERIFIED")
        # Bind imported source nodes, not an invented PDF page number.
        if suffix == ".doc":
            body_ns = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
            body = tree.find(".//" + body_ns + "text")
            paragraphs = list(body.iter(text_ns + "p")) if body is not None else []
            if [
                "".join(p.itertext()).strip() for p in paragraphs if "".join(p.itertext()).strip()
            ] != [b.text.strip() for b in blocks]:
                raise ParseLimited("OFFICE_CONTENT_OR_POSITION_UNVERIFIED")
            texts = iter(
                (i, "".join(p.itertext()))
                for i, p in enumerate(paragraphs, 1)
                if "".join(p.itertext()).strip()
            )
            blocks = [
                Block(
                    b.text,
                    {
                        "kind": "paragraph",
                        "paragraph_start": i,
                        "paragraph_end": i,
                        "block_path": f"original-import/p/{i}",
                    },
                    provenance={"converter": "libreoffice-dual-import-v1"},
                )
                for b, (i, _) in zip(blocks, texts, strict=True)
            ]
        else:
            for block in blocks:
                block.provenance["converter"] = "libreoffice-dual-import-v1"
        return blocks
