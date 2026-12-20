import socket
from contextlib import contextmanager
from threading import Event, Thread
from time import monotonic

import uvicorn
from test_file_intake import ControlledScanner

from app.restart import file_worker


@contextmanager
def agent_server(runtime):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.listen(128)
    server = uvicorn.Server(uvicorn.Config(runtime.app, log_level="error", access_log=False))
    stop = Event()
    errors = []

    def work():
        while not stop.wait(0.1):
            try:
                file_worker.run_one(runtime.factory, runtime.settings, scanner=ControlledScanner())
            except Exception as exc:
                errors.append(getattr(exc, "code", type(exc).__name__))
                return

    web = Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    worker = Thread(target=work, daemon=True)
    web.start()
    deadline = monotonic() + 15
    while not server.started and web.is_alive() and monotonic() < deadline:
        stop.wait(0.05)
    assert server.started, "Owned synthetic HTTP server did not start."
    worker.start()
    try:
        yield f"http://127.0.0.1:{port}"
        assert not errors, errors
    finally:
        stop.set()
        server.should_exit = True
        worker.join(timeout=10)
        web.join(timeout=10)
        listener.close()
        assert not worker.is_alive() and not web.is_alive(), "Owned synthetic runtime did not stop."
