import hashlib

from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.restart import agent_models, source_models, web_models  # noqa: F401 - register schemas
from app.restart.config import RestartSettings
from app.restart.models import Base, Installation

HEAD = "20261023_g001"


def create_database(settings: RestartSettings) -> Engine:
    engine = create_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,
        hide_parameters=True,
    )
    engine.restart_settings = settings
    if engine.dialect.name == "sqlite":
        engine = engine.execution_options(schema_translate_map={"business": None})
        engine.restart_settings = settings
        engine.restart_business_schema = None

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

    else:
        with engine.connect() as connection:
            application_schema = connection.scalar(text("SELECT current_schema()"))
        business_schema = (
            "business" if application_schema == "public" else application_schema + "_business"
        )
        if len(business_schema.encode("utf-8")) > 63:
            business_schema = (
                "restart_business_" + hashlib.sha256(application_schema.encode()).hexdigest()[:24]
            )
        engine = engine.execution_options(schema_translate_map={"business": business_schema})
        engine.restart_settings = settings
        engine.restart_business_schema = business_schema

    return engine


def verify_database(
    engine: Engine, instance_id: str, *, allow_empty: bool = False, require_head: bool = True
) -> None:
    tables = set(inspect(engine).get_table_names())
    if allow_empty and not tables:
        return
    if "restart_installation" not in tables:
        raise RuntimeError("Refusing a nonempty database without a restart installation marker.")
    if tables - ({t.name for t in Base.metadata.tables.values()} | {"alembic_version"}):
        raise RuntimeError("Refusing a database containing unknown or legacy application tables.")
    if require_head and engine.dialect.name == "postgresql":
        business_tables = set(
            inspect(engine).get_table_names(schema=engine.restart_business_schema)
        )
        if business_tables != {
            t.name for t in Base.metadata.tables.values() if t.schema == "business"
        }:
            raise RuntimeError("The complete independent business schema is required.")
    with Session(engine) as db:
        # Pre-migration verification must only read the original marker fields;
        # the current ORM also includes columns added by later revisions.
        installed_id = db.scalar(select(Installation.instance_id).where(Installation.id == 1))
        if installed_id != instance_id:
            raise RuntimeError("The database installation does not match the restart instance.")
        if require_head and (
            "alembic_version" not in tables
            or db.scalar(text("SELECT version_num FROM alembic_version")) != HEAD
        ):
            raise RuntimeError("Apply the explicit restart migrations before starting the API.")


def lock_installation(db: Session) -> Installation:
    # Identity writes are rare. One lock gives role revocation, parent changes and
    # command acceptance a single commit order without a process-local mutex.
    return db.scalars(
        select(Installation)
        .where(Installation.id == 1)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def sessions(engine: Engine):
    factory = sessionmaker(
        engine,
        expire_on_commit=False,
        autoflush=False,
        info={"restart_settings": getattr(engine, "restart_settings", None)},
    )
    from app.restart.audit_facts import capture_facts
    from app.restart.control import persist_authority, track_changes

    event.listen(factory, "before_flush", capture_facts)
    event.listen(factory, "after_flush", track_changes)
    event.listen(factory, "before_commit", persist_authority)
    return factory
