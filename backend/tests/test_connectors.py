"""Tests for connector registry and mock connectors."""
import pytest
from app.connectors.registry import get_connector_class, list_connector_types
from app.connectors.base import BaseConnector


class TestConnectorRegistry:
    def test_registered_types(self):
        types = list_connector_types()
        assert "generic_rest" in types
        assert "sharepoint" in types
        assert "2c8" in types
        assert "csv" in types

    def test_get_connector_class(self):
        cls = get_connector_class("generic_rest")
        assert issubclass(cls, BaseConnector)

    def test_unknown_connector_raises(self):
        with pytest.raises((KeyError, ValueError)):
            get_connector_class("nonexistent_connector")


class TestGenericRestConnector:
    def test_instantiation(self):
        cls = get_connector_class("generic_rest")
        connector = cls(
            connection_config={"url": "https://example.com/api", "method": "GET"},
            credentials={},
        )
        assert connector is not None

    @pytest.mark.asyncio
    async def test_test_connection_no_url(self):
        cls = get_connector_class("generic_rest")
        connector = cls(connection_config={}, credentials={})
        result = await connector.test_connection()
        assert result is False or (isinstance(result, dict) and result.get("success") is False)


class TestSharePointConnector:
    @pytest.mark.asyncio
    async def test_mock_mode_fetch(self):
        cls = get_connector_class("sharepoint")
        connector = cls(
            connection_config={"mode": "mock"},
            credentials={},
        )
        records = await connector.fetch()
        assert isinstance(records, list)
        assert len(records) > 0
        # Mock records should have name fields
        assert any("name" in r or "Name" in r for r in records)

    def test_column_record_keys_match_cleaned_field_names(self):
        connector = get_connector_class("sharepoint")(connection_config={}, credentials={})
        keys = connector._column_record_keys([
            {"name": "Title", "displayName": "Rubrik"},
            {"name": "Komponentversion", "displayName": "Komponentversion"},
            {"name": "Milj_x00f6_", "displayName": "Miljö"},
            {"name": "Systemagare", "displayName": "Systemägare", "personOrGroup": {}},
            {"name": "Leverantor", "displayName": "Leverantör", "lookup": {"listId": "x"}},
            {"name": "ContentType", "displayName": "Content Type"},
            {"name": "Attachments", "displayName": "Attachments"},
            {"name": "Applikation", "displayName": "Applikation"},
        ])
        assert keys == ["Title", "Komponentversion", "Miljö", "Systemägare", "Leverantör"]


class TestTwoCEightConnector:
    @pytest.mark.asyncio
    async def test_mock_mode_fetch(self):
        cls = get_connector_class("2c8")
        connector = cls(
            connection_config={"mode": "mock"},
            credentials={},
        )
        records = await connector.fetch()
        assert isinstance(records, list)
        assert len(records) > 0

    async def test_current_workflow_state_is_never_promoted(self):
        # A model mid-revision keeps workflow_state APPROVED (an earlier version
        # is still the published one) but reports its real state alongside.
        cls = get_connector_class("2c8")
        connector = cls(connection_config={"mode": "mock"}, credentials={})
        models = [
            {"uuid": "a", "prefix": "1", "titles": {"sv": {"title": "Godkänd"}},
             "modelType": "PROCESS_MODEL", "workflowState": "APPROVED"},
            {"uuid": "b", "prefix": "2", "titles": {"sv": {"title": "Revideras"}},
             "modelType": "PROCESS_MODEL", "workflowState": "UNDER_REVISION"},
        ]

        async def fake_paginated(client, path, **kwargs):
            return models

        async def fake_has_approved(client, repo_id, uuid):
            return True

        connector._get_paginated = fake_paginated
        connector._has_approved_version = fake_has_approved
        records = {r["external_id"]: r for r in await connector._fetch_models(None, "repo")}

        assert records["a"]["current_workflow_state"] == "APPROVED"
        assert records["b"]["workflow_state"] == "APPROVED"
        assert records["b"]["current_workflow_state"] == "UNDER_REVISION"


class TestSharePointRubrikbyte:
    """En kolumn som bytt rubrik i SharePoint behåller sitt interna namn."""

    KOLUMNER = [
        {"name": "Title", "displayName": "Title", "text": {}},
        # Rubriken har bytts; det interna namnet är det gamla.
        {"name": "Teknisksystemf_x00f6_rvaltare", "displayName": "Teknisk applikationsförvaltare",
         "personOrGroup": {}},
        {"name": "Arbetsgruppsystemf_x00f6_rvaltni", "displayName": "Arbetsgrupp applikationsförvaltning",
         "lookup": {"listId": "grupper", "columnName": "Title"}},
        {"name": "Leverant_x00f6_r", "displayName": "Leverantör", "lookup": {"listId": "lev", "columnName": "Title"}},
    ]
    RADER = [
        {"id": "1", "fields": {"Title": "Momentum", "Teknisksystemf_x00f6_rvaltareLookupId": "7",
                               "Arbetsgruppsystemf_x00f6_rvaltniLookupId": "1", "Leverant_x00f6_rLookupId": "3"}},
        {"id": "2", "fields": {"Title": "Agresso"}},
    ]
    LISTOR = {
        "User%20Information%20List": {"7": "Anna Andersson", "1": "Fel lista"},
        "User Information List": {"7": "Anna Andersson", "1": "Fel lista"},
        "grupper": {"1": "Ekonomisystem"},
        "lev": {"3": "Aareon"},
    }

    async def test_värdet_hamnar_under_den_nya_rubriken(self, monkeypatch):
        import httpx

        from app.connectors import sharepoint as sp

        def graph(request: httpx.Request) -> httpx.Response:
            väg = request.url.path
            if "oauth2" in väg:
                return httpx.Response(200, json={"access_token": "t"})
            if väg.endswith("/columns"):
                return httpx.Response(200, json={"value": self.KOLUMNER})
            if väg.endswith("/lists/l/items"):
                return httpx.Response(200, json={"value": self.RADER})
            for lista, rader in self.LISTOR.items():
                if väg.endswith(f"/lists/{lista}/items"):
                    return httpx.Response(200, json={"value": [
                        {"id": i, "fields": {"Title": namn}} for i, namn in rader.items()]})
            return httpx.Response(404)

        riktig = httpx.AsyncClient
        monkeypatch.setattr(sp.httpx, "AsyncClient", lambda **k: riktig(transport=httpx.MockTransport(graph)))
        poster = await sp.SharePointConnector(
            {"mode": "api", "site_id": "s", "list_id": "l"},
            {"tenant_id": "t", "client_id": "c", "client_secret": "h"},
        ).fetch()

        momentum, agresso = poster
        assert momentum["Teknisk applikationsförvaltare"] == "Anna Andersson"
        # Uppslaget löses mot sin egen lista, inte mot användarlistan.
        assert momentum["Arbetsgrupp applikationsförvaltning"] == "Ekonomisystem"
        assert momentum["Leverantör"] == "Aareon"
        # Inga rester under det interna namnet.
        assert not [k for k in momentum if k.lower().startswith(("teknisksystem", "arbetsgruppsystem"))]
        assert agresso["Teknisk applikationsförvaltare"] is None
