"""Återskrivning — a flow writes its records back to a list in another system.

A flow normally ends when its records are stored here. With a ``write`` block
in its ``flow_definition`` the run goes one step further: the records are
turned into rows and handed to a second connection, the *target*, which
updates the columns named on the rows that already exist there.

    "write": {
      "connection_id": "<the target connection>",
      "mode": "preview",                    # or "write"
      "key_field": "source_item_id",        # the record field holding the row's id in the target
      "label_field": "name",                # what the result calls a row
      "fields": [
        {"from": "is_critical", "to": "Kritisk", "values": {"true": "Ja", "false": "Nej"}},
        {"from": ["RUNS_ON:out:Server", "RUNS_ON:out:TechnologyComponent"], "to": "K_x00f6_rsp_x00e5_"}
      ]
    }

What it will and will not do:
  - only the columns in ``fields`` are written, and only where the value differs;
  - rows are never created and never deleted – a record without a matching
    row is reported as missing;
  - ``mode: preview`` (the default) writes nothing and reports what would
    change; the result is kept on the run (``details.write``);
  - a column whose ``from`` field no record has is skipped with a warning
    rather than emptied – a misspelt field must not blank a list. (Of several
    fields feeding one column, one existing is enough.)

A value is the record's field as text; several ``from`` fields are joined one
per line; ``values`` translates (true/false and exact texts). A dotted name
(``attributes.status``) reads inside a nested field.
"""
from __future__ import annotations

import uuid
from typing import Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.connectors.registry import get_connector_class
from app.models.connection import ConnectionORM
from app.services.crypto_service import decrypt_credentials

log = structlog.get_logger(__name__)

_MAX_LISTED = 100  # missing/failed rows the result lists in full


class OgiltigAterskrivning(ValueError):
    """Flödets write-block går inte att använda – texten är till för administratören."""


class FieldMap(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    source: list[str] = Field(alias="from", min_length=1, max_length=10)
    to: str = Field(min_length=1, max_length=255)
    values: dict[str, str] | None = None
    # The column belongs to the TARGET: it is written only for a record that
    # says the field was changed at the source of the records (its
    # ``changed_fields``), and when a row is created. Without it the column
    # is the records' to own, and is written whenever it differs – which
    # would undo every edit made in the target itself.
    only_changed: bool = False

    @field_validator("source", mode="before")
    @classmethod
    def _one_or_many(cls, v):
        return [v] if isinstance(v, str) else v


class CreateConfig(BaseModel):
    """Rows are created for records the target has no row for."""

    model_config = ConfigDict(extra="forbid")

    # The target column that holds the row's name. A record whose name already
    # stands on a row takes that row instead of getting a second one.
    match: str = Field(min_length=1, max_length=255)
    # Columns set on a row when it is created, and never after.
    defaults: dict[str, str] = Field(default_factory=dict, max_length=50)


class WriteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: uuid.UUID
    mode: Literal["preview", "write"] = "preview"
    key_field: str = Field(default="source_item_id", min_length=1, max_length=255)
    label_field: str = Field(default="name", max_length=255)
    fields: list[FieldMap] = Field(min_length=1, max_length=100)
    # Absent: existing rows are updated and nothing is ever created.
    create: CreateConfig | None = None

    @field_validator("fields")
    @classmethod
    def _one_source_per_column(cls, v: list[FieldMap]) -> list[FieldMap]:
        targets = [f.to for f in v]
        double = sorted({t for t in targets if targets.count(t) > 1})
        if double:
            raise ValueError(f"kolumnen skrivs av flera rader: {', '.join(double)}")
        return v


def parse(flow_definition: dict | None) -> WriteConfig | None:
    """The flow's write block, or None when it has none."""
    block = (flow_definition or {}).get("write")
    if block is None:
        return None
    try:
        return WriteConfig.model_validate(block)
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors())
        raise OgiltigAterskrivning(f"Flödets återskrivning (write) är felaktig – {problems}") from None


_MISSING = object()


def _field(record: dict, name: str):
    if name in record:
        return record[name]
    value: object = record
    for part in name.split("."):
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


def _as_text(value, values: dict[str, str] | None):
    if value is None or value is _MISSING:
        text = ""
    elif isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    if values and text in values:
        return values[text]
    return value if isinstance(value, (bool, int, float)) and not values else text


def build_rows(records: list[dict], config: WriteConfig) -> tuple[list[dict], list[str]]:
    """The rows to hand the target, and warnings about fields no record has."""
    warnings: list[str] = []
    usable: list[FieldMap] = []
    for fm in config.fields:
        # Several fields feeding one column: it is enough that one of them
        # exists (a kind of relation nobody has drawn yet has no field).
        known = [s for s in fm.source if any(_field(r, s) is not _MISSING for r in records)]
        if known:
            usable.append(fm)
        else:
            warnings.append(
                f"Fältet {', '.join(repr(s) for s in fm.source)} finns inte i någon post – kolumnen {fm.to!r} lämnas orörd"
            )

    rows = []
    for record in records:
        fields: dict = {}
        key = _field(record, config.key_field)
        is_new = key in (None, _MISSING, "")
        changed = record.get("changed_fields") or []
        for fm in usable:
            if fm.only_changed and not is_new and not any(s in changed for s in fm.source):
                continue  # the target's own value stands
            if len(fm.source) == 1:
                fields[fm.to] = _as_text(_field(record, fm.source[0]), fm.values)
            else:
                parts = [str(_as_text(_field(record, s), fm.values)) for s in fm.source]
                fields[fm.to] = "\n".join(p for p in parts if p.strip())
        label = _field(record, config.label_field) if config.label_field else _MISSING
        rows.append({
            "record_id": str(record.get("external_id") or ""),
            "key": "" if key in (None, _MISSING) else str(key),
            "label": None if label in (None, _MISSING) else str(label),
            "fields": fields,
        })
    return rows, warnings


async def target_connection(db: AsyncSession, config: WriteConfig) -> ConnectionORM:
    """The connection written to (OgiltigAterskrivning when it cannot be one)."""
    connection = (
        await db.execute(select(ConnectionORM).where(ConnectionORM.id == config.connection_id))
    ).scalar_one_or_none()
    if connection is None:
        raise OgiltigAterskrivning("Kopplingen som återskrivningen pekar på (write.connection_id) finns inte")
    if not get_connector_class(connection.connector_type).supports_write:
        raise OgiltigAterskrivning(
            f"Kopplingen {connection.name!r} ({connection.connector_type}) kan inte ta emot återskrivning"
        )
    return connection


async def run(db: AsyncSession, config: WriteConfig, records: list[dict], source=None) -> dict:
    """Write the records to the target (or, in preview, say what would change).

    ``source`` is the connector the records came from; when rows are created
    it is told which row each record got, so the next run finds them."""
    connection = await target_connection(db, config)
    credentials = decrypt_credentials(connection.credentials_encrypted) if connection.credentials_encrypted else {}
    connector = get_connector_class(connection.connector_type)(
        connection_config=connection.config, credentials=credentials,
    )
    rows, warnings = build_rows(records, config)
    dry_run = config.mode != "write"
    log.info("write.start", target=str(connection.id), rows=len(rows), dry_run=dry_run)
    if config.create is not None:
        if config.create.match not in {fm.to for fm in config.fields}:
            raise OgiltigAterskrivning(
                f"Kolumnen som bär radens namn (write.create.match = {config.create.match!r}) ska vara en av de kolumner som skrivs"
            )
        outcome = await connector.write(rows, dry_run=dry_run, create=config.create.model_dump())
    else:
        outcome = await connector.write(rows, dry_run=dry_run)
    missing, failed = outcome.get("missing") or [], outcome.get("failed") or []
    created, linked = outcome.get("created") or [], outcome.get("linked") or []
    # The source has to know which row a record got, or the next run would
    # create the row again and the next read would bring it back as a stranger.
    link_errors: list[str] = []
    to_link = [x for x in [*created, *linked] if x.get("key")]
    if to_link and not dry_run:
        if source is not None and getattr(source, "supports_link", False):
            try:
                link_errors = await source.link(to_link)
            except Exception as e:  # the rows exist: say so rather than fail silently
                link_errors = [f"Källan kunde inte knyta posterna till sina rader: {e}"]
        else:
            link_errors = ["Källan kan inte knyta poster till rader – de skapade raderna är inte knutna"]
    failed = [*failed, *({"key": "", "label": None, "error": e} for e in link_errors)]
    return {
        "mode": config.mode,
        "target_connection_id": str(connection.id),
        "target": connection.name,
        "rows": len(rows),
        "updated": outcome.get("updated", 0),
        "unchanged": outcome.get("unchanged", 0),
        "without_key": outcome.get("without_key", 0),
        "missing_count": len(missing),
        "missing": missing[:_MAX_LISTED],
        "failed_count": len(failed),
        "failed": failed[:_MAX_LISTED],
        "created_count": len(created),
        "created": created[:_MAX_LISTED],
        "linked_count": len(linked),
        "linked": linked[:_MAX_LISTED],
        "changes": outcome.get("changes") or [],
        "warnings": [*warnings, *(outcome.get("warnings") or [])],
    }
