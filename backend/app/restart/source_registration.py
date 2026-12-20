"""Local operator provisioning. Tokens come from an environment variable, never argv."""

import argparse
import hashlib
import json
import os
import re

from sqlalchemy import select

from app.restart.business import PROVENANCE
from app.restart.models import Installation
from app.restart.source_models import BusinessType, SourceConnection


def register(db, *, name, kind, configuration_ref, token, ordering_contract, types):
    if kind not in {"oa", "project", "website"} or len(token) < 32:
        raise ValueError(
            "A source kind and dedicated token of at least 32 characters are required."
        )
    row = db.scalar(
        select(SourceConnection).where(SourceConnection.configuration_ref == configuration_ref)
    )
    if row:
        raise ValueError("A connection with this configuration reference already exists.")
    for code, fields in types.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) or not fields:
            raise ValueError("A stable registered type and fields are required.")
        for field, spec in fields.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", field) or spec.get("type") not in {
                "text",
                "number",
                "boolean",
                "attachments",
            }:
                raise ValueError("Invalid field registration.")
            if type(spec.get("lookup", False)) is not bool or (
                spec.get("lookup") and spec["type"] != "text"
            ):
                raise ValueError("Lookup fields must be explicitly registered text fields.")
        fields = {**fields, **{f: {"type": "text"} for f in PROVENANCE}}
        typ = db.scalar(select(BusinessType).where(BusinessType.code == code))
        if typ and typ.field_registry != fields:
            raise ValueError("Existing field registrations require an explicit mapping migration.")
        if typ is None:
            db.add(BusinessType(code=code, field_registry=fields))
    row = SourceConnection(
        name=name,
        source_kind=kind,
        configuration_ref=configuration_ref,
        credential_digest=hashlib.sha256(token.encode()).hexdigest(),
        ordering_contract=ordering_contract,
    )
    db.add(row)
    db.get(Installation, 1).revision += 1
    db.flush()
    return row.id


def main():
    from pathlib import Path

    from app.restart.config import RestartSettings
    from app.restart.control import verify_current
    from app.restart.database import create_database, lock_installation, sessions, verify_database

    parser = argparse.ArgumentParser(
        description="Provision a trusted source manifest in this empty-start installation"
    )
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--token-env", required=True)
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    with sessions(engine).begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        identity = register(db, token=os.environ.get(args.token_env, ""), **manifest)
    print(json.dumps({"connection_ref": identity}))


if __name__ == "__main__":
    main()
