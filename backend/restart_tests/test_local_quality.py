"""Acceptance must reject wrong locations and unrelated citations, even with a correct answer."""

import importlib.util
from copy import deepcopy
from pathlib import Path

import pytest

pytestmark = pytest.mark.acceptance("QA01", "QA03", "FMT03")

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "local_quality_host", ROOT / "scripts/verify_local_quality.py"
)
quality = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(quality)


def fixture():
    item = {"document_id": "doc", "version_id": "v1"}
    original = "标题\n任务最长 30 分钟\n链接最长 5 分钟\n".encode()
    source = {
        **item,
        "text": "任务最长 30 分钟",
        "anchor": {**item, "kind": "paragraph", "line_start": 2, "line_end": 2},
    }
    answer = {
        "status": "completed",
        "segments": [{"text": "最长 30 分钟。", "source_refs": ["used"]}],
        "citations": [
            {"citation_id": "used", "source_kind": "document", "visibility": "visible", **item}
        ],
    }
    return item, original, source, answer


def test_answer_requires_correct_version_location_and_actual_used_source():
    item, original, source, answer = fixture()
    result = quality.verify_grounded_answer(answer, item, "30", lambda _: source, original)
    assert result == {"used_citations": 1, "expected_fact_supported": True}


@pytest.mark.parametrize("failure", ["document", "version", "anchor_version", "line", "text"])
def test_source_cannot_pass_with_nonempty_but_wrong_location(failure):
    item, original, source, _ = fixture()
    if failure == "document":
        source["document_id"] = "other"
    elif failure == "version":
        source["version_id"] = "v2"
    elif failure == "anchor_version":
        source["anchor"]["version_id"] = "v2"
    elif failure == "line":
        source["anchor"].update(line_start=3, line_end=3)
    else:
        source["text"] += "，可以延长"
    with pytest.raises(quality.VerificationFailure):
        quality.verify_anchor(source, item, original)


def test_correct_value_elsewhere_in_citation_pool_does_not_support_answer():
    item, original, source, answer = fixture()
    unused = deepcopy(answer["citations"][0])
    unused["citation_id"] = "unused"
    answer["citations"].append(unused)
    wrong = {
        **source,
        "text": "链接最长 5 分钟",
        "anchor": {**source["anchor"], "line_start": 3, "line_end": 3},
    }
    with pytest.raises(quality.VerificationFailure, match="EXPECTED_FACT_NOT_SUPPORTED"):
        quality.verify_grounded_answer(
            answer, item, "30", lambda identity: source if identity == "unused" else wrong, original
        )


def test_correct_citation_on_another_segment_does_not_support_expected_fact():
    item, original, source, answer = fixture()
    answer["segments"] = [
        {"text": "最长 30 分钟。", "source_refs": []},
        {"text": "更多详情。", "source_refs": ["used"]},
    ]
    with pytest.raises(quality.VerificationFailure, match="EXPECTED_FACT_NOT_SUPPORTED"):
        quality.verify_grounded_answer(answer, item, "30", lambda _: source, original)


def test_numeric_expected_value_does_not_match_larger_number():
    assert quality.contains_value("最长 30 分钟", "30")
    assert not quality.contains_value("最长 130 分钟", "30")
    assert not quality.contains_value("最长 300 分钟", "30")


def test_numeric_value_in_wrong_fact_context_is_rejected():
    item, original, source, answer = fixture()
    with pytest.raises(quality.VerificationFailure, match="EXPECTED_FACT_NOT_SUPPORTED"):
        quality.verify_grounded_answer(
            answer, item, "30", lambda _: source, original, context="下载链接"
        )


@pytest.mark.parametrize(
    "status,segments", [("completed", []), ("evidence_insufficient", [{"text": "估计 100 元"}])]
)
def test_refusal_requires_explicit_outcome_without_generated_answer(status, segments):
    with pytest.raises(quality.VerificationFailure):
        quality.verify_refusal({"status": status, "segments": segments})


def test_refusal_without_answer_passes():
    quality.verify_refusal({"status": "evidence_insufficient", "segments": []})


def test_ocr_location_must_remain_inside_the_original_image():
    item = {"document_id": "doc", "version_id": "v1"}
    source = {
        **item,
        "anchor": {
            **item,
            "kind": "image_region",
            "image_width": 100,
            "image_height": 100,
            "bbox": [0, 0, 101, 50],
        },
    }
    with pytest.raises(quality.VerificationFailure, match="OUTSIDE_IMAGE"):
        quality.verify_anchor(source, item)


def test_pending_accepted_run_is_saved_before_polling_failure():
    class Client:
        def request(self, method, path, **kwargs):
            if method == "POST":
                return type(
                    "Response",
                    (),
                    {"json": lambda self: {"run_id": "accepted", "status": "queued"}},
                )()
            raise OSError("connection interrupted")

    saved = []
    record = {}
    with pytest.raises(OSError):
        quality.ask_case(
            Client(), {"document_id": "doc"}, "question", record, lambda: saved.append(dict(record))
        )
    assert saved == [{"run_id": "accepted", "status": "queued"}]
