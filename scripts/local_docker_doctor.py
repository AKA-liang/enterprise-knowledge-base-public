"""Read-only local runtime diagnosis; emit allowlisted facts, never config or logs."""

import argparse
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.restart.gpu_client import EMBED_PROFILE, RERANK_PROFILE
from app.restart.private_files import no_links, verify_private

TARGET = ROOT / "data/restart-docker/local"
SERVICES = (
    "postgres",
    "identity",
    "scanner",
    "api",
    "web",
    "files",
    "chat",
    "embeddings",
    "sources",
    "retention",
    "purge",
    "agent-cache",
)
WORKERS = {
    "files",
    "chat",
    "embeddings",
    "sources",
    "retention",
    "purge",
    "agent-cache",
}
ENDPOINTS = {
    "web": "http://127.0.0.1:18084/",
    "api": "http://127.0.0.1:18083/health/ready",
    "identity": "http://127.0.0.1:18082/realms/rag-restart/.well-known/openid-configuration",
}
GPU_ENDPOINTS = {
    "OCR": {
        "http://host.docker.internal:18778": "http://127.0.0.1:18778/health",
        "http://192.0.2.22:8778": "http://192.0.2.22:8778/health",
    },
    "RETRIEVAL": {
        "http://host.docker.internal:18781": "http://127.0.0.1:18781/health",
        "http://192.0.2.22:8781": "http://192.0.2.22:8781/health",
    },
}


def check(name, status, code, action="", **facts):
    return {"name": name, "status": status, "code": code, "action": action, **facts}


def docker(arguments, *, timeout=8):
    # Discard stderr: Docker errors can contain arbitrary labels/daemon details.
    try:
        result = subprocess.run(
            ["docker", *arguments],
            cwd=ROOT,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return None, "DOCKER_CLI_MISSING"
    except subprocess.TimeoutExpired:
        return None, "DOCKER_TIMEOUT"
    except OSError:
        return None, "DOCKER_UNAVAILABLE"
    if result.returncode:
        return None, "DOCKER_UNAVAILABLE"
    if len(result.stdout) > 1024 * 1024:
        return None, "DOCKER_RESPONSE_INVALID"
    return result.stdout, None


def docker_checks():
    _, error = docker(["info", "--format", "{{.ServerVersion}}"], timeout=5)
    if error:
        return [
            check(
                "docker",
                "error",
                error,
                "启动 Docker Desktop 的 Linux 引擎，然后执行 pnpm.cmd docker:up。",
            )
        ]
    checks = [check("docker", "ok", "ENGINE_REACHABLE")]
    raw, error = docker(
        [
            "ps",
            "-a",
            "--no-trunc",
            "--filter",
            "label=com.docker.compose.project=rag-local",
            "--filter",
            "label=com.docker.compose.oneoff=False",
            "--format",
            '{{.ID}} {{.Label "com.docker.compose.service"}}',
        ]
    )
    if error:
        return checks + [
            check("containers", "error", error, "检查 Docker 引擎响应后重新诊断。")
        ]
    found = {}
    for line in raw.splitlines():
        parts = line.split()
        if (
            len(parts) == 2
            and parts[1] in SERVICES
            and all(c in "0123456789abcdef" for c in parts[0])
        ):
            found.setdefault(parts[1], []).append(parts[0])
    identities = [ids[0] for ids in found.values() if len(ids) == 1]
    states, inspection_error = {}, None
    if identities:
        raw, inspection_error = docker(
            [
                "inspect",
                "--format",
                '{"id":{{json .Id}},"state":{{json .State}},"restart_count":{{.RestartCount}}}',
                *identities,
            ]
        )
        if not inspection_error:
            try:
                states = {
                    value["id"]: value
                    for line in raw.splitlines()
                    if (value := json.loads(line))
                }
            except (ValueError, TypeError, KeyError):
                inspection_error = "CONTAINER_STATE_INVALID"
    for service in SERVICES:
        ids = found.get(service, [])
        if not ids:
            checks.append(
                check(
                    service,
                    "error",
                    "CONTAINER_MISSING",
                    "执行 pnpm.cmd docker:up，保留现有数据卷。",
                )
            )
            continue
        if len(ids) != 1:
            checks.append(
                check(
                    service,
                    "error",
                    "CONTAINER_AMBIGUOUS",
                    "核对该服务的重复容器，不自动删除。",
                )
            )
            continue
        try:
            if inspection_error:
                raise ValueError
            value = states[ids[0]]
            state = value["state"]
            running = state["Running"] is True and state["Status"] == "running"
            health = state.get("Health", {}).get("Status", "not_configured")
            restarts = int(value["restart_count"])
            if health not in {"healthy", "unhealthy", "starting", "not_configured"}:
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError):
            checks.append(
                check(
                    service,
                    "unknown",
                    inspection_error or "CONTAINER_STATE_INVALID",
                    "重新检查容器状态。",
                )
            )
            continue
        action = f"检查 docker compose -f compose.local.yaml logs --tail 80 {service}；修复原因后再启动。"
        if not running or health in {"unhealthy", "starting"}:
            code = (
                "CONTAINER_NOT_RUNNING"
                if not running
                else "CONTAINER_" + health.upper()
            )
            checks.append(check(service, "error", code, action, restart_count=restarts))
        else:
            checks.append(
                check(
                    service,
                    "warning" if restarts else "ok",
                    "RESTART_HISTORY" if restarts else "CONTAINER_RUNNING",
                    f"存在历史重启；核对 {service} 日志和当前任务进度，勿仅凭次数重启。"
                    if restarts
                    else "",
                    health=health,
                    restart_count=restarts,
                    evidence="process_only"
                    if service in WORKERS
                    else "container_state",
                )
            )
    return checks


def health_ready(body, kind):
    try:
        value = json.loads(body)
        if not isinstance(value, dict) or value.get("device") != "cuda:0":
            return False
        if kind == "OCR":
            loaded = value.get("loaded")
            return (
                value.get("status") == "alive"
                and isinstance(loaded, list)
                and "ocr" in loaded
            )
        return (
            value.get("status") == "ready"
            and set(value.get("models", [])) == {"bge-m3", "bge-reranker-v2-m3"}
            and value.get("embedding_profile") == EMBED_PROFILE
            and value.get("reranker_profile") == RERANK_PROFILE
        )
    except (ValueError, TypeError):
        return False


def http_check(name, url, *, key=None, expected_status=200, health_kind=None):
    started = time.monotonic()
    try:
        with (
            httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client,
            client.stream(
                "GET", url, headers={"Authorization": "Bearer " + key} if key else {}
            ) as response,
        ):
            code = response.status_code
            if code == 200 and health_kind:
                body = bytearray()
                for part in response.iter_bytes():
                    body.extend(part)
                    if len(body) > 64 * 1024 or time.monotonic() - started > 3:
                        return check(
                            name,
                            "error",
                            "HEALTH_RESPONSE_INVALID",
                            "核对模型服务的健康响应。",
                        )
                if not health_ready(body, health_kind):
                    return check(
                        name,
                        "error",
                        "GPU_MODELS_NOT_READY",
                        "核对服务加载状态、CUDA 与已确认的模型版本。",
                    )
        elapsed = round((time.monotonic() - started) * 1000)
    except httpx.TimeoutException:
        return check(
            name, "error", "HTTP_TIMEOUT", "检查对应服务与连接；稍后重新诊断。"
        )
    except (httpx.HTTPError, ValueError):
        return check(
            name,
            "error",
            "HTTP_UNREACHABLE",
            "检查对应服务是否启动；GPU 还需检查受管 SSH 通道。",
        )
    if code != expected_status:
        reason = "AUTH_REJECTED" if code in {401, 403} else "HTTP_NOT_READY"
        return check(
            name,
            "error",
            reason,
            "检查私有凭据配置。"
            if reason == "AUTH_REJECTED"
            else "检查对应服务健康状态。",
            http_status=code,
            elapsed_ms=elapsed,
        )
    success = "AUTHENTICATED_HTTP_OK" if key else "HTTP_OK"
    if health_kind:
        success = "GPU_MODELS_READY"
    elif expected_status == 401:
        success = "EXPECTED_UNAUTHENTICATED"
    return check(name, "ok", success, elapsed_ms=elapsed)


def gpu_checks():
    path = TARGET / "gpu.env"
    if not path.exists():
        return [
            check(
                "gpu",
                "disabled",
                "GPU_OVERRIDE_ABSENT",
                "需要 GPU 时使用已确认的接入配置。",
            )
        ]
    try:
        verify_private(TARGET)
        verify_private(path)
        values = dotenv_values(path, interpolate=False)
    except (OSError, ValueError):
        return [
            check(
                "gpu",
                "error",
                "PRIVATE_CONFIG_UNREADABLE",
                "检查 GPU 配置权限和路径，勿粘贴凭据。",
            )
        ]
    checks, requests, tunneled = [], [], False
    for kind, allowed in GPU_ENDPOINTS.items():
        name = "gpu_" + kind.lower()
        if values.get(f"RESTART_{kind}_MODE") != "spark":
            checks.append(check(name, "disabled", "GPU_NOT_ENABLED"))
            continue
        url = values.get(f"RESTART_{kind}_BASE_URL")
        key = values.get(f"RESTART_{kind}_API_KEY")
        if url not in allowed:
            checks.append(
                check(
                    name,
                    "error",
                    "GPU_ENDPOINT_UNVERIFIED",
                    "核对已确认的 GPU 接入地址；诊断不会向未知地址发送凭据。",
                )
            )
            continue
        tunneled = tunneled or "host.docker.internal" in url
        if not key:
            checks.append(
                check(
                    name,
                    "error",
                    "GPU_CREDENTIAL_MISSING",
                    "恢复受限 GPU 配置中的专用凭据。",
                )
            )
            continue
        requests.append((name, allowed[url], key, kind))
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(http_check, name, url, key=key, health_kind=kind)
            for name, url, key, kind in requests
        ]
        checks.extend(future.result() for future in futures)
    if tunneled:
        try:
            state = json.loads(no_links(TARGET / "gpu-tunnel.json").read_bytes())
            age = time.time() - float(state["heartbeat"])
            ready = 0 <= age < 15 and state["status"] == "ready"
            reconnects = int(state.get("reconnects", 0))
        except (OSError, ValueError, KeyError, TypeError):
            ready, reconnects = False, 0
        checks.append(
            check(
                "gpu_tunnel",
                "ok" if ready else "error",
                "FRESH_READY_HEARTBEAT" if ready else "TUNNEL_NOT_READY",
                ""
                if ready
                else "执行 pnpm.cmd docker:up；若仍失败，检查私有 gpu-tunnel-ssh.log 与 GPU 跳板连接。",
                reconnect_count=reconnects,
            )
        )
    return checks


def diagnose():
    with ThreadPoolExecutor(max_workers=5) as pool:
        tasks = [pool.submit(docker_checks), pool.submit(gpu_checks)]
        http = [
            pool.submit(http_check, name + "_http", url)
            for name, url in ENDPOINTS.items()
        ]
        http.append(
            pool.submit(
                http_check,
                "web_api_proxy",
                "http://127.0.0.1:18084/api/v1/me",
                expected_status=401,
            )
        )
        checks = [item for task in tasks for item in task.result()]
        checks.extend(task.result() for task in http)
    return {
        "schema_version": 1,
        "checked_at": datetime.now(UTC).isoformat(),
        "ok": all(c["status"] not in {"error", "unknown"} for c in checks),
        "read_only": True,
        "checks": checks,
        "scope": "运行与认证健康快照；不证明推理质量、后台任务完成或长期稳定性。",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json", action="store_true", help="Output redacted structured facts."
    )
    args = parser.parse_args()
    result = diagnose()
    if args.json:
        print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        print("本地运行诊断：" + ("检查通过" if result["ok"] else "存在未就绪项"))
        for item in result["checks"]:
            print(f"[{item['status']}] {item['name']}: {item['code']}")
            if item["action"]:
                print("  " + item["action"])
        print(result["scope"])
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
