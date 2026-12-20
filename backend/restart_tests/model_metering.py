"""Body-free metering for the explicitly controlled local acceptance runner."""

import json
from datetime import UTC, datetime
from time import perf_counter

import httpx

USAGE_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "prompt_cache_hit_tokens",
    "prompt_cache_miss_tokens",
)


def safe_usage(response):
    if len(response.content) > 256000:
        return None
    try:
        if "text/event-stream" in response.headers.get("content-type", ""):
            payloads = [
                json.loads(line[5:].strip())
                for line in response.text.splitlines()
                if line.startswith("data:") and line[5:].strip() not in {"", "[DONE]"}
            ]
        else:
            payloads = [response.json()]
        reported = [p.get("usage") for p in payloads if isinstance(p, dict) and p.get("usage")]
        if not reported or not isinstance(reported[-1], dict):
            return None
        usage = reported[-1]
        safe = {
            key: usage[key]
            for key in USAGE_FIELDS
            if type(usage.get(key)) is int and 0 <= usage[key] <= 10**9
        }
        return safe or None
    except (ValueError, TypeError, KeyError):
        return None


class MeteredTransport(httpx.BaseTransport):
    def __init__(self, destination, *, delegate=None):
        self.destination = destination
        self.delegate = delegate
        self.write_failed = False

    def handle_request(self, request):
        started = perf_counter()
        event = {
            "recorded_at": datetime.now(UTC).isoformat(),
            "usage": None,
            "provider_ttft_ms": None,
            "estimated_cost": None,
            "cost_reason": "pricing_not_configured",
        }
        try:
            if self.delegate is None:
                self.delegate = httpx.HTTPTransport()
            response = self.delegate.handle_request(request)
            response.read()
            event["http_status"] = response.status_code
            event["usage"] = safe_usage(response)
            return response
        except httpx.HTTPError as exc:
            event["safe_error"] = type(exc).__name__
            raise
        finally:
            event["elapsed_ms"] = round((perf_counter() - started) * 1000, 3)
            try:
                with self.destination.open("a", encoding="utf-8") as output:
                    output.write(json.dumps(event) + "\n")
            except OSError:
                # Optional measurement cannot change a confirmed model result.
                self.write_failed = True

    def close(self):
        # ChatModel uses separate short-lived clients for source choice and answer.
        # The owning worker closes this one request transport after both clients.
        pass

    def finish(self):
        if self.delegate:
            self.delegate.close()


def run_metered_chat(factory, settings, destination, *, delegate=None):
    from app.restart.chat_model import ChatModel
    from app.restart.chat_worker import run_one

    transport = MeteredTransport(destination, delegate=delegate)
    try:
        return run_one(factory, settings, adapter=ChatModel(settings, transport=transport))
    finally:
        transport.finish()
