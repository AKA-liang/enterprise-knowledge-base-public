import pytest

from scripts.export_restart_stage_audit import observed_error_codes

pytestmark = pytest.mark.acceptance("API01", "API04", "EXT04")


def test_audit_retains_numeric_mcp_and_string_http_errors_without_coercion():
    values = ["ORIGIN_NOT_ALLOWED", -32600, -32700, None, -32600, 0, "-32600"]
    observed = [({}, {"safe_error": code}) for code in values]
    assert observed_error_codes(observed) == [-32700, -32600, 0, "-32600", "ORIGIN_NOT_ALLOWED"]


@pytest.mark.parametrize("invalid", [False, 2.5, {}, []])
def test_audit_rejects_invalid_error_types_instead_of_rewriting_evidence(invalid):
    with pytest.raises(ValueError):
        observed_error_codes([({}, {"safe_error": invalid})])
