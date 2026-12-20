import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from business_fixtures import TOKEN, drain, event, grants, provision
from domain_fixtures import subject
from sqlalchemy import select
from test_domain_postgres import creator

from app.restart.source_models import BusinessObject, SourceConnection, SourceSyncRun
from app.restart.source_poller import poll_once

pytestmark = pytest.mark.acceptance("SRC01", "SRC03", "SRC04", "BIZ01", "API03")


@pytest.fixture(params=["runtime", "postgres_runtime"])
def kruntime(request):
    return request.getfixturevalue(request.param)


@contextmanager
def running_feed():
    state = {"available": True, "pages": {}, "seen": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            from urllib.parse import parse_qs, urlparse

            cursor = parse_qs(urlparse(self.path).query).get("cursor", [""])[0]
            state["seen"].append(cursor)
            if self.headers.get("Authorization") != "Bearer synthetic-feed-token":
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200 if state["available"] else 503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if state["available"]:
                self.wfile.write(
                    json.dumps(
                        state["pages"].get(
                            cursor, {"events": [], "next_cursor": cursor or None, "has_more": False}
                        ),
                        ensure_ascii=False,
                    ).encode()
                )

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state, f"http://127.0.0.1:{server.server_port}/feed"
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)


@pytest.fixture
def feed_peer():
    with running_feed() as peer:
        yield peer


def test_actual_http_source_pages_disconnect_cursor_retry_and_revocation(kruntime, feed_peer):
    r = kruntime
    connection = provision(r)
    peer, url = feed_peer
    peer["pages"][""] = {"events": [event(connection)], "next_cursor": "page-2", "has_more": True}
    peer["pages"]["page-2"] = {
        "events": [event(connection, key="P-002")],
        "next_cursor": "stable",
        "has_more": False,
    }

    def poll():
        return poll_once(
            r.factory,
            r.settings,
            connection_id=connection,
            feed_url=url,
            event_token=TOKEN,
            feed_token="synthetic-feed-token",
        )

    assert poll()["has_more"]
    assert poll()["succeeded"]
    drain(r)
    reader = creator(r)("reader")
    with r.factory() as db:
        ids = list(db.scalars(select(BusinessObject.id)))
        before = db.get(SourceConnection, connection).last_poll_success_at
    for obj in ids:
        grants(r, obj, [{"kind": "employee", "id": reader["id"]}])
    peer["available"] = False
    assert not poll()["succeeded"]
    results = r.request("POST", "/api/v1/business/record-queries", {}, subject=subject(r, reader))
    assert len(results.json()["items"]) == 2 and all(
        i["sync_error"] == "SOURCE_UNREACHABLE" for i in results.json()["items"]
    )
    grants(r, ids[0], [])
    assert (
        len(
            r.request(
                "POST", "/api/v1/business/record-queries", {}, subject=subject(r, reader)
            ).json()["items"]
        )
        == 1
    )
    with r.factory() as db:
        assert db.get(SourceConnection, connection).cursor == "stable"
        assert db.get(SourceConnection, connection).last_poll_success_at == before
    peer["available"] = True
    assert poll()["succeeded"]
    with r.factory() as db:
        assert db.get(SourceConnection, connection).safe_error is None
        assert len(list(db.scalars(select(SourceSyncRun)))) == 2
    assert peer["seen"] == ["", "page-2", "stable", "stable"]
