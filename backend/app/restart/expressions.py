from sqlalchemy import String
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement


class UUIDAsText(FunctionElement):
    """Keep nested UUID casts comparable to PostgreSQL's reflected index expressions."""

    type = String()
    inherit_cache = True


@compiles(UUIDAsText)
def portable_uuid_text(element, compiler, **kwargs):
    return f"CAST({compiler.process(element.clauses, **kwargs)} AS VARCHAR)"


@compiles(UUIDAsText, "postgresql")
def postgres_uuid_text(element, compiler, **kwargs):
    # Alembic normalizes native :: casts even inside COALESCE, unlike nested CAST().
    return f"{compiler.process(element.clauses, **kwargs)}::varchar"
