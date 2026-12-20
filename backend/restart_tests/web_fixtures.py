"""A real loopback HTTP retrieval service with explicit synthetic retention evidence."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace


@contextmanager
def web_source():
    state = SimpleNamespace(
        requests=[],
        status=200,
        complete=True,
        retention=True,
        body=(
            "# 合成网络指引\n\n青松网络资料编号为 WEB017。联系人是周宁。"
            "\n\n完整末段标记 PAGE-END-017。"
        ),
        url="https://example.org/synthetic-page",
        snippet="青松网络资料编号 WEB017，联系人为周宁。",
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.requests.append({"path": self.path, "body": value, "headers": dict(self.headers)})
            payload = (
                {"results": [{"title": "合成网络指引", "url": state.url, "snippet": state.snippet}]}
                if self.path.endswith("search")
                else {
                    "title": "合成网络指引",
                    "url": state.url,
                    "content": state.body,
                    "complete": state.complete,
                    "retention_allowed": state.retention,
                    "evidence_ref": "synthetic-source-retention-and-completeness-v1",
                }
            )
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.base_url = f"http://127.0.0.1:{server.server_port}/tools"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def configure_web(runtime, source):
    runtime.settings.web_provider_mode = "verified_http"
    runtime.settings.web_provider_ref = "synthetic-loopback-web-v1"
    runtime.settings.web_base_url = source.base_url
