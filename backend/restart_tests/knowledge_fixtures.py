"""Synthetic files and explicitly controlled services for restart knowledge tests."""

import io
import zipfile
from types import SimpleNamespace

from domain_fixtures import subject
from test_file_intake import ControlledScanner, begin_upload, candidate, send_parts

from app.restart.chat_model import ModelAnswer
from app.restart.file_worker import run_one


def upload(r, owner, data=None, filename="sample.txt", **extra):
    data = data if data is not None else "合成项目青松负责人是林晓，登记编号为 C017。".encode()
    created = send_parts(
        r,
        owner,
        begin_upload(
            r, owner, data, filename=filename, declared_format=filename.rsplit(".", 1)[-1], **extra
        ),
        data,
    )
    assert run_one(r.factory, r.settings, scanner=ControlledScanner())
    assert run_one(r.factory, r.settings)
    return candidate(r, owner, created)


def ask(r, owner, document_id=None, question="合成项目青松负责人是谁？", *, key=None, **extra):
    body = {"question": question}
    if document_id:
        body["selection"] = {"mode": "documents", "document_ids": [document_id]}
    body.update(extra)
    return r.request(
        "POST", "/api/v1/knowledge/chat-runs", body, subject=subject(r, owner), key=key
    )


class GroundedModel:
    restricted = False
    evidence_kind = "test"

    def __init__(self, outcome="completed"):
        self.calls, self.outcome = 0, outcome

    def answer(self, question, evidence):
        self.calls += 1
        self.evidence = evidence
        return ModelAnswer.model_validate(
            {
                "outcome": self.outcome,
                "segments": [
                    {
                        "kind": "excerpt",
                        "text": evidence[0]["text"],
                        "source_refs": [evidence[0]["ref"]],
                    }
                ]
                if self.outcome == "completed"
                else [],
            }
        )


def package(parts):
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return target.getvalue()


def workbook():
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    return package(
        {
            "xl/workbook.xml": f'<workbook xmlns="{ns}" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="原始台账" sheetId="1" r:id="r1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": '<Relationships><Relationship Id="r1" '
            'Target="worksheets/sheet1.xml"/></Relationships>',
            "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{ns}"><sheetData>'
            '<row r="1"><c r="B1" t="inlineStr"><is><t>保存值</t></is></c></row>'
            '<row r="2"><c r="B2"><v>42</v></c><c r="C2"><f>B2*2</f><v>84</v></c></row>'
            '<row r="3"><c r="B3"><v>42</v></c><c r="C3"><f>B3*2</f></c></row>'
            '<row r="4"><c r="B4"><v>0</v></c></row>'
            "</sheetData></worksheet>",
        }
    )


def parser_settings(**extra):
    return SimpleNamespace(
        parser_max_units=20000,
        parser_max_text_chars=4000000,
        parser_timeout_seconds=120,
        office_executable=None,
        ocr_mode="unavailable",
        ocr_reliable_threshold=0.9,
        **extra,
    )
