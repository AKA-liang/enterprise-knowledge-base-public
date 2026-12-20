"""Explicit local-only API replacement and authority-lock recovery acceptance."""

import argparse
import json
import subprocess
import time
from pathlib import Path

import httpx
from verify_local_docker import PUBLIC, ROOT, Trial

COMPOSE = ["docker", "compose", "-f", str(ROOT / "compose.local.yaml")]


def command(args, *, timeout=60):
    return subprocess.check_output(args, cwd=ROOT, timeout=timeout, encoding="utf-8")


def containers():
    identities = command([*COMPOSE, "ps", "-q"]).split()
    result = json.loads(command(["docker", "inspect", *identities]))
    return {
        row["Config"]["Labels"]["com.docker.compose.service"]: {
            "id": row["Id"],
            "restarts": row["RestartCount"],
            "ip": row["NetworkSettings"]["Networks"]["rag-local_default"]["IPAddress"],
        }
        for row in result
    }


def wait_proxy():
    until = time.monotonic() + 60
    while time.monotonic() < until:
        try:
            with httpx.Client(trust_env=False, timeout=10) as client:
                response = client.get(PUBLIC + "/api/v1/me?local_recovery_probe=1")
                if (
                    response.status_code == 401
                    and response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"
                ):
                    return
        except (httpx.HTTPError, ValueError, KeyError):
            pass
        time.sleep(1)
    raise RuntimeError("Web API proxy did not recover")


def replace_api():
    before = containers()
    assert len(before) == 12 and before["api"]["ip"]
    helper = None
    try:
        subprocess.run([*COMPOSE, "stop", "api"], cwd=ROOT, check=True, timeout=60)
        subprocess.run([*COMPOSE, "rm", "-f", "api"], cwd=ROOT, check=True, timeout=30)
        # Occupy the previous address with an owned, portless temporary sleeper,
        # so recovery really proves re-resolution rather than Docker reusing IPs.
        helper = command(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--read-only",
                "--label",
                "rag.local.validation=dns-recovery",
                "--network",
                "rag-local_default",
                "--ip",
                before["api"]["ip"],
                "--entrypoint",
                "/bin/sh",
                "rag-restart-web:0.1.0",
                "-c",
                "sleep 180",
            ]
        ).strip()
        subprocess.run(
            [*COMPOSE, "up", "-d", "--no-deps", "api"], cwd=ROOT, check=True, timeout=60
        )
        wait_proxy()
        after = containers()
        assert before["api"]["ip"] != after["api"]["ip"]
        assert before["web"]["id"] == after["web"]["id"]
        assert before["api"]["id"] != after["api"]["id"]
        return {"passed": True, "api_address_changed": True, "web_not_restarted": True}
    finally:
        if helper:
            subprocess.run(["docker", "stop", helper], cwd=ROOT, check=True, timeout=30)
        # If any assertion fails, still leave the owned API running for inspection.
        subprocess.run(
            [*COMPOSE, "up", "-d", "--no-deps", "api"], cwd=ROOT, check=True, timeout=60
        )


def control_contention():
    trial = Trial()
    before = containers()
    code = (
        "from time import sleep\n"
        "from app.restart.config import RestartSettings\n"
        "from app.restart.control import FactStore\n"
        "with FactStore(RestartSettings()).locked():\n"
        " print('lock-held',flush=True)\n"
        " sleep(12)\n"
    )
    process = subprocess.Popen(
        [*COMPOSE, "exec", "-T", "api", "python", "-c", code],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert process.stdout.readline().strip() == "lock-held"
        blocked = trial.request("GET", "/api/v1/me", expected=503).json()
        assert blocked["error"]["code"] == "CONTROL_FACTS_UNAVAILABLE"
        assert process.wait(timeout=25) == 0
        time.sleep(7)
        assert trial.request("GET", "/api/v1/me").status_code == 200
        after = containers()
        assert before == after, (
            "A service exited or restarted during control contention"
        )
        return {
            "passed": True,
            "protected_access_denied_while_locked": True,
            "recovered_without_restart": True,
            "services": len(after),
        }
    finally:
        if process.poll() is None:
            process.wait(timeout=25)
        process.stdout.close()
        process.stderr.close()
        trial.http.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recreate-api", action="store_true")
    parser.add_argument("--control-contention", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = {"scope": "local Docker only", "passed": False}
    try:
        if args.recreate_api:
            result["api_replacement"] = replace_api()
        if args.control_contention:
            result["control_contention"] = control_contention()
        result["passed"] = True
    finally:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
