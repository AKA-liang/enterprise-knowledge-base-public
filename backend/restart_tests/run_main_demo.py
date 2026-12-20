"""Explicit loopback demo using synthetic fixtures, never the main installation.

Run through scripts/start-restart-demo.ps1. This is a developer test entry point;
controlled identity and scan fixtures are deliberately outside application code.
"""

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
from contextlib import nullcontext
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

import uvicorn
from business_fixtures import (
    document_event,
    drain,
    fields,
    grants,
    ingest,
    provision,
    send,
)
from conftest import FakeIdentityProvider
from domain_fixtures import subject
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from test_approvals import decide, submit
from test_domain_postgres import creator
from test_file_intake import ControlledScanner
from web_fixtures import configure_web, web_source

from app.restart import agent_cache_worker, chat_worker, file_worker, source_worker
from app.restart.application import create_app
from app.restart.cli import bootstrap, initialize
from app.restart.config import RestartSettings
from app.restart.database import create_database, sessions, verify_database
from app.restart.models import User

ROOT = Path(__file__).resolve().parents[2]


def demo_database_url(value):
    url = make_url(value)
    if (
        url.get_backend_name() != "postgresql"
        or url.host != "127.0.0.1"
        or not re.fullmatch(r"rag_restart_test(?:_[a-z0-9_]+)?", url.database or "")
        or url.query
    ):
        raise ValueError("Use an explicit loopback test database without URL options.")
    return url


def demo_directory(value):
    root = (ROOT / "tmp" / "restart-demo").resolve()
    folder = value.resolve()
    if folder == root or not folder.is_relative_to(root) or folder.exists():
        raise ValueError("Use a new directory below tmp/restart-demo.")
    folder.mkdir(parents=True)
    return folder


def assert_port_free(port):
    with socket.socket() as peer:
        peer.bind(("127.0.0.1", port))


def write_receipt(path, value):
    pending = path.with_suffix(".new")
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(path)


def seed(r):
    """All ordinary account, source and approval mutations use the application API."""
    admin = {"id": r.admin_id}
    employee = creator(r)("demo-employee")
    customer = creator(r)("demo-customer", kind="customer")
    membership = r.request(
        "POST",
        "/api/v1/customer-membership-requests",
        {"proposed_unit_name": "演示客户单位"},
        subject=subject(r, customer),
    )
    assert membership.status_code == 201
    approved = r.request(
        "POST",
        f"/api/v1/admin/customer-membership-requests/{membership.json()['resource']['id']}/decisions",
        {"decision": "approve"},
        revision=membership.json()["resource"]["revision"],
    )
    assert approved.status_code == 200
    connection = provision(r)
    record = ingest(r, connection)
    grants(r, record, [{"kind": "company"}, {"kind": "customer_account", "id": customer["id"]}])
    fields(r, ["name", "status", "owner", "progress"])
    synced = send(r, document_event(connection))
    assert synced.status_code == 202
    drain(r)
    view = r.request("GET", f"/api/v1/source-sync-runs/{synced.json()['sync_run_id']}")
    assert view.status_code == 200, "Read back the actual source sync receipt."
    source_doc = view.json()
    doc = r.request("GET", f"/api/v1/documents/{source_doc['document_id']}").json()
    approval = submit(
        r,
        admin,
        {"id": doc["id"], "version_id": doc["current_version_id"]},
        [
            {"kind": "company"},
            {"kind": "public"},
            {"kind": "customer_account", "id": customer["id"]},
        ],
    )
    assert decide(r, admin, approval, checked=True).status_code == 200
    return {
        "subjects": {
            "admin": "fixture-admin",
            "employee": subject(r, employee),
            "customer": subject(r, customer),
        },
        "document_id": doc["id"],
        "version_id": doc["current_version_id"],
        "record_id": record,
        "sample_question": "青松项目的例会在周几？负责人和登记进度是多少？",
    }


def run(folder, api_port, web_port, *, project_documents=False):
    assert_port_free(api_port)
    assert_port_free(web_port)
    base = RestartSettings()
    url = demo_database_url(
        dotenv_values(ROOT / ".env.restart.test").get("RESTART_TEST_POSTGRES_URL", "")
    )
    from personal_runtime import private_record, resume_provider, save_private_record

    saved = private_record(folder) if project_documents else None
    schema = (
        saved["schema"]
        if saved
        else ("restart_personal_" if project_documents else "restart_demo_") + uuid4().hex
    )
    sample_keys = [
        "subjects",
        "document_id",
        "version_id",
        "record_id",
        "sample_question",
        "project_documents",
    ]
    previous = json.loads((folder / "runtime.json").read_text(encoding="utf-8")) if saved else {}
    previous_samples = {key: previous[key] for key in sample_keys if key in previous}
    admin_engine = create_engine(url, hide_parameters=True)
    engine = None
    frontend = None
    stop = Event()
    thread = None
    created = bool(saved)
    receipt = {
        **previous_samples,
        "status": "starting",
        "pid": os.getpid(),
        "schema": schema,
        "persistent_personal_library": project_documents,
        "resumed": bool(saved),
    }
    try:
        if not saved:
            with admin_engine.begin() as db:
                db.execute(text(f'CREATE SCHEMA "{schema}"'))
            created = True
        settings = RestartSettings(
            _env_file=None,
            **{
                **base.model_dump(),
                "environment": "test",
                "auth_mode": "dev",
                "database_url": url.update_query_dict(
                    {"options": f"-csearch_path={schema}"}
                ).render_as_string(hide_password=False),
                "database_name": url.database,
                "instance_id": saved["instance_id"]
                if saved
                else ("rag-restart-personal-" if project_documents else "rag-restart-demo-")
                + uuid4().hex[:12],
                "command_hmac_secret": saved["command_hmac_secret"]
                if saved
                else uuid4().hex + uuid4().hex,
                "data_root": folder / "data",
                "control_root": folder / "control",
                "backup_root": folder / "backups",
                "backup_keyring_file": folder / "keys" / "backup.json",
                "native_profile_root": folder / "native",
                "agent_cache_root": folder / "agent-cache",
                "agent_public_base_url": f"http://127.0.0.1:{api_port}",
                "cors_origins": [f"http://127.0.0.1:{web_port}"],
            },
        )
        engine = create_database(settings)
        from app.restart.backup_keys import BackupKeys, initialize_keys

        if saved:
            verify_database(engine, settings.instance_id)
            BackupKeys(settings)
        else:
            if project_documents:
                save_private_record(folder, settings, schema)
            initialize(settings, engine)
            initialize_keys(settings)
        factory, provider = sessions(engine), FakeIdentityProvider(settings.instance_id)
        if saved:
            resume_provider(factory, provider)
            with factory() as db:
                admin_id = db.scalar(select(User.id).where(User.idp_subject == "fixture-admin"))
            if not admin_id:
                raise ValueError("The existing personal owner binding is required.")
        else:
            with factory() as db:
                admin_id = bootstrap(
                    db, settings, provider, username="admin", subject="fixture-admin"
                )
        app = create_app(settings, engine=engine, provider=provider)
        with TestClient(app) as client, web_source() as web:
            configure_web(SimpleNamespace(settings=settings), web)

            def request(
                method, path, body=None, *, key=None, revision=None, subject="fixture-admin"
            ):
                headers = {"X-Dev-Subject": subject, "Idempotency-Key": key or str(uuid4())}
                if revision is not None:
                    headers["If-Match"] = f'"v{revision}"'
                return client.request(method, path, json=body, headers=headers)

            runtime = SimpleNamespace(
                settings=settings,
                factory=factory,
                provider=provider,
                client=client,
                request=request,
                admin_id=admin_id,
            )
            if saved:
                samples = previous_samples
                flag = folder / "stop"
                from app.restart.private_files import no_links

                if no_links(flag).exists():
                    flag.unlink()
            else:
                samples = seed(runtime)
            if project_documents and not saved:
                from project_corpus import import_personal_documents

                corpus = import_personal_documents(runtime, ROOT, folder / "project-documents")
                samples["project_documents"] = {
                    "manifest": "project-documents.json",
                    "count": corpus["count"],
                    "visibility": corpus["visibility"],
                    "owner_user_id": corpus["owner_user_id"],
                }
            if project_documents:
                from app.restart.runtime_security import audit_storage

                write_receipt(
                    folder / "storage-security.json", audit_storage(settings, engine=engine)
                )
            server = uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="warning")
            )

            def workers():
                while not stop.wait(0.25):
                    if (folder / "stop").exists() or frontend.poll() is not None:
                        server.should_exit = True
                        return
                    try:
                        source_worker.run_one(factory, settings, scanner=ControlledScanner())
                        file_worker.run_one(factory, settings, scanner=ControlledScanner())
                        if project_documents:
                            from model_metering import run_metered_chat

                            run_metered_chat(factory, settings, folder / "model-usage.jsonl")
                        else:
                            chat_worker.run_one(factory, settings)
                        agent_cache_worker.run_one(factory, settings)
                    except Exception as exc:
                        write_receipt(
                            folder / "worker-error.json",
                            {"safe_error": getattr(exc, "code", type(exc).__name__)},
                        )

            env = {
                **os.environ,
                "VITE_RESTART_API_PROXY_TARGET": f"http://127.0.0.1:{api_port}",
                "VITE_RESTART_AUTH_MODE": "dev",
                "VITE_RESTART_DEV_SUBJECT": "fixture-admin",
                "VITE_RESTART_DEMO": "true",
                "VITE_RESTART_PROJECT_DOCUMENTS": "true" if project_documents else "false",
            }
            node = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
            with (folder / "frontend.log").open("w", encoding="utf-8") as log:
                frontend = subprocess.Popen(
                    [
                        node,
                        str(ROOT / "frontend/node_modules/vite/bin/vite.js"),
                        "--mode",
                        "restart",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(web_port),
                        "--strictPort",
                    ],
                    cwd=ROOT / "frontend",
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                receipt.update(
                    {
                        "status": "running",
                        "api_url": f"http://127.0.0.1:{api_port}",
                        "web_url": f"http://127.0.0.1:{web_port}",
                        "frontend_pid": frontend.pid,
                        "model": settings.chat_model,
                        "identity": "controlled",
                        "scanner": "controlled",
                        "sources": "synthetic",
                        **samples,
                    }
                )
                write_receipt(folder / "runtime.json", receipt)
                thread = Thread(target=workers, daemon=True)
                thread.start()
                print(
                    json.dumps(
                        {"running": True, "web_url": receipt["web_url"], "directory": str(folder)}
                    ),
                    flush=True,
                )
                try:
                    server.run()
                finally:
                    stop.set()
                    thread.join(timeout=settings.chat_timeout_seconds + 10)
                    if thread.is_alive():
                        raise RuntimeError(
                            "Demo worker has not stopped; preserve the owned schema."
                        )
    finally:
        stop.set()
        if frontend and frontend.poll() is None:
            frontend.terminate()
            frontend.wait(timeout=15)
        if engine:
            engine.dispose()
        # A running worker retains its data. Only drop our exact owned names.
        cleanup_complete = not (thread and thread.is_alive())
        if created and cleanup_complete and not project_documents:
            with admin_engine.begin() as db:
                db.execute(text(f'DROP SCHEMA IF EXISTS "{schema}_business" CASCADE'))
                db.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin_engine.dispose()
        write_receipt(
            folder / "runtime.json",
            {
                **receipt,
                "status": "stopped" if cleanup_complete else "cleanup_pending",
                "schema_cleanup_complete": cleanup_complete and not project_documents,
                "data_preserved": project_documents,
            },
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=18085)
    parser.add_argument("--web-port", type=int, default=5175)
    parser.add_argument("--project-documents", action="store_true")
    args = parser.parse_args()
    try:
        from personal_runtime import instance_lock, personal_directory

        folder = (
            personal_directory(args.directory)
            if args.project_documents
            else demo_directory(args.directory)
        )
        with instance_lock(folder) if args.project_documents else nullcontext():
            run(folder, args.api_port, args.web_port, project_documents=args.project_documents)
    except Exception as exc:
        raise SystemExit(getattr(exc, "code", type(exc).__name__)) from None


if __name__ == "__main__":
    main()
