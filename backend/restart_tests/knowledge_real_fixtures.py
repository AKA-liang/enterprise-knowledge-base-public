"""Local synthetic originals. LibreOffice is used only to manufacture old-format inputs."""

import io
import struct
import subprocess
import zipfile

from PIL import Image, ImageDraw, ImageFont


def make_files(root, settings):
    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation
    from pptx.util import Inches

    root.mkdir(parents=True, exist_ok=True)
    sentence = "合成项目青松负责人是林晓，登记编号为 C017。"
    (root / "text.txt").write_text(sentence + "\n\n原始保存值为42。", encoding="utf-8")
    (root / "text.md").write_text("# 合成资料\n" + sentence, encoding="utf-8")
    doc = Document()
    doc.add_paragraph(sentence)
    doc.add_paragraph("原始保存值为42。")
    doc.save(root / "word.docx")
    presentation = Presentation()
    for text in [sentence, "原始保存值为42。"]:
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(9), Inches(2)).text = text
    presentation.save(root / "slides.pptx")
    book = Workbook()
    sheet = book.active
    sheet.title = "原始台账"
    sheet.append(["项目", "负责人", "保存值", "公式值"])
    sheet.append(["青松", "林晓", 42, "=C2*2"])
    sheet.append([None, "重复", 42, None])
    sheet.append([None, "重复", 42, None])
    sheet.append(["缺少缓存", None, 0, "=C5*2"])
    book.save(root / "table.xlsx")
    for filename, target in [("word.docx", "doc"), ("slides.pptx", "ppt"), ("table.xlsx", "xls")]:
        subprocess.run(
            [
                str(settings.office_executable),
                "--headless",
                "--nologo",
                "--norestore",
                "-env:UserInstallation=" + (root / ("profile-" + target)).as_uri(),
                "--convert-to",
                target,
                "--outdir",
                str(root),
                str(root / filename),
            ],
            capture_output=True,
            timeout=90,
            check=True,
        )
        assert (root / (filename.rsplit(".", 1)[0] + "." + target)).is_file()

    # Deliberately disagree with the formula. A reader must return these saved
    # bytes, never calculate 84 from C2*2, even when a converter is installed.
    data = io.BytesIO()
    with zipfile.ZipFile(root / "table.xlsx") as source, zipfile.ZipFile(data, "w") as target:
        for name in source.namelist():
            value = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                value = value.replace(b"<f>C2*2</f><v></v>", b"<f>C2*2</f><v>999</v>")
            target.writestr(name, value)
    (root / "table.xlsx").write_bytes(data.getvalue())
    import olefile

    from app.restart.parsing_office import records

    with olefile.OleFileIO(root / "table.xls", write_mode=True) as ole:
        name = "Workbook" if ole.exists("Workbook") else "Book"
        stream = bytearray(ole.openstream(name).read())
        offset = 0
        changed = False
        for kind, record in records(stream):
            if kind == 6 and struct.unpack_from("<HH", record) == (1, 3):
                struct.pack_into("<d", stream, offset + 4 + 6, 777.0)
                changed = True
                break
            offset += len(record) + 4
        assert changed, "Synthetic BIFF cache not found."
        ole.write_stream(name, bytes(stream))

    image = Image.new("RGB", (1200, 440), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 38)
    draw.text((40, 15), "合成项目青松负责人：林晓", fill="black", font=font)
    for y in [100, 200, 300, 400]:
        draw.line((20, y, 1180, y), fill="black", width=2)
    for x in [20, 400, 780, 1180]:
        draw.line((x, 100, x, 400), fill="black", width=2)
    for y, values in [
        (125, ["名称", "编号", "保存值"]),
        (225, ["", "C017", "42"]),
        (325, ["", "C017", "42"]),
    ]:
        for x, text in zip([45, 425, 805], values, strict=True):
            draw.text((x, y), text, fill="black", font=font)
    image.save(root / "image.png")
    image.save(root / "image.jpg", quality=95)
    image.save(root / "image.tiff", save_all=True, append_images=[image])
    import pymupdf

    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((45, 60), sentence, fontname="china-s", fontsize=18)
        pdf.save(root / "text.pdf")
        page.set_rotation(90)
        pdf.save(root / "rotated.pdf")
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=600, height=220)
        page.insert_image(page.rect, filename=str(root / "image.png"))
        pdf.save(root / "scan.pdf")
    return sorted(p for p in root.iterdir() if p.is_file())
