"""Owned loopback SSH forwarding via SSH gateway; no copied keys or remote changes."""

import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from app.restart.private_files import no_links, verify_private

TARGET = ROOT / "data/restart-docker/local"
PORTS = (18778, 18781)
URLS = {
    "OCR": "http://host.docker.internal:18778",
    "RETRIEVAL": "http://host.docker.internal:18781",
}


def read_state(name="gpu-tunnel.json"):
    try:
        return json.loads((TARGET / name).read_bytes())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(value):
    pending = no_links(TARGET / "gpu-tunnel.json.new")
    pending.write_text(json.dumps(value, indent=2), encoding="utf-8")
    # Windows readers can briefly hold a non-delete-sharing handle.
    for attempt in range(10):
        try:
            pending.replace(TARGET / "gpu-tunnel.json")
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05)


@contextmanager
def runtime_lock():
    with no_links(TARGET / "gpu-tunnel.lock").open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def running():
    try:
        with runtime_lock():
            return False
    except OSError:
        return True


def configured():
    values = dotenv_values(TARGET / "gpu.env", interpolate=False)
    return any(
        values.get(f"RESTART_{kind}_MODE") == "spark"
        and values.get(f"RESTART_{kind}_BASE_URL") == url
        for kind, url in URLS.items()
    )


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def healthy():
    values = dotenv_values(TARGET / "gpu.env", interpolate=False)
    try:
        with httpx.Client(timeout=3, trust_env=False) as client:
            for kind, url in URLS.items():
                key = values.get(f"RESTART_{kind}_API_KEY")
                if not key:
                    return False
                with client.stream(
                    "GET",
                    url.replace("host.docker.internal", "127.0.0.1") + "/health",
                    headers={"Authorization": f"Bearer {key}"},
                ) as response:
                    if response.status_code != 200:
                        return False
        return True
    except httpx.HTTPError:
        return False


def commands():
    jump = (
        "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8 "
        "-o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o IPQoS=none "
        "-W %h:%p gpu-jump"
    )
    common = [
        "ssh",
        "-N",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "IPQoS=none",
        "-o",
        "ProxyCommand=" + jump,
        "-o",
        "ProxyJump=none",
    ]
    # The Windows job owns ssh and its inherited jump process together.
    return [
        [
            *common,
            "-o",
            "Hostname=192.0.2.23",
            "-o",
            "HostKeyAlias=192.0.2.22",
            "-L",
            "127.0.0.1:18778:192.0.2.22:8778",
            "-L",
            "127.0.0.1:18781:192.0.2.22:8781",
            "gpu-host",
        ],
    ]


class ChildJob:
    """The Windows kernel also closes both SSH children if the supervisor crashes."""

    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        from ctypes import wintypes as w

        class Basic(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_int64),
                ("job_time", ctypes.c_int64),
                ("flags", w.DWORD),
                ("min_working", ctypes.c_size_t),
                ("max_working", ctypes.c_size_t),
                ("active_limit", w.DWORD),
                ("affinity", ctypes.c_size_t),
                ("priority", w.DWORD),
                ("scheduling", w.DWORD),
            ]

        class Extended(ctypes.Structure):
            _fields_ = [
                ("basic", Basic),
                ("io", ctypes.c_uint64 * 6),
                ("process_memory", ctypes.c_size_t),
                ("job_memory", ctypes.c_size_t),
                ("peak_process", ctypes.c_size_t),
                ("peak_job", ctypes.c_size_t),
            ]

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        self.api.CreateJobObjectW.restype = w.HANDLE
        self.api.SetInformationJobObject.argtypes = [
            w.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            w.DWORD,
        ]
        self.api.SetInformationJobObject.restype = w.BOOL
        self.api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        self.api.AssignProcessToJobObject.restype = w.BOOL
        self.api.CloseHandle.argtypes = [w.HANDLE]
        self.api.CloseHandle.restype = w.BOOL
        self.handle = self.api.CreateJobObjectW(None, None)
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.handle or not self.api.SetInformationJobObject(
            self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            self.close()
            raise RuntimeError("Cannot establish SSH child ownership.")

    def add(self, child):
        if self.handle and not self.api.AssignProcessToJobObject(
            self.handle, int(child._handle)
        ):
            child.terminate()
            child.wait(timeout=10)
            raise RuntimeError("Cannot assign SSH child ownership.")

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


def stop_children(children):
    for child in reversed(children):
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
    children.clear()


def supervise():
    with runtime_lock():
        generation = str(uuid4())
        state = {
            "generation": generation,
            "pid": os.getpid(),
            "status": "starting",
            "reconnects": 0,
            "route": "localhost -> gpu-jump -> 192.0.2.23 (gpu-host)",
        }
        children, failures = [], 0
        retry_at = check_at = 0
        job = ChildJob()
        log_path = no_links(TARGET / "gpu-tunnel-ssh.log")
        if log_path.exists() and log_path.stat().st_size > 1024 * 1024:
            log_path.write_bytes(b"")
        try:
            with log_path.open("ab") as log:
                while (
                    read_state("gpu-tunnel-stop.json").get("generation") != generation
                ):
                    now = time.monotonic()
                    if not children and now >= retry_at:
                        if any(listening(port) for port in PORTS):
                            raise RuntimeError(
                                "A forwarding port is occupied outside this supervisor."
                            )
                        for command in commands():
                            child = subprocess.Popen(
                                command,
                                stdin=subprocess.DEVNULL,
                                stdout=log,
                                stderr=log,
                                creationflags=subprocess.CREATE_NO_WINDOW
                                if os.name == "nt"
                                else 0,
                            )
                            job.add(child)
                            children.append(child)
                        state["ssh_pids"] = [c.pid for c in children]
                        state["status"] = "connecting"
                        check_at = time.monotonic() + 2
                    failed = children and any(c.poll() is not None for c in children)
                    if children and not failed and now >= check_at:
                        ok = healthy()
                        state["status"] = "ready" if ok else "degraded"
                        failures = 0 if ok else failures + 1
                        failed = failures >= 3
                        check_at = time.monotonic() + 5
                    if failed:
                        stop_children(children)
                        state["reconnects"] += 1
                        state["status"] = "reconnecting"
                        state["ssh_pids"] = []
                        failures = 0
                        # Back off to avoid amplifying an SSH server's source limits.
                        retry_at = time.monotonic() + min(60, 5 * state["reconnects"])
                    state["heartbeat"] = time.time()
                    save_state(state)
                    time.sleep(0.5)
        except Exception as exc:
            state["failure"] = (
                str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            )
            raise
        finally:
            stop_children(children)
            job.close()
            state.update(status="stopped", ssh_pids=[], heartbeat=time.time())
            save_state(state)


def start():
    if not running():
        if any(listening(port) for port in PORTS):
            raise RuntimeError(
                "GPU tunnel ports are in use; no unrelated process was stopped."
            )
        if os.name == "nt":

            def literal(value):
                return "'" + str(value).replace("'", "''") + "'"

            # Shell launch detaches from the invoking terminal's process lifetime.
            command = (
                "Start-Process -WindowStyle Hidden -FilePath "
                + literal(sys.executable)
                + " -ArgumentList @("
                + literal('"' + str(Path(__file__).resolve()) + '"')
                + ",'supervise') -WorkingDirectory "
                + literal(ROOT)
            )
            subprocess.run(["pwsh", "-NoProfile", "-Command", command], check=True)
        else:
            subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "supervise"],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    deadline = time.monotonic() + 70
    while time.monotonic() < deadline:
        state = read_state()
        if (
            running()
            and state.get("status") == "ready"
            and time.time() - state["heartbeat"] < 15
        ):
            print(
                "GPU tunnel ready: loopback only, via SSH gateway; auto-reconnect active."
            )
            return
        time.sleep(1)
    raise RuntimeError(
        "GPU tunnel not ready; inspect gpu-tunnel.json and private SSH log."
    )


def stop():
    if running():
        generation = read_state().get("generation")
        if not generation:
            raise RuntimeError(
                "GPU tunnel is starting; retry stop after its ownership record appears."
            )
        no_links(TARGET / "gpu-tunnel-stop.json").write_text(
            json.dumps({"generation": generation}), encoding="utf-8"
        )
        deadline = time.monotonic() + 30
        while running() and time.monotonic() < deadline:
            time.sleep(0.2)
        if running():
            raise RuntimeError(
                "GPU tunnel stop timed out; no unrelated PID was terminated."
            )
    print("Owned GPU tunnel stopped; SSH keys and server services retained.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=["start-if-configured", "start", "stop", "status", "supervise"],
    )
    action = parser.parse_args().action
    no_links(TARGET)
    verify_private(TARGET)
    if action == "supervise":
        supervise()
    elif action == "stop":
        stop()
    elif action == "status":
        print(json.dumps({**read_state(), "running": running()}, indent=2))
    elif action == "start" or configured():
        start()
    else:
        print("GPU SSH forwarding is not configured; no tunnel started.")


if __name__ == "__main__":
    main()
