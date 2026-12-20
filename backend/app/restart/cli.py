import argparse
import json
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from app.core.errors import ApiError
from app.restart.commands import digest, record_result
from app.restart.config import ROOT, RestartSettings
from app.restart.database import create_database, lock_installation, sessions, verify_database
from app.restart.identity import RestartIdentityProvider
from app.restart.models import Installation, Operation, RoleAssignment, User
from app.restart.schemas import login_key
from app.restart.service import reconcile_operation


def initialize(settings: RestartSettings, engine=None) -> None:
    engine = engine or create_database(settings)
    verify_database(engine, settings.instance_id, allow_empty=True, require_head=False)
    config = Config(str(ROOT / "alembic.restart.ini"))
    config.attributes["restart_settings"] = settings
    config.attributes["restart_engine"] = engine
    command.upgrade(config, "head")
    verify_database(engine, settings.instance_id)
    from app.restart.backups import BackupStore
    from app.restart.control import FactStore

    with engine.connect() as connection:
        sequence = connection.scalar(select(Installation.control_sequence))
    if sequence and not settings.facts_root.exists():
        raise ApiError(
            503, "CONTROL_FACTS_UNAVAILABLE", "The existing independent fact store is required."
        )
    FactStore(settings).initialize()
    BackupStore(settings).initialize()
    settings.object_root.mkdir(parents=True, exist_ok=True)


def bootstrap(
    db,
    settings: RestartSettings,
    provider: RestartIdentityProvider,
    *,
    username: str,
    subject: str,
    display_name: str | None = None,
) -> str:
    external = provider.get(subject)
    normalized = login_key(username)
    if external is None or external.username != normalized or not external.enabled:
        raise ApiError(409, "IDENTITY_BINDING_MISMATCH", "Verify the exact enabled identity first.")
    lock_installation(db)
    existing = db.scalar(select(User).where(User.idp_subject == subject))
    if existing:
        role = db.scalar(
            select(RoleAssignment.id).where(
                RoleAssignment.user_id == existing.id,
                RoleAssignment.role == "system_admin",
                RoleAssignment.valid_to.is_(None),
            )
        )
        if existing.idp_subject == subject and existing.login_key == normalized and role:
            return existing.id
        raise ApiError(409, "BOOTSTRAP_ALREADY_COMPLETED", "The installation already has accounts.")
    if db.scalar(select(User.id).limit(1)) is not None:
        raise ApiError(409, "BOOTSTRAP_ALREADY_COMPLETED", "The installation already has accounts.")
    user = User(
        username=normalized,
        login_key=normalized,
        idp_subject=subject,
        display_name=display_name or username.strip(),
        account_kind="employee",
        status="active",
    )
    db.add(user)
    db.flush()
    db.add(RoleAssignment(user_id=user.id, role="system_admin", scope_kind="company"))
    op = Operation(
        actor_key="system:bootstrap",
        actor_user_id=None,
        method="CLI",
        resource_ref="bootstrap",
        key="initial-bootstrap",
        command_hash=digest(settings, {"username": normalized, "subject": subject}),
        action="account.bootstrap",
        target_id=user.id,
        state="applied",
        phase="committed",
        request_id=str(uuid4()),
    )
    db.add(op)
    db.flush()
    record_result(db, op, aggregate_kind="account", revision=user.revision, result="applied")
    db.commit()
    return user.id


def main():
    parser = argparse.ArgumentParser(
        description="Explicit empty-start administration; never reads APP_*."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("manifest")
    admin = commands.add_parser("bootstrap")
    admin.add_argument("--username", required=True)
    admin.add_argument("--subject", required=True)
    admin.add_argument("--display-name")
    reconcile = commands.add_parser("reconcile")
    reconcile.add_argument("operation_id")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    if args.command == "init":
        initialize(settings, engine)
        print(
            json.dumps(
                {
                    "initialized": True,
                    "instance": settings.instance_id,
                    "database": settings.database_name,
                }
            )
        )
        return
    verify_database(engine, settings.instance_id)
    if args.command == "manifest":
        from app.restart.application import create_app

        app = create_app(settings, engine=engine)
        print(
            json.dumps(
                {
                    "instance": settings.instance_id,
                    "database": settings.database_name,
                    "queue_prefix": settings.queue_prefix,
                    "cache_prefix": settings.cache_prefix,
                    "object_root": str(settings.object_root),
                    "native_root": str(settings.native_root),
                    "routes": sorted(app.openapi()["paths"]),
                    "automatic_legacy_workers": [],
                    "legacy_data_imported": False,
                }
            )
        )
        return
    provider = RestartIdentityProvider(settings)
    with sessions(engine)() as db:
        if args.command == "bootstrap":
            result = {
                "user_id": bootstrap(
                    db,
                    settings,
                    provider,
                    username=args.username,
                    subject=args.subject,
                    display_name=args.display_name,
                )
            }
        else:
            op = reconcile_operation(db, settings, provider, args.operation_id)
            result = {"operation_id": op.id, "state": op.state, "safe_error": op.safe_error}
        print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except ApiError as error:
        # Never print identity response bodies, URLs with credentials or passwords.
        raise SystemExit(error.code) from None
