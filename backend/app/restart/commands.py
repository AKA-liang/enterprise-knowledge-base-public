import base64
import hashlib
import hmac
import json
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.restart.config import RestartSettings
from app.restart.database import lock_installation
from app.restart.models import (
    AuditEvent,
    ConsumerReceipt,
    Operation,
    OutboxEvent,
    ProjectionOffset,
    User,
)
from app.restart.schemas import OperationView, PatchModel, ResourceRef
from app.restart.security import require_admin


def etag(revision: int) -> str:
    return f'"v{revision}"'


def check_etag(value: str | None, revision: int) -> None:
    if value is None:
        raise ApiError(428, "PRECONDITION_REQUIRED", "Read the resource before changing it.")
    if value != etag(revision):
        raise ApiError(409, "ETAG_MISMATCH", "The resource changed; reload before retrying.")


def _canonical(value):
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat() if value.tzinfo else value.isoformat()
    if isinstance(value, BaseModel):
        values = {k: _canonical(v) for k, v in value.model_dump(mode="python").items()}
        return (
            {"provided_fields": sorted(value.model_fields_set), "values": values}
            if isinstance(value, PatchModel)
            else values
        )
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return value


def digest(settings: RestartSettings, payload) -> str:
    # A keyed fingerprint cannot be used as an offline password-guessing oracle.
    value = json.dumps(_canonical(payload), sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(
        settings.command_hmac_secret.get_secret_value().encode(),
        b"command\0" + value,
        hashlib.sha256,
    ).hexdigest()


def begin_command(
    db: Session,
    settings: RestartSettings,
    *,
    actor_id: str | None,
    method: str,
    resource: str,
    key: str | None,
    payload: BaseModel,
    action: str,
    request_id: str,
    authorize: Callable | None = None,
    actor_key: str | None = None,
) -> tuple[Operation, bool]:
    installation = lock_installation(db)
    from app.restart.control import verify_current

    verify_current(db, settings)
    if authorize is not None:
        authorize()
    else:
        require_admin(db, actor_id)
    owner = actor_key or actor_id
    if not owner:
        raise ApiError(401, "AUTHENTICATION_REQUIRED", "A current actor is required.")
    if key is None or not 8 <= len(key) <= 128 or not key.isascii() or not key.isprintable():
        raise ApiError(400, "VALIDATION_ERROR", "A valid Idempotency-Key is required.")
    fingerprint = digest(settings, payload)
    operation = db.scalar(
        select(Operation).where(
            Operation.actor_key == owner,
            Operation.method == method,
            Operation.resource_ref == resource,
            Operation.key == key,
        )
    )
    if operation is not None:
        if not hmac.compare_digest(operation.command_hash, fingerprint):
            raise ApiError(409, "IDEMPOTENCY_CONFLICT", "The key belongs to a different command.")
        return operation, True
    operation = Operation(
        actor_key=owner,
        caller_ref=db.info.get("agent_caller_ref"),
        actor_user_id=actor_id,
        method=method,
        resource_ref=resource,
        key=key,
        command_hash=fingerprint,
        action=action,
        request_id=request_id,
    )
    db.add(operation)
    db.flush()
    installation.revision += 1
    db.flush()
    return operation, False


def record_result(
    db: Session,
    op: Operation,
    *,
    aggregate_kind: str,
    revision: int,
    result: str,
    previous_status: str | None = None,
    new_status: str | None = None,
    status_event_id: str | None = None,
) -> None:
    actor = db.get(User, op.actor_user_id) if op.actor_user_id else None
    db.add(
        AuditEvent(
            caller_ref=op.caller_ref,
            actor_kind=actor.account_kind
            if actor
            else ("visitor" if op.actor_key.startswith("visitor:") else "system"),
            actor_user_id=op.actor_user_id,
            visitor_session_id=op.actor_key.removeprefix("visitor:")
            if op.actor_key.startswith("visitor:")
            else None,
            action=op.action,
            resource_ref=op.resource_ref,
            target_id=op.target_id,
            operation_id=op.id,
            request_id=op.request_id,
            result=result,
            safe_error=op.safe_error,
            safe_details={"previous_status": previous_status, "new_status": new_status}
            if previous_status is not None
            else {},
        )
    )
    if op.target_id:
        db.add(
            OutboxEvent(
                aggregate_kind=aggregate_kind,
                aggregate_id=op.target_id,
                aggregate_revision=revision,
                event_type=f"{op.action}.{result}",
                operation_id=op.id,
                payload={
                    "resource_id": op.target_id,
                    "revision": revision,
                    **(
                        {
                            "previous_status": previous_status,
                            "new_status": new_status,
                            "status_event_id": status_event_id,
                        }
                        if previous_status is not None
                        else {}
                    ),
                },
            )
        )
    db.flush()


def operation_view(op: Operation) -> OperationView:
    file_kind = (
        "content_grant"
        if op.action == "file.content_grant"
        else "version"
        if op.action == "file.rescan"
        else "candidate"
    )
    return OperationView(
        operation_id=op.id,
        state=op.state,
        phase=op.phase,
        result_ref=ResourceRef(
            kind={
                "account": "account",
                "registration": "account",
                "department": "department",
                "customer_unit": "customer_unit",
                "customer_membership": "customer_membership_request",
                "document": "document",
                "approval": "approval_request",
                "scope_batch": "scope_change_batch",
                "security_view": "security_log_view_grant",
                "security_retention": "security_cleanup",
                "security_cleanup": "security_cleanup",
                "personal_purge": "purge_operation",
                "knowledge": "chat_run",
                "business": "business_type"
                if op.action == "business.fields"
                else "business_object",
                "source": "source_sync_run",
            }.get(
                op.action.split(".")[0], file_kind if op.action.startswith("file.") else "operation"
            ),
            id=op.target_id,
        )
        if op.target_id
        else None,
        safe_error=op.safe_error,
        retryable=op.state in {"pending", "pending_reconciliation"},
        revision=op.revision,
        status_url=f"/api/v1/operations/{op.id}",
    )


def encode_cursor(settings: RestartSettings, context: dict) -> str:
    raw = json.dumps(context, sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.new(
        settings.command_hmac_secret.get_secret_value().encode(),
        b"cursor\0" + raw,
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(signature + raw).decode().rstrip("=")


def decode_cursor(settings: RestartSettings, value: str, expected: dict) -> str:
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        signature, payload = raw[:32], raw[32:]
        wanted = hmac.new(
            settings.command_hmac_secret.get_secret_value().encode(),
            b"cursor\0" + payload,
            hashlib.sha256,
        ).digest()
        body = json.loads(payload)
        if not hmac.compare_digest(signature, wanted) or not isinstance(body, dict):
            raise ValueError
        last_id = str(UUID(body.pop("last_id")))
        if body != expected:
            raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "The listing context changed; reload.")
        return last_id
    except (ValueError, KeyError, TypeError) as exc:
        raise ApiError(400, "VALIDATION_ERROR", "Invalid cursor.") from exc


def consume_projection_event(
    db: Session,
    event_id: str,
    consumer: str,
    handler: Callable[[Session, OutboxEvent], None],
) -> str:
    """Handlers write transactional DB projections; no external side effects here."""
    lock_installation(db)
    from app.restart.control import verify_current

    verify_current(db, db.info["restart_settings"])
    previous = db.scalar(
        select(ConsumerReceipt).where(
            ConsumerReceipt.event_id == event_id,
            ConsumerReceipt.consumer == consumer,
        )
    )
    if previous:
        return previous.result
    event = db.get(OutboxEvent, event_id)
    if event is None:
        raise ApiError(404, "RESOURCE_NOT_FOUND", "Event unavailable.")
    identity = (consumer, event.aggregate_kind, event.aggregate_id)
    offset = db.get(ProjectionOffset, identity)
    if offset is None:
        offset = ProjectionOffset(
            consumer=consumer,
            aggregate_kind=event.aggregate_kind,
            aggregate_id=event.aggregate_id,
            revision=0,
        )
        db.add(offset)
    result = "skipped_stale" if event.aggregate_revision <= offset.revision else "applied"
    if result == "applied":
        handler(db, event)
        offset.revision = event.aggregate_revision
    db.add(ConsumerReceipt(consumer=consumer, event_id=event_id, result=result))
    db.flush()
    return result
