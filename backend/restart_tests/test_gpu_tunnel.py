"""Local transport ownership, recovery and retired CPU runtime boundaries."""

import importlib.util
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.restart.config import RestartSettings
from app.restart.parsing import ParseLimited
from app.restart.parsing_images import recognize

SPEC = importlib.util.spec_from_file_location(
    "gpu_tunnel", Path(__file__).resolve().parents[2] / "scripts/spark/tunnel.py"
)
tunnel = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tunnel)
CONFIG_SPEC = importlib.util.spec_from_file_location(
    "gpu_configure", Path(__file__).resolve().parents[2] / "scripts/spark/configure_local.py"
)
configure = importlib.util.module_from_spec(CONFIG_SPEC)
CONFIG_SPEC.loader.exec_module(configure)


def test_retired_paddle_config_keeps_old_env_readable_without_local_inference():
    settings = RestartSettings(
        _env_file=None,
        environment="test",
        database_url="sqlite:///test.db",
        command_hmac_secret="x" * 32,
        ocr_mode="paddle",
        ocr_model_root="old-models",
        ocr_python_executable="old-python",
    )
    assert settings.ocr_mode == "unavailable"
    assert "ocr_model_root" not in settings.model_dump()
    with pytest.raises(ParseLimited, match="OCR_NOT_CONFIGURED"):
        recognize(Image.new("RGB", (20, 20)), settings)


def test_tunnel_opt_in_never_follows_arbitrary_url(tmp_path, monkeypatch):
    monkeypatch.setattr(tunnel, "TARGET", tmp_path)
    path = tmp_path / "gpu.env"
    path.write_text("RESTART_OCR_MODE=spark\nRESTART_OCR_BASE_URL=http://example.test\n")
    assert not tunnel.configured()
    path.write_text(
        "RESTART_OCR_MODE=spark\nRESTART_OCR_BASE_URL=http://host.docker.internal:18778\n"
    )
    assert tunnel.configured()
    path.write_text(
        "RESTART_OCR_MODE=unavailable\nRESTART_OCR_BASE_URL=http://host.docker.internal:18778\n"
    )
    assert not tunnel.configured()


def test_retire_runtime_config_preserves_all_other_bytes_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(configure, "verify_private", lambda _: None)
    path = tmp_path / "runtime.env"
    retained = b"# existing config\r\nRESTART_CHAT_API_KEY=literal$secret#part\r\n"
    path.write_bytes(
        retained + b"RESTART_OCR_MODE=paddle\r\nRESTART_OCR_MODEL_ROOT=old\r\n"
        b"RESTART_OCR_PYTHON_EXECUTABLE=old-python\r\nRESTART_CHAT_MODEL=existing-model\r\n"
    )
    configure.retire_local_runtime_config(path)
    expected = retained + b"RESTART_OCR_MODE=unavailable\r\nRESTART_CHAT_MODEL=existing-model\r\n"
    assert path.read_bytes() == expected
    configure.retire_local_runtime_config(path)
    assert path.read_bytes() == expected


def test_failed_tunnel_cutover_keeps_working_urls_and_existing_credentials(tmp_path, monkeypatch):
    root = tmp_path / "project"
    target = root / "data/restart-docker/local/gpu.env"
    target.parent.mkdir(parents=True)
    original = (
        "RESTART_OCR_API_KEY="
        + "o" * 32
        + "\nRESTART_RETRIEVAL_API_KEY="
        + "r" * 32
        + "\nRESTART_OCR_MODE=spark\nRESTART_OCR_BASE_URL=http://192.0.2.22:8778\n"
        + "RESTART_RETRIEVAL_MODE=spark\nRESTART_RETRIEVAL_BASE_URL=http://192.0.2.22:8781\n"
    ).encode()
    target.write_bytes(original)
    monkeypatch.setattr(configure, "ROOT", root)
    monkeypatch.setattr(configure, "verify_private", lambda _: None)
    monkeypatch.setattr(configure.sys, "argv", ["configure_local.py", "--transport", "tunnel"])

    def failed(*_args, **_kwargs):
        raise RuntimeError("route unavailable")

    monkeypatch.setattr(configure.subprocess, "run", failed)
    with pytest.raises(RuntimeError, match="route unavailable"):
        configure.main()
    assert target.read_bytes() == original


def test_start_refuses_occupied_unowned_ports(monkeypatch):
    monkeypatch.setattr(tunnel, "running", lambda: False)
    monkeypatch.setattr(tunnel, "listening", lambda port: True)
    monkeypatch.setattr(tunnel.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with pytest.raises(RuntimeError, match="no unrelated process"):
        tunnel.start()


def test_ssh_only_binds_loopback_and_checks_both_server_keys():
    for command in tunnel.commands():
        assert "StrictHostKeyChecking=yes" in command and "BatchMode=yes" in command
        assert "ExitOnForwardFailure=yes" in command
        forwards = [command[i + 1] for i, part in enumerate(command) if part == "-L"]
        assert forwards and all(f.startswith("127.0.0.1:") for f in forwards)
        assert "-R" not in command and "-D" not in command
        assert command[-1] == "gpu-host" and "HostKeyAlias=192.0.2.22" in command
        assert "Hostname=192.0.2.23" in command
        proxy = next(c for c in command if c.startswith("ProxyCommand="))
        assert "StrictHostKeyChecking=yes" in proxy and proxy.endswith("gpu-jump")


@pytest.mark.parametrize("failure", ["exit", "unhealthy"])
def test_supervisor_reconnects_both_children_and_stops_only_owned_handles(
    tmp_path, monkeypatch, failure
):
    monkeypatch.setattr(tunnel, "TARGET", tmp_path)
    monkeypatch.setattr(tunnel, "runtime_lock", nullcontext)
    monkeypatch.setattr(
        tunnel, "ChildJob", lambda: SimpleNamespace(add=lambda c: None, close=lambda: None)
    )
    clock = iter(range(10000))
    monkeypatch.setattr(tunnel.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(tunnel.time, "sleep", lambda _: None)
    monkeypatch.setattr(tunnel, "listening", lambda _: False)
    created, states = [], []

    class Child:
        def __init__(self, *_args, **_kwargs):
            self.pid = len(created) + 100
            self.stopped = False
            self.polls = 0
            created.append(self)

        def poll(self):
            self.polls += 1
            if self.stopped or (failure == "exit" and self.pid == 100 and self.polls > 15):
                return 1
            return None

        def terminate(self):
            self.stopped = True

        def wait(self, **_kwargs):
            self.stopped = True

    monkeypatch.setattr(tunnel.subprocess, "Popen", Child)
    monkeypatch.setattr(tunnel, "healthy", lambda: len(created) >= 2)
    monkeypatch.setattr(tunnel, "save_state", lambda state: states.append(dict(state)))

    def control(_name):
        assert len(states) < 200, "supervisor failed to recover"
        if states and states[-1]["status"] == "ready":
            return {"generation": states[-1]["generation"]}
        return {"generation": "old-stop-request-must-not-stop-new-run"}

    monkeypatch.setattr(tunnel, "read_state", control)
    tunnel.supervise()
    assert len(created) == 2 and all(child.stopped for child in created)
    assert states[-1]["status"] == "stopped" and states[-1]["reconnects"] == 1
    assert any(s["status"] == "ready" for s in states)
