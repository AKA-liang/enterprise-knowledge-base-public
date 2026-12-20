"""Explicit durable chat worker. Every send and commit revalidates its exact evidence plan."""

import argparse
import json
import re
from datetime import timedelta
from time import sleep
from uuid import uuid4

from sqlalchemy import or_, select

from app.core.errors import ApiError
from app.restart.audit import aware
from app.restart.chat_model import ChatModel, safe_kind
from app.restart.commands import record_result
from app.restart.context import current_context, visitor_context
from app.restart.control import verify_current
from app.restart.database import lock_installation
from app.restart.knowledge import processing_plan
from app.restart.knowledge_schemas import Selection
from app.restart.models import AnswerSegment, ChatRun, Citation, Conversation, Operation, now
from app.restart.worker_runtime import guarded_poll


def context_for(db, run):
    key = db.get(Conversation, run.conversation_id).actor_key
    return (
        visitor_context(db, key.removeprefix("visitor:"), str(uuid4()))
        if key.startswith("visitor:")
        else current_context(db, key, str(uuid4()))
    )


def claim(factory, settings):
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        run = db.scalar(
            select(ChatRun)
            .where(
                or_(
                    ChatRun.state == "queued",
                    (ChatRun.state == "running") & (ChatRun.lease_until <= now()),
                )
            )
            .order_by(ChatRun.created_at)
            .limit(1)
        )
        if run is None:
            return None
        if run.state == "running":
            # A timed out external completion has unknown billing/result. Never
            # automatically resend it under a replacement attempt.
            finish(db, run, "failed", "MODEL_RESULT_UNCONFIRMED")
            return (run.id, None)
        run.state, run.token = "running", str(uuid4())
        run.attempt += 1
        run.lease_until = now() + timedelta(seconds=settings.chat_lease_seconds)
        return run.id, run.token


def current(db, identity):
    row = db.get(ChatRun, identity[0], populate_existing=True)
    return (
        row
        if row
        and row.state == "running"
        and row.token == identity[1]
        and aware(row.lease_until) > now()
        else None
    )


def finish(db, run, state, error=None):
    run.state, run.safe_error, run.token = state, error, None
    op = db.get(Operation, run.operation_id)
    op.state, op.phase, op.safe_error = "failed" if error else "applied", state, error
    op.revision += 1
    record_result(
        db,
        op,
        aggregate_kind="chat_run",
        revision=op.revision,
        result="failed" if error else "applied",
    )


def prepare(factory, settings, identity, adapter):
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        run = current(db, identity)
        if run is None:
            return None
        try:
            ctx = context_for(db, run)
            plan, evidence = processing_plan(
                db,
                settings,
                ctx,
                Selection.model_validate(run.selection),
                run.question or "",
                adapter,
                scope=run.query_scope,
                source_choice=run.source_choice,
                web_run_id=run.id if run.web_choice.get("enabled") else None,
            )
            run.source_choice = getattr(adapter, "last_source_choice", run.source_choice)
            run.plan = plan
            if not evidence:
                finish(db, run, "evidence_insufficient")
                return None
            if re.search(
                r"求和|合计|平均|统计|总数|加起来|\b(sum|average|count|calculate)\b",
                run.question or "",
                re.I,
            ):
                save_evidence(db, run, evidence)
                finish(db, run, "unsupported_calculation")
                return None
            return run.question, plan, evidence
        except ApiError as exc:
            finish(
                db,
                run,
                "context_changed"
                if exc.code in {"RESOURCE_NOT_FOUND", "AUTHENTICATION_REQUIRED"}
                else "failed",
                exc.code,
            )
            return None


def save_evidence(db, run, evidence):
    refs = {}
    for e in evidence:
        citation = Citation(
            run_id=run.id,
            document_id=e.get("document_id"),
            version_id=e.get("version_id"),
            chunk_id=e["ref"] if "document_id" in e else None,
            record_snapshot_id=e.get("record_snapshot_id"),
            field_codes=e.get("field_codes"),
            web_result_id=e.get("web_result_id"),
        )
        db.add(citation)
        db.flush()
        refs[e["ref"]] = citation.id
    return refs


def run_one(
    factory, settings, *, adapter=None, before_send=None, after_result=None, web_provider=None
):
    adapter = adapter or ChatModel(settings)
    if adapter.evidence_kind == "test" and settings.environment != "test":
        raise ApiError(503, "TEST_ADAPTER_FORBIDDEN", "Test generation is forbidden here.")
    identity = claim(factory, settings)
    if identity is None:
        return False
    if identity[1] is None:
        return True
    with factory() as db:
        run = current(db, identity)
        if run and run.web_choice.get("enabled"):
            from app.restart.web import search
            from app.restart.web_schemas import WebSearchCreate

            try:
                ctx = context_for(db, run)
                search(
                    db,
                    settings,
                    ctx.user_id,
                    ctx.request_id,
                    WebSearchCreate(
                        question=run.question, keywords=run.web_choice.get("keywords", [])
                    ),
                    f"chat-web-{run.id}",
                    run_id=run.id,
                    provider=web_provider,
                )
            except ApiError as exc:
                db.rollback()
                lock_installation(db)
                verify_current(db, settings)
                row = current(db, identity)
                if row:
                    finish(db, row, "context_changed", exc.code)
                    db.commit()
                return True
    if settings.retrieval_mode == "spark":
        from app.restart.gpu_retrieval import rank
        from app.restart.knowledge import eligible

        adapter.retrieval_cache = {}
        with factory() as db:
            row = current(db, identity)
            if row and row.query_scope != "business":
                try:
                    selection = Selection.model_validate(row.selection)
                    ctx, data = eligible(db, settings, context_for(db, row), selection)
                    rank(
                        db,
                        settings,
                        ctx,
                        selection,
                        data,
                        row.question or "",
                        "natural",
                        reliable=True,
                        cache=adapter.retrieval_cache,
                    )
                except ApiError:
                    # The existing prepare path records the current rejection.
                    adapter.retrieval_cache = {}
    prepared = prepare(factory, settings, identity, adapter)
    if prepared is None:
        return True
    question, plan, evidence = prepared
    if before_send:
        before_send()
    # Re-read in its own transaction immediately before the actual model send.
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        run = current(db, identity)
        if run is None:
            return True
        try:
            latest, checked = processing_plan(
                db,
                settings,
                context_for(db, run),
                Selection.model_validate(run.selection),
                question,
                adapter,
                scope=run.query_scope,
                source_choice=run.source_choice,
                web_run_id=run.id if run.web_choice.get("enabled") else None,
            )
            if latest != plan or checked != evidence:
                raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "Evidence changed before model use.")
        except ApiError as exc:
            finish(db, run, "context_changed", exc.code)
            return True
        # Keep the authority lock through outbound admission. Concurrent governance
        # commits after this admission cannot be reported as preceding the send.
        try:
            answer, failure = adapter.answer(question, evidence), None
        except ApiError as exc:
            answer, failure = None, exc.code
        except Exception:
            answer, failure = None, "MODEL_UNAVAILABLE"
    if after_result:
        after_result()
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        run = current(db, identity)
        if run is None:
            return True
        try:
            latest, checked = processing_plan(
                db,
                settings,
                context_for(db, run),
                Selection.model_validate(run.selection),
                question,
                adapter,
                scope=run.query_scope,
                source_choice=run.source_choice,
                web_run_id=run.id if run.web_choice.get("enabled") else None,
            )
            if latest != plan or checked != evidence:
                raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "Evidence changed during generation.")
            if failure:
                finish(db, run, "failed", failure)
            else:
                from app.restart.chat_model import ModelAnswer

                answer = ModelAnswer.model_validate(answer)
                allowed = {e["ref"] for e in evidence}
                if (answer.outcome == "completed" and not answer.segments) or any(
                    str(r) not in allowed for s in answer.segments for r in s.source_refs
                ):
                    raise ApiError(503, "MODEL_RESPONSE_INVALID", "Invalid source references.")
                if answer.outcome != "completed" and answer.segments:
                    raise ApiError(503, "MODEL_RESPONSE_INVALID", "Unexpected generated content.")
                refs = save_evidence(db, run, evidence)
                for n, s in enumerate(answer.segments):
                    db.add(
                        AnswerSegment(
                            run_id=run.id,
                            ordinal=n,
                            kind=safe_kind(s, evidence),
                            body=s.text,
                            source_ids=[refs[str(i)] for i in s.source_refs],
                        )
                    )
                finish(db, run, answer.outcome)
        except ApiError as exc:
            finish(db, run, "context_changed", exc.code)
    return True


def main():
    from app.restart.config import RestartSettings
    from app.restart.database import create_database, sessions, verify_database

    parser = argparse.ArgumentParser(description="Restart-only chat worker")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    while True:
        worked = guarded_poll(run_one, sessions(engine), settings, once=args.once)
        if args.once:
            print(json.dumps({"worked": worked}))
            break
        if not worked:
            sleep(1)


if __name__ == "__main__":
    main()
