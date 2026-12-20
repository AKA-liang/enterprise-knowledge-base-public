"""Explicit scanner evidence and a test-only processor; no synthetic runtime fallback."""

import socket
import struct
from dataclasses import dataclass

from app.core.errors import ApiError


@dataclass(frozen=True)
class ScanOutcome:
    result: str
    sha256: str
    size: int
    engine_ref: str
    evidence_kind: str


class UnavailableScanner:
    restricted = True

    def scan(self, data, sha256):
        return ScanOutcome("unknown", sha256, len(data), "unconfigured", "unavailable")


class ClamScanner:
    def __init__(self, settings):
        self.settings = settings
        self.restricted = settings.scanner_restricted_service

    def scan(self, data, sha256):
        try:
            with socket.create_connection(
                (self.settings.scanner_host, self.settings.scanner_port),
                timeout=self.settings.scanner_timeout_seconds,
            ) as connection:
                connection.sendall(b"zINSTREAM\0")
                for offset in range(0, len(data), 64 * 1024):
                    chunk = data[offset : offset + 64 * 1024]
                    connection.sendall(struct.pack(">I", len(chunk)) + chunk)
                connection.sendall(struct.pack(">I", 0))
                response = b""
                while b"\0" not in response and len(response) < 4096:
                    chunk = connection.recv(4096 - len(response))
                    if not chunk:
                        break
                    response += chunk
            message = response[:-1] if response.endswith(b"\0") else b""
            result = (
                "passed"
                if message == b"stream: OK"
                else "infected"
                if message.startswith(b"stream: ") and message.endswith(b" FOUND")
                else "unknown"
            )
        except (OSError, TimeoutError):
            result = "unknown"
        return ScanOutcome(result, sha256, len(data), "clamav-instream", "real")


class UnavailableProcessor:
    restricted = True
    evidence_kind = "unavailable"
    profile = "unconfigured"

    def process(self, data):
        return "failed", "PROCESSOR_NOT_CONFIGURED"


class ControlledProcessor:
    restricted = True
    evidence_kind = "test"
    profile = "controlled-state-only"

    def __init__(self, settings, result="ready"):
        if settings.environment != "test" or result not in {"ready", "limited", "failed"}:
            raise ApiError(503, "TEST_ADAPTER_FORBIDDEN", "Controlled processing is test-only.")
        self.result = result

    def process(self, data):
        return (
            self.result,
            None
            if self.result == "ready"
            else "PROCESSING_LIMITED"
            if self.result == "limited"
            else "PROCESSING_FAILED",
        )


def scanner_for(settings):
    return ClamScanner(settings) if settings.scanner_mode == "clamav" else UnavailableScanner()
