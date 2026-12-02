"""Abstract base connector — all connectors implement this interface."""
from __future__ import annotations

from abc import ABC, abstractmethod


class BaseConnector(ABC):
    connector_type: str = ""
    # True for a connector that can also be the TARGET of a flow's write-back
    # (services/aterskrivning.py). Most connectors only read.
    supports_write: bool = False
    # True for a SOURCE that can be told which row in the target a record got
    # (``link``), so that the next run finds the row instead of creating it again.
    supports_link: bool = False

    def __init__(self, connection_config: dict, credentials: dict | None = None):
        self.config = connection_config
        self.credentials = credentials or {}

    @abstractmethod
    async def fetch(self, params: dict | None = None) -> list[dict]:
        """Fetch raw records from the external system."""

    @abstractmethod
    async def test_connection(self) -> bool:
        """Verify connectivity and credentials."""

    async def write(self, rows: list[dict], *, dry_run: bool = True, create: dict | None = None) -> dict:
        """Update existing rows in the external system – never delete one.

        ``rows`` is ``[{"key": <the row's id there>, "fields": {<column>: <value>}}]``.
        With ``dry_run`` nothing is written; the result says what would change.
        Returns ``{"updated", "unchanged", "missing", "failed", "changes", "warnings"}``.

        A row is only created when the flow asks for it: ``create`` is then
        ``{"match": <the column holding the row's name>, "defaults": {<column>:
        <value>}}``, and a row without ``key`` is created with its fields and
        the defaults – unless a row of that name is already there, which is
        taken instead. The result then also carries ``created`` and ``linked``:
        ``[{"record_id", "key", "label"}]``, for the source to remember.
        """
        raise NotImplementedError(f"Kopplingen {self.connector_type!r} kan inte ta emot återskrivning")

    @classmethod
    def config_schema(cls) -> dict:
        """Return JSON Schema describing required config fields."""
        return {}

    async def link(self, links: list[dict]) -> list[str]:
        """Remember, in the source, the target rows its records were written to.

        ``links`` is ``[{"record_id": <the record's external_id>, "key": <the
        row's id in the target>, "label"}]``. Returns one text per link that
        could not be stored.
        """
        raise NotImplementedError(f"Kopplingen {self.connector_type!r} kan inte knyta poster till rader")
