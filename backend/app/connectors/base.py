"""Abstract base connector — all connectors implement this interface."""
from __future__ import annotations

from abc import ABC, abstractmethod


class BaseConnector(ABC):
    connector_type: str = ""
    # True for a connector that can also be the TARGET of a flow's write-back
    # (services/aterskrivning.py). Most connectors only read.
    supports_write: bool = False

    def __init__(self, connection_config: dict, credentials: dict | None = None):
        self.config = connection_config
        self.credentials = credentials or {}

    @abstractmethod
    async def fetch(self, params: dict | None = None) -> list[dict]:
        """Fetch raw records from the external system."""

    @abstractmethod
    async def test_connection(self) -> bool:
        """Verify connectivity and credentials."""

    async def write(self, rows: list[dict], *, dry_run: bool = True) -> dict:
        """Update existing rows in the external system – never create or delete.

        ``rows`` is ``[{"key": <the row's id there>, "fields": {<column>: <value>}}]``.
        With ``dry_run`` nothing is written; the result says what would change.
        Returns ``{"updated", "unchanged", "missing", "failed", "changes", "warnings"}``.
        """
        raise NotImplementedError(f"Kopplingen {self.connector_type!r} kan inte ta emot återskrivning")

    @classmethod
    def config_schema(cls) -> dict:
        """Return JSON Schema describing required config fields."""
        return {}
