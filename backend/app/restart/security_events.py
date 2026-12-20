"""Minimal peer metadata; no forwarded IP trust, request text or fingerprinting."""

from ipaddress import ip_address
from uuid import UUID

from app.restart.models import SecurityEvent


def query_category(path):
    if path == "/api/v1/my/purge-results":
        return "own_purge"
    if path.startswith("/api/v1/purge-operations/") or path == "/api/v1/admin/purge-operations":
        return "purge_operations"
    if path in {
        "/api/v1/admin/personal-isolation-plans",
        "/api/v1/maintenance-handovers",
        "/api/v1/admin/managed-backups",
        "/api/v1/admin/recovery-runs",
    }:
        return "lifecycle_operations"
    if path == "/api/v1/security-events":
        return "security"
    if path == "/api/v1/governance-events":
        return "governance"
    if path == "/api/v1/admin/operations-audit":
        return "operations"
    if path.startswith("/api/v1/documents/") and path.endswith("/events"):
        return "document"
    if path.startswith("/api/v1/admin/security-log-view-grants/"):
        return "security_grants"
    if path.startswith(("/api/v1/admin/retention-policies/", "/api/v1/admin/security-cleanups/")):
        return "security_retention"
    return None


def record_security(factory, request, status):
    if not request.url.path.startswith("/api/v1/") or getattr(request.state, "actor_id", None):
        return
    if request.method == "OPTIONS":
        return
    try:
        peer = str(ip_address(request.client.host)) if request.client else None
    except ValueError:
        peer = None
    route = request.scope.get("route")
    identity = request.path_params.get("document_id") or request.path_params.get("version_id")
    try:
        identity = str(UUID(str(identity))) if identity else None
    except ValueError:
        identity = None
    with factory.begin() as db:
        db.add(
            SecurityEvent(
                ip_address=peer,
                visitor_session_id=getattr(request.state, "visitor_session_id", None),
                request_id=str(request.state.request_id),
                action=f"http.{request.method.lower()}",
                resource_ref=getattr(route, "path", "unmatched_route"),
                resource_id=identity,
                result="success" if status < 400 else "denied" if status < 500 else "failed",
                http_status=status,
            )
        )
