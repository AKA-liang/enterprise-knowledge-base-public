from alembic import context
from sqlalchemy import MetaData

from app.restart.config import RestartSettings
from app.restart.database import create_database, verify_database
from app.restart.models import Base

config = context.config
settings = config.attributes.get("restart_settings") or RestartSettings()
config.attributes["restart_instance_id"] = settings.instance_id

if context.is_offline_mode():
    context.configure(
        url=settings.database_url.get_secret_value(),
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = config.attributes.get("restart_engine") or create_database(settings)
    verify_database(engine, settings.instance_id, allow_empty=True, require_head=False)
    with engine.connect() as connection:
        business_schema = engine.restart_business_schema
        metadata = MetaData()
        for table in Base.metadata.tables.values():
            table.to_metadata(
                metadata,
                schema=business_schema if table.schema == "business" else None,
                referred_schema_fn=lambda _table, _schema, _fk, referred: (
                    business_schema if referred == "business" else referred
                ),
            )
        context.configure(
            connection=connection,
            target_metadata=metadata,
            compare_type=True,
            include_schemas=engine.dialect.name == "postgresql",
            include_name=lambda name, kind, parent: (
                kind != "schema" or name in {None, business_schema}
            ),
        )
        with context.begin_transaction():
            context.run_migrations()
