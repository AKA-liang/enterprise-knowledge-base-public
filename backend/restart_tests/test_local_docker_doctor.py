"""Read-only diagnosis must remain bounded, precise and free of private contents."""

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "docker_doctor", ROOT / "scripts/local_docker_doctor.py"
)
doctor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(doctor)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (FileNotFoundError(), "DOCKER_CLI_MISSING"),
        (subprocess.TimeoutExpired("docker", 5), "DOCKER_TIMEOUT"),
    ],
)
def test_docker_probe_bounds_wait_and_redacts_errors(monkeypatch, failure, code):
    def run(*args, **kwargs):
        assert kwargs["timeout"] == 5
        assert kwargs["encoding"] == "utf-8"
        raise failure

    monkeypatch.setattr(doctor.subprocess, "run", run)
    checks = doctor.docker_checks()
    assert checks[0]["code"] == code
    assert checks[0]["status"] == "error"


def test_container_failures_and_worker_process_scope_are_separate(monkeypatch):
    services = list(doctor.SERVICES)
    ids = {name: f"{i + 1:064x}" for i, name in enumerate(services)}
    states = [
        {
            "id": ids[name],
            "state": {
                "Status": "exited" if name == "files" else "running",
                "Running": name != "files",
                "Health": {"Status": "unhealthy" if name == "scanner" else "healthy"},
                "Error": "secret-do-not-emit",
            },
            "restart_count": 2 if name == "chat" else 0,
        }
        for name in services
        if name != "purge"
    ]

    def command(args, **kwargs):
        if args[0] == "info":
            return "29", None
        if args[0] == "ps":
            assert "label=com.docker.compose.project=rag-local" in args
            assert "label=com.docker.compose.oneoff=False" in args
            return "\n".join(f"{ids[name]} {name}" for name in services if name != "purge"), None
        assert args[0] == "inspect" and len(args) == 3 + len(states)
        return "\n".join(json.dumps(state) for state in states), None

    monkeypatch.setattr(doctor, "docker", command)
    result = {c["name"]: c for c in doctor.docker_checks()}
    assert result["files"]["code"] == "CONTAINER_NOT_RUNNING"
    assert result["scanner"]["code"] == "CONTAINER_UNHEALTHY"
    assert result["purge"]["code"] == "CONTAINER_MISSING"
    assert result["chat"]["code"] == "RESTART_HISTORY"
    assert result["embeddings"]["evidence"] == "process_only"
    assert "secret-do-not-emit" not in json.dumps(result)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, "AUTHENTICATED_HTTP_OK"),
        (401, "AUTH_REJECTED"),
        (503, "HTTP_NOT_READY"),
        (302, "HTTP_NOT_READY"),
    ],
)
def test_http_probe_authenticates_without_echo_or_redirect(monkeypatch, status, expected):
    original = httpx.Client

    def handler(request):
        assert request.headers["authorization"] == "Bearer private-value"
        return httpx.Response(
            status, headers={"location": "https://untrusted.invalid"}, text="private-value"
        )

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        assert kwargs["timeout"] == 3
        return original(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(doctor.httpx, "Client", client)
    result = doctor.http_check("gpu", "http://127.0.0.1/health", key="private-value")
    assert result["code"] == expected
    assert "private-value" not in json.dumps(result)


def private_profile(tmp_path, monkeypatch, *, endpoint="http://host.docker.internal:18778"):
    monkeypatch.setattr(doctor, "TARGET", tmp_path)
    monkeypatch.setattr(doctor, "verify_private", lambda path: None)
    (tmp_path / "gpu.env").write_text(
        f"RESTART_OCR_MODE=spark\nRESTART_OCR_BASE_URL={endpoint}\nRESTART_OCR_API_KEY=private-value\n"
    )


def test_gpu_probe_refuses_to_send_credentials_to_unverified_address(tmp_path, monkeypatch):
    private_profile(tmp_path, monkeypatch, endpoint="https://untrusted.invalid")
    monkeypatch.setattr(doctor, "http_check", lambda *a, **kw: pytest.fail("unverified request"))
    result = doctor.gpu_checks()
    assert result[0]["code"] == "GPU_ENDPOINT_UNVERIFIED"
    assert "private-value" not in json.dumps(result)


@pytest.mark.parametrize(
    ("age", "expected"), [(1, "FRESH_READY_HEARTBEAT"), (30, "TUNNEL_NOT_READY")]
)
def test_tunnel_uses_fresh_heartbeat_without_lock_or_state_writes(
    tmp_path, monkeypatch, age, expected
):
    private_profile(tmp_path, monkeypatch)
    path = tmp_path / "gpu-tunnel.json"
    path.write_text(
        json.dumps(
            {
                "heartbeat": 100 - age,
                "status": "ready",
                "reconnects": 3,
                "failure": "secret-private-log",
            }
        )
    )
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    monkeypatch.setattr(doctor.time, "time", lambda: 100)
    monkeypatch.setattr(
        doctor,
        "http_check",
        lambda name, *a, **kw: doctor.check(name, "ok", "AUTHENTICATED_HTTP_OK"),
    )
    result = doctor.gpu_checks()
    assert result[-1]["code"] == expected
    assert result[-1]["reconnect_count"] == 3
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert "secret-private-log" not in json.dumps(result)


def test_private_configuration_failure_cannot_trigger_network_request(tmp_path, monkeypatch):
    private_profile(tmp_path, monkeypatch)

    def denied(path):
        raise OSError("private-detail")

    monkeypatch.setattr(doctor, "verify_private", denied)
    monkeypatch.setattr(doctor, "http_check", lambda *a, **kw: pytest.fail("unsafe request"))
    assert doctor.gpu_checks()[0]["code"] == "PRIVATE_CONFIG_UNREADABLE"


def test_start_rejects_absent_engine_before_preparing_or_building(monkeypatch):
    spec = importlib.util.spec_from_file_location("doctor_start", ROOT / "scripts/local_docker.py")
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    monkeypatch.setattr(host.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1))
    monkeypatch.setattr(host, "prepare", lambda: pytest.fail("must not prepare data"))
    with pytest.raises(RuntimeError, match="docker:doctor"):
        host.up()


@pytest.mark.parametrize(("status", "ok"), [(401, True), (502, False), (200, False)])
def test_web_proxy_must_reach_protected_api_not_just_serve_homepage(monkeypatch, status, ok):
    original = httpx.Client
    monkeypatch.setattr(
        doctor.httpx,
        "Client",
        lambda **kw: original(
            **kw,
            transport=httpx.MockTransport(lambda request: httpx.Response(status)),
        ),
    )
    result = doctor.http_check("web_api_proxy", "http://127.0.0.1/api/v1/me", expected_status=401)
    assert (result["status"] == "ok") is ok


def test_gpu_health_rejects_http_200_without_loaded_models_or_expected_profiles():
    value = {
        "status": "ready",
        "device": "cuda:0",
        "models": ["bge-m3", "bge-reranker-v2-m3"],
        "embedding_profile": doctor.EMBED_PROFILE,
        "reranker_profile": doctor.RERANK_PROFILE,
    }
    assert doctor.health_ready(json.dumps(value), "RETRIEVAL")
    value["embedding_profile"] = "different-model"
    assert not doctor.health_ready(json.dumps(value), "RETRIEVAL")
    assert not doctor.health_ready('{"status":"alive","device":"cuda:0","loaded":[]}', "OCR")
    assert doctor.health_ready('{"status":"alive","device":"cuda:0","loaded":["ocr"]}', "OCR")
    assert not doctor.health_ready("<html>200</html>", "OCR")
