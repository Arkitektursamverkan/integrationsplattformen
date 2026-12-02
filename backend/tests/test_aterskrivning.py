"""Återskrivning: portalens objekt läses med sina relationer och skrivs till
kolumner på befintliga rader i en SharePoint-lista."""
from __future__ import annotations

import json
import uuid

import httpx
import pytest

from app.connectors import arkitekturportalen as ap
from app.connectors import sharepoint as sp
from app.connectors.registry import get_connector_class, list_connector_types
from app.models.connection import ConnectionORM
from app.models.flow import FlowORM
from app.services import aterskrivning, flow_service
from app.services.crypto_service import encrypt_credentials

from tests.test_sakerhet_2 import ADMIN, client, sessions  # noqa: F401 (fixturer)

FLÖDE = "0b46e50d-f8f0-4950-92ff-d71728ffeec7"


def _nod(id, typ, namn, **extra):
    return {"id": id, "type": typ, "name": namn, "description": None, "external_source": "NONE",
            "external_id": None, "is_critical": False, "attributes": {}, **extra}


def _koppling(källa, typ, mål, **attribut):
    return {"id": str(uuid.uuid4()), "source_id": källa, "target_id": mål, "type": typ, "attributes": attribut}


NODER = [
    _nod("a1", "Application", "Momentum", external_source="SHAREPOINT", external_id=f"{FLÖDE}:112",
         is_critical=True, attributes={"status": "Aktivt"}),
    _nod("a2", "Application", "Agresso", external_source="SHAREPOINT", external_id=f"{FLÖDE}:7"),
    _nod("a3", "Application", "Egen app"),
    _nod("p1", "Process", "2.1  Hyra ut"),
    _nod("p2", "Process", "1.4  Avisera"),
    _nod("s1", "Server", "SRV01"),
    _nod("t1", "TechnologyComponent", "SQL Server"),
]
KOPPLINGAR = [
    _koppling("a1", "SUPPORTS", "p1"),
    _koppling("a1", "SUPPORTS", "p2"),
    _koppling("a1", "RUNS_ON", "s1"),
    _koppling("a1", "RUNS_ON", "t1"),
    _koppling("a1", "INTEGRATES_WITH", "a2", direction="SOURCE_TO_TARGET"),
    _koppling("a3", "INTEGRATES_WITH", "a1", direction="BIDIRECTIONAL"),
    _koppling("a2", "INTEGRATES_WITH", "a3", direction="TARGET_TO_SOURCE"),
    _koppling("a1", "SUPPORTS", "borta"),  # andra änden arkiverad: finns inte bland noderna
]


# ── Kopplingen Arkitekturportalen ────────────────────────────────────────────

class TestPortalensPoster:
    def test_registrerad(self):
        assert "arkitekturportalen" in list_connector_types()
        assert get_connector_class("arkitekturportalen") is ap.ArkitekturportalenConnector
        assert ap.ArkitekturportalenConnector.supports_write is False

    def test_relationer_blir_namn_per_rad(self):
        poster = {p["name"]: p for p in ap.build_records(NODER, KOPPLINGAR, node_type="Application")}
        m = poster["Momentum"]
        assert m["SUPPORTS:out:Process"] == "1.4  Avisera\n2.1  Hyra ut"
        assert m["RUNS_ON:out:Server"] == "SRV01"
        assert m["RUNS_ON:out:TechnologyComponent"] == "SQL Server"
        assert m["is_critical"] is True
        assert m["attributes"] == {"status": "Aktivt"}

    def test_integrationer_med_riktning_sedd_från_objektet(self):
        poster = {p["name"]: p for p in ap.build_records(NODER, KOPPLINGAR, node_type="Application")}
        assert poster["Momentum"]["INTEGRATES_WITH"] == "→ Agresso\n↔ Egen app"
        # a2 är källa i en koppling där informationen går mål → källa.
        assert poster["Agresso"]["INTEGRATES_WITH"] == "← Egen app\n← Momentum"
        assert poster["Egen app"]["INTEGRATES_WITH"] == "→ Agresso\n↔ Momentum"

    def test_alla_poster_har_alla_relationsfält(self):
        poster = ap.build_records(NODER, KOPPLINGAR, node_type="Application")
        nycklar = {frozenset(p) for p in poster}
        assert len(nycklar) == 1
        assert {p["name"]: p["SUPPORTS:out:Process"] for p in poster}["Agresso"] == ""

    def test_bara_objekt_från_ett_flöde_och_radens_id(self):
        poster = ap.build_records(NODER, KOPPLINGAR, node_type="Application", source_flow_id=FLÖDE,
                                  public_url="https://portal.example.org")
        assert [(p["name"], p["source_item_id"]) for p in poster] == [("Agresso", "7"), ("Momentum", "112")]
        assert poster[1]["url"] == "https://portal.example.org/systems?id=a1"

    def test_inkommande_relationer(self):
        poster = ap.build_records(NODER, KOPPLINGAR, node_type="Server")
        assert poster[0]["RUNS_ON:in:Application"] == "Momentum"


class _Svar:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


class _Portal:
    """Står för natverk.klient: svarar på /nodes och /edges och minns anropen."""

    def __init__(self, status=200):
        self.anrop, self.status = [], status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        self.anrop.append((url, headers, params))
        if self.status != 200:
            return _Svar({}, self.status)
        return _Svar(NODER if url.endswith("/nodes") else KOPPLINGAR)


class TestPortalenHämtas:
    async def test_hämtar_med_nyckel_och_bara_get(self, monkeypatch):
        portal = _Portal()
        monkeypatch.setattr(ap.natverk, "klient", lambda **kw: portal)
        k = ap.ArkitekturportalenConnector(
            {"base_url": "https://portal.example.org/api/v1/", "node_type": "Application"}, {"api_key": "hemlig"},
        )
        poster = await k.fetch()
        assert len(poster) == 3
        assert poster[0]["url"].startswith("https://portal.example.org/systems?id=")
        assert [a[0] for a in portal.anrop] == [
            "https://portal.example.org/api/v1/nodes", "https://portal.example.org/api/v1/edges",
        ]
        assert all(a[1] == {"X-API-Key": "hemlig"} for a in portal.anrop)

    async def test_fel_nyckel_sägs_rakt_ut(self, monkeypatch):
        monkeypatch.setattr(ap.natverk, "klient", lambda **kw: _Portal(status=401))
        k = ap.ArkitekturportalenConnector({"base_url": "https://p/api/v1", "node_type": "Application"}, {})
        with pytest.raises(ap.PortalFel, match="API-nyckeln"):
            await k.fetch()

    async def test_okänd_objekttyp(self):
        k = ap.ArkitekturportalenConnector({"base_url": "https://p/api/v1", "node_type": "Bil"}, {})
        with pytest.raises(ap.PortalFel, match="Objekttypen"):
            await k.fetch()


# ── Flödets write-block ──────────────────────────────────────────────────────

MÅL = str(uuid.uuid4())
BLOCK = {
    "connection_id": MÅL,
    "fields": [
        {"from": "is_critical", "to": "Kritisk", "values": {"true": "Ja", "false": "Nej"}},
        {"from": ["RUNS_ON:out:Server", "RUNS_ON:out:TechnologyComponent"], "to": "Kors_pa"},
        {"from": "attributes.status", "to": "Status2"},
    ],
}


class TestBlocket:
    def test_utan_block(self):
        assert aterskrivning.parse(None) is None
        assert aterskrivning.parse({"annat": 1}) is None

    def test_förval_är_förhandsvisning(self):
        c = aterskrivning.parse({"write": BLOCK})
        assert c.mode == "preview" and c.key_field == "source_item_id"

    @pytest.mark.parametrize("fel", [
        {"fields": BLOCK["fields"]},                                             # ingen målkoppling
        {**BLOCK, "mode": "skriv"},                                             # okänt läge
        {**BLOCK, "fields": []},                                                # inga fält
        {**BLOCK, "okänt": 1},                                                  # felstavad nyckel
        {**BLOCK, "fields": [{"from": "a", "to": "X"}, {"from": "b", "to": "X"}]},  # samma kolumn två gånger
    ])
    def test_felaktigt_block_avvisas(self, fel):
        with pytest.raises(aterskrivning.OgiltigAterskrivning):
            aterskrivning.parse({"write": fel})

    def test_rader(self):
        poster = ap.build_records(NODER, KOPPLINGAR, node_type="Application", source_flow_id=FLÖDE)
        rader, varningar = aterskrivning.build_rows(poster, aterskrivning.parse({"write": BLOCK}))
        assert varningar == []
        assert rader[1] == {
            "record_id": "a1", "key": "112", "label": "Momentum",
            "fields": {"Kritisk": "Ja", "Kors_pa": "SRV01\nSQL Server", "Status2": "Aktivt"},
        }
        assert rader[0]["fields"] == {"Kritisk": "Nej", "Kors_pa": "", "Status2": ""}

    def test_ett_av_flera_fält_räcker(self):
        block = {**BLOCK, "fields": [{"from": ["RUNS_ON:out:Server", "RUNS_ON:out:ServerService"], "to": "Kors_pa"}]}
        rader, varningar = aterskrivning.build_rows(
            ap.build_records(NODER, KOPPLINGAR, node_type="Application"), aterskrivning.parse({"write": block}),
        )
        assert varningar == []
        assert {r["label"]: r["fields"]["Kors_pa"] for r in rader}["Momentum"] == "SRV01"

    def test_felstavat_fält_tömmer_inte_kolumnen(self):
        block = {**BLOCK, "fields": [{"from": "SUPORTS:out:Process", "to": "Processer"},
                                     {"from": "name", "to": "Namn"}]}
        rader, varningar = aterskrivning.build_rows(
            ap.build_records(NODER, KOPPLINGAR, node_type="Application"), aterskrivning.parse({"write": block}),
        )
        assert len(varningar) == 1 and "SUPORTS:out:Process" in varningar[0] and "lämnas orörd" in varningar[0]
        assert all(set(r["fields"]) == {"Namn"} for r in rader)


# ── Skrivning till SharePoint ────────────────────────────────────────────────

KOLUMNER = [
    {"name": "Title", "displayName": "Title", "text": {}},
    {"name": "Kritisk", "displayName": "Kritisk", "choice": {"choices": ["Ja", "Nej"]}},
    {"name": "Processer", "displayName": "Stödjer processer", "text": {"allowMultipleLines": True}},
    {"name": "Kort", "displayName": "Kort text", "text": {"allowMultipleLines": False}},
    {"name": "Lank", "displayName": "EA-portalen"},  # hyperlänk: ingen typ som Graph skriver
    {"name": "Skapad", "displayName": "Skapad", "text": {}, "readOnly": True},
]


class _Graph:
    """Microsoft Graph i miniatyr: kolumner, rader och PATCH av fält."""

    def __init__(self, rader: dict[str, dict], strypning: int = 0, nekar_skrivning: bool = False):
        self.rader, self.patchar, self.strypning, self.nekar = rader, [], strypning, nekar_skrivning

    def __call__(self, request: httpx.Request) -> httpx.Response:
        väg = request.url.path
        if "oauth2" in väg:
            return httpx.Response(200, json={"access_token": "t"})
        if väg.endswith("/columns"):
            return httpx.Response(200, json={"value": KOLUMNER})
        if väg.endswith("/items"):
            return httpx.Response(200, json={"value": [{"id": i, "fields": f} for i, f in self.rader.items()]})
        if request.method == "PATCH":
            if self.nekar:
                return httpx.Response(403, json={"error": {"message": "Access denied"}})
            if self.strypning:
                self.strypning -= 1
                return httpx.Response(429, headers={"Retry-After": "0"})
            rad = väg.split("/")[-2]
            fält = json.loads(request.content)
            self.patchar.append((rad, fält))
            self.rader[rad].update(fält)
            return httpx.Response(200, json=fält)
        return httpx.Response(404)


@pytest.fixture
def graph(monkeypatch):
    def sätt(rader, **kw):
        g = _Graph(rader, **kw)
        riktig = httpx.AsyncClient
        monkeypatch.setattr(sp.httpx, "AsyncClient", lambda **k: riktig(transport=httpx.MockTransport(g)))
        return g
    return sätt


def _sp():
    return sp.SharePointConnector(
        {"mode": "api", "site_id": "s", "list_id": "l"},
        {"tenant_id": "t", "client_id": "c", "client_secret": "h"},
    )


RADER = [
    {"key": "1", "label": "Momentum", "fields": {"Kritisk": "Ja", "Processer": "A\nB"}},
    {"key": "2", "label": "Agresso", "fields": {"Kritisk": "Nej", "Processer": ""}},
    {"key": "9", "label": "Borttagen", "fields": {"Kritisk": "Nej", "Processer": ""}},
    {"key": "", "label": "Egen app", "fields": {"Kritisk": "Nej", "Processer": ""}},
]


class TestSkrivning:
    def test_sharepoint_kan_ta_emot(self):
        assert sp.SharePointConnector.supports_write is True

    async def test_förhandsvisning_skriver_inget(self, graph):
        g = graph({"1": {"Kritisk": "Nej"}, "2": {"Kritisk": "Nej", "Processer": "Gammal"}})
        ut = await _sp().write(RADER, dry_run=True)
        assert g.patchar == []
        assert ut["updated"] == 2 and ut["unchanged"] == 0 and ut["without_key"] == 1
        assert ut["missing"] == [{"key": "9", "label": "Borttagen"}]
        assert ut["changes"][0] == {"key": "1", "label": "Momentum", "fields": {
            "Kritisk": {"from": "Nej", "to": "Ja"}, "Processer": {"from": "", "to": "A\nB"},
        }}

    async def test_skriver_bara_det_som_skiljer(self, graph):
        g = graph({"1": {"Kritisk": "Ja", "Processer": "A\r\nB"}, "2": {"Kritisk": "Nej", "Processer": "Gammal"}})
        ut = await _sp().write(RADER, dry_run=False)
        # Rad 1 står redan rätt (radbrytningarna jämförs lika); rad 2 töms på sin gamla text.
        assert g.patchar == [("2", {"Processer": None})]
        assert ut["updated"] == 1 and ut["unchanged"] == 1 and ut["failed"] == []

    async def test_andra_körningen_ändrar_inget(self, graph):
        g = graph({"1": {}, "2": {}})
        await _sp().write(RADER, dry_run=False)
        g.patchar.clear()
        ut = await _sp().write(RADER, dry_run=False)
        assert g.patchar == [] and ut["updated"] == 0 and ut["unchanged"] == 2

    async def test_kolumner_som_inte_går_att_skriva_hoppas_över(self, graph):
        g = graph({"1": {}})
        rader = [{"key": "1", "label": "M", "fields": {"Lank": "https://x", "Skapad": "nu", "Saknas": "x", "Kritisk": "Ja"}}]
        ut = await _sp().write(rader, dry_run=False)
        assert g.patchar == [("1", {"Kritisk": "Ja"})]
        assert len(ut["warnings"]) == 3
        assert any("EA-portalen" in v and "hyperlänk" in v for v in ut["warnings"])

    async def test_värde_utanför_valen_blir_ett_fel_på_raden(self, graph):
        g = graph({"1": {}, "2": {}})
        rader = [{"key": "1", "label": "M", "fields": {"Kritisk": "Kanske"}},
                 {"key": "2", "label": "A", "fields": {"Kritisk": "Ja", "Kort": "x" * 300}}]
        ut = await _sp().write(rader, dry_run=False)
        assert g.patchar == [] and ut["updated"] == 0
        assert [f["key"] for f in ut["failed"]] == ["1", "2"]
        assert "finns inte bland kolumnens val" in ut["failed"][0]["error"]
        assert "255" in ut["failed"][1]["error"]

    async def test_strypning_väntas_ut(self, graph):
        g = graph({"1": {}}, strypning=2)
        ut = await _sp().write(RADER[:1], dry_run=False)
        assert ut["updated"] == 1 and len(g.patchar) == 1

    async def test_utan_skrivrätt_sägs_vad_som_saknas(self, graph):
        graph({"1": {}}, nekar_skrivning=True)
        ut = await _sp().write(RADER[:1], dry_run=False)
        assert ut["updated"] == 0 and "Sites.Selected" in ut["failed"][0]["error"]

    async def test_mock_läget_tar_inte_emot(self):
        with pytest.raises(ValueError, match="läget api"):
            await sp.SharePointConnector({"mode": "mock"}, {}).write(RADER)


# ── Hela vägen: ett flöde som skriver tillbaka ───────────────────────────────

async def _skrivflöde(sessions, mode: str, måltyp: str = "sharepoint"):
    async with sessions() as s:
        källa = ConnectionORM(id=uuid.uuid4(), name="Portalen", connector_type="arkitekturportalen",
                              config={"base_url": "https://p/api/v1", "node_type": "Application",
                                      "source_flow_id": FLÖDE}, auth_type="api_key", status="active")
        mål = ConnectionORM(id=uuid.uuid4(), name="Systemlistan", connector_type=måltyp,
                            config={"mode": "api", "site_id": "s", "list_id": "l"}, auth_type="oauth2", status="active",
                            credentials_encrypted=encrypt_credentials(
                                {"tenant_id": "t", "client_id": "c", "client_secret": "h"}))
        s.add_all([källa, mål])
        await s.flush()
        flöde = FlowORM(id=uuid.uuid4(), name="Tillbaka", connection_id=källa.id, enabled=True, flow_definition={
            "write": {"connection_id": str(mål.id), "mode": mode, "fields": [
                {"from": "is_critical", "to": "Kritisk", "values": {"true": "Ja", "false": "Nej"}},
                {"from": "SUPPORTS:out:Process", "to": "Processer"},
            ]},
        })
        s.add(flöde)
        await s.commit()
        return flöde.id, mål.id


class TestFlödet:
    @pytest.fixture(autouse=True)
    def _portal(self, monkeypatch):
        monkeypatch.setattr(ap.natverk, "klient", lambda **kw: _Portal())

    async def test_förhandsvisning_sparas_på_körningen(self, sessions, graph):
        g = graph({"112": {}, "7": {"Kritisk": "Nej"}})
        flow_id, _ = await _skrivflöde(sessions, "preview")
        async with sessions() as s:
            körning = await flow_service.execute_flow(s, flow_id)
        assert körning.status == "success" and körning.records_processed == 2
        w = körning.details["write"]
        assert g.patchar == []
        assert (w["mode"], w["target"], w["rows"], w["updated"], w["unchanged"]) == ("preview", "Systemlistan", 2, 1, 1)
        assert w["changes"][0]["label"] == "Momentum"

    async def test_skarp_körning_skriver(self, sessions, graph):
        g = graph({"112": {}, "7": {"Kritisk": "Nej"}})
        flow_id, _ = await _skrivflöde(sessions, "write")
        async with sessions() as s:
            körning = await flow_service.execute_flow(s, flow_id)
        assert körning.status == "success"
        assert g.patchar == [("112", {"Kritisk": "Ja", "Processer": "1.4  Avisera\n2.1  Hyra ut"})]

    async def test_rader_som_inte_gick_att_skriva_ger_fel(self, sessions, graph):
        graph({"112": {}, "7": {"Kritisk": "Nej"}}, nekar_skrivning=True)
        flow_id, _ = await _skrivflöde(sessions, "write")
        async with sessions() as s:
            körning = await flow_service.execute_flow(s, flow_id)
        assert körning.status == "error" and "1 rader gick inte att skriva" in körning.error_message
        assert körning.records_processed == 2  # posterna är sparade ändå

    async def test_api_avvisar_mål_som_inte_kan_ta_emot(self, client, sessions):
        flow_id, mål_id = await _skrivflöde(sessions, "preview", måltyp="csv")
        block = {"write": {"connection_id": str(mål_id), "fields": [{"from": "name", "to": "Title"}]}}
        r = await client.put(f"/api/v1/flows/{flow_id}", json={"flow_definition": block}, headers=ADMIN)
        assert r.status_code == 422 and "kan inte ta emot återskrivning" in r.json()["detail"]
        block["write"]["connection_id"] = str(uuid.uuid4())
        r = await client.put(f"/api/v1/flows/{flow_id}", json={"flow_definition": block}, headers=ADMIN)
        assert r.status_code == 422 and "finns inte" in r.json()["detail"]

    async def test_api_sparar_giltigt_block(self, client, sessions):
        flow_id, mål_id = await _skrivflöde(sessions, "preview")
        block = {"write": {"connection_id": str(mål_id), "mode": "write", "fields": [{"from": "name", "to": "Title"}]}}
        r = await client.put(f"/api/v1/flows/{flow_id}", json={"flow_definition": block}, headers=ADMIN)
        assert r.status_code == 200 and r.json()["flow_definition"]["write"]["mode"] == "write"


# ── Uppslags- och personkolumner ─────────────────────────────────────────────

REFERENSKOLUMNER = [
    {"name": "Title", "displayName": "Title", "text": {}},
    {"name": "System_x00e4_gare", "displayName": "Applikationsägare", "personOrGroup": {"chooseFromType": "peopleOnly"}},
    {"name": "Avdelning", "displayName": "Avdelning/enhet", "lookup": {"listId": "avd", "columnName": "Title"}},
    {"name": "Grupper", "displayName": "Handläggare", "lookup": {"listId": "avd", "columnName": "Title",
                                                                 "allowMultipleValues": True}},
]
ANVÄNDARE = {"7": {"Title": "Anna Andersson", "EMail": "anna@example.org"},
             "8": {"Title": "Bo Berg", "EMail": "bo@example.org"},
             "9": {"Title": "Bo Berg", "EMail": "bo.berg@example.org"}}
AVDELNINGAR = {"1": {"Title": "Ekonomi"}, "2": {"Title": "IT"}}


class _GraphMedReferenser(_Graph):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        väg = request.url.path
        for lista, rader in (("User%20Information%20List", ANVÄNDARE), ("User Information List", ANVÄNDARE),
                             ("avd", AVDELNINGAR)):
            if väg.endswith(f"/lists/{lista}/items"):
                return httpx.Response(200, json={"value": [{"id": i, "fields": f} for i, f in rader.items()]})
        if väg.endswith("/columns"):
            return httpx.Response(200, json={"value": REFERENSKOLUMNER})
        return super().__call__(request)


@pytest.fixture
def referenser(monkeypatch):
    def sätt(rader):
        g = _GraphMedReferenser(rader)
        riktig = httpx.AsyncClient
        monkeypatch.setattr(sp.httpx, "AsyncClient", lambda **k: riktig(transport=httpx.MockTransport(g)))
        return g
    return sätt


def _rad(nyckel="1", **fält):
    return [{"key": nyckel, "label": "Momentum", "fields": fält}]


class TestSkrivningAvReferenser:
    async def test_person_och_uppslag_skrivs_som_id(self, referenser):
        g = referenser({"1": {"System_x00e4_gareLookupId": "8", "AvdelningLookupId": "1"}})
        ut = await _sp().write(_rad(System_x00e4_gare="Anna Andersson", Avdelning="it"), dry_run=False)
        assert g.patchar == [("1", {"System_x00e4_gareLookupId": 7, "AvdelningLookupId": 2})]
        assert ut["updated"] == 1 and ut["failed"] == []
        # Ändringen redovisas med namn, inte id.
        assert ut["changes"][0]["fields"] == {
            "System_x00e4_gare": {"from": "Bo Berg", "to": "Anna Andersson"},
            "Avdelning": {"from": "Ekonomi", "to": "it"},
        }

    async def test_samma_person_och_avdelning_ändrar_inget(self, referenser):
        g = referenser({"1": {"System_x00e4_gareLookupId": "7", "AvdelningLookupId": 2}})
        ut = await _sp().write(_rad(System_x00e4_gare="Anna Andersson", Avdelning="IT"), dry_run=False)
        assert g.patchar == [] and ut["unchanged"] == 1

    async def test_e_postadressen_går_lika_bra_som_namnet(self, referenser):
        g = referenser({"1": {}})
        await _sp().write(_rad(System_x00e4_gare="anna@example.org"), dry_run=False)
        assert g.patchar == [("1", {"System_x00e4_gareLookupId": 7})]

    async def test_tomt_värde_tömmer_kolumnen(self, referenser):
        g = referenser({"1": {"System_x00e4_gareLookupId": "7"}})
        await _sp().write(_rad(System_x00e4_gare=""), dry_run=False)
        assert g.patchar == [("1", {"System_x00e4_gareLookupId": None})]

    async def test_okänd_person_skrivs_inte_och_redovisas(self, referenser):
        g = referenser({"1": {"System_x00e4_gareLookupId": "7", "AvdelningLookupId": "1"}})
        ut = await _sp().write(_rad(System_x00e4_gare="Cecilia Okänd", Avdelning="IT"), dry_run=False)
        # Hela raden lämnas orörd – inte en halv ändring.
        assert g.patchar == [] and ut["updated"] == 0
        assert "Cecilia Okänd" in ut["failed"][0]["error"] and "Applikationsägare" in ut["failed"][0]["error"]

    async def test_två_med_samma_namn_gissas_inte(self, referenser):
        g = referenser({"1": {"System_x00e4_gareLookupId": "7"}})
        ut = await _sp().write(_rad(System_x00e4_gare="Bo Berg"), dry_run=False)
        assert g.patchar == [] and "flera" in ut["failed"][0]["error"]

    async def test_den_som_redan_står_där_behålls_bland_namnar(self, referenser):
        g = referenser({"1": {"System_x00e4_gareLookupId": "9"}})
        ut = await _sp().write(_rad(System_x00e4_gare="Bo Berg"), dry_run=False)
        assert g.patchar == [] and ut["unchanged"] == 1

    async def test_kolumn_med_flera_värden_hoppas_över(self, referenser):
        g = referenser({"1": {}})
        ut = await _sp().write(_rad(Grupper="IT"), dry_run=False)
        assert g.patchar == [] and any("flera värden" in v for v in ut["warnings"])


# ── Rader skapas för det som saknar rad ──────────────────────────────────────

class _GraphSomSkapar(_Graph):
    """… och som tar emot nya rader (POST /items)."""

    def __init__(self, rader):
        super().__init__(rader)
        self.skapade: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/items"):
            fält = json.loads(request.content)["fields"]
            nytt = str(100 + len(self.skapade))
            self.skapade.append(fält)
            self.rader[nytt] = dict(fält)
            return httpx.Response(201, json={"id": nytt, "fields": fält})
        return super().__call__(request)


@pytest.fixture
def skapande(monkeypatch):
    def sätt(rader):
        g = _GraphSomSkapar(rader)
        riktig = httpx.AsyncClient
        monkeypatch.setattr(sp.httpx, "AsyncClient", lambda **k: riktig(transport=httpx.MockTransport(g)))
        return g
    return sätt


SKAPA = {"match": "Title", "defaults": {"Kritisk": "Nej", "Kort": "Från portalen"}}


def _ny(namn, post="n1", **fält):
    return {"record_id": post, "key": "", "label": namn, "fields": {"Title": namn, **fält}}


class TestSkapaRader:
    async def test_utan_create_skapas_ingenting(self, skapande):
        g = skapande({"1": {"Title": "Momentum"}})
        ut = await _sp().write([_ny("Girot")], dry_run=False)
        assert g.skapade == [] and ut["without_key"] == 1 and ut["created"] == []

    async def test_post_utan_rad_får_en_rad_med_fält_och_förval(self, skapande):
        g = skapande({"1": {"Title": "Momentum"}})
        ut = await _sp().write([_ny("Girot", Kritisk="Ja")], dry_run=False, create=SKAPA)
        # Postens eget värde går före förvalet.
        assert g.skapade == [{"Title": "Girot", "Kritisk": "Ja", "Kort": "Från portalen"}]
        assert ut["created"] == [{"record_id": "n1", "key": "100", "label": "Girot"}]
        assert ut["failed"] == []

    async def test_förhandsvisningen_skapar_inget_men_säger_vad(self, skapande):
        g = skapande({})
        ut = await _sp().write([_ny("Girot")], dry_run=True, create=SKAPA)
        assert g.skapade == [] and ut["created"] == [{"record_id": "n1", "key": "", "label": "Girot"}]

    async def test_raden_som_redan_bär_namnet_tas_i_stället(self, skapande):
        g = skapande({"7": {"Title": "girot ", "Kritisk": "Nej"}})
        ut = await _sp().write([_ny("Girot", Kritisk="Ja")], dry_run=False, create=SKAPA)
        assert g.skapade == []
        assert ut["linked"] == [{"record_id": "n1", "key": "7", "label": "Girot"}]
        # … och uppdateras som vilken rad som helst; förvalen rör den inte.
        assert g.patchar == [("7", {"Title": "Girot", "Kritisk": "Ja"})]

    async def test_raden_hör_redan_till_en_annan_post(self, skapande):
        g = skapande({"7": {"Title": "Girot"}})
        rader = [{"record_id": "a", "key": "7", "label": "Girot", "fields": {"Title": "Girot"}}, _ny("Girot", post="b")]
        ut = await _sp().write(rader, dry_run=False, create=SKAPA)
        assert g.skapade == [] and ut["linked"] == [] and ut["created"] == []
        assert any("hör till en annan post" in v for v in ut["warnings"])

    async def test_flera_lediga_rader_med_samma_namn_gissas_inte(self, skapande):
        g = skapande({"7": {"Title": "Girot"}, "8": {"Title": "Girot"}})
        ut = await _sp().write([_ny("Girot")], dry_run=False, create=SKAPA)
        assert g.skapade == [] and "Flera rader" in ut["failed"][0]["error"]

    async def test_två_nya_poster_med_samma_namn_får_inte_var_sin_rad(self, skapande):
        g = skapande({})
        ut = await _sp().write([_ny("Girot", post="a"), _ny("Girot", post="b")], dry_run=False, create=SKAPA)
        assert len(g.skapade) == 1 and len(ut["created"]) == 1

    async def test_ogiltigt_värde_skapar_ingen_rad(self, skapande):
        g = skapande({})
        ut = await _sp().write([_ny("Girot", Kritisk="Kanske")], dry_run=False, create=SKAPA)
        assert g.skapade == [] and ut["created"] == [] and "Kritisk" in ut["failed"][0]["error"]


class _Källa:
    supports_link = True

    def __init__(self, fel=()):
        self.knutna: list[dict] = []
        self.fel = list(fel)

    async def link(self, links):
        self.knutna.extend(links)
        return self.fel


class TestSkapaGenomFlödet:
    BLOCK_SKAPA = {"fields": [{"from": "name", "to": "Title"}], "create": {"match": "Title"}}

    async def _kör(self, sessions, skapande, källa, läge="write", block=None):
        g = skapande({})
        async with sessions() as s:
            mål = ConnectionORM(id=uuid.uuid4(), name="Lista", connector_type="sharepoint", auth_type="oauth2",
                                status="active", config={"mode": "api", "site_id": "s", "list_id": "l"},
                                credentials_encrypted=encrypt_credentials(
                                    {"tenant_id": "t", "client_id": "c", "client_secret": "h"}))
            s.add(mål)
            await s.commit()
            config = aterskrivning.parse(
                {"write": {**(block or self.BLOCK_SKAPA), "connection_id": str(mål.id), "mode": läge}})
            poster = [{"external_id": "nod-1", "name": "Girot", "source_item_id": ""}]
            return g, await aterskrivning.run(s, config, poster, source=källa)

    async def test_källan_får_veta_vilken_rad_posten_fick(self, sessions, skapande):
        källa = _Källa()
        g, ut = await self._kör(sessions, skapande, källa)
        assert len(g.skapade) == 1 and ut["created_count"] == 1 and ut["failed_count"] == 0
        assert källa.knutna == [{"record_id": "nod-1", "key": "100", "label": "Girot"}]

    async def test_förhandsvisningen_knyter_ingenting(self, sessions, skapande):
        källa = _Källa()
        _, ut = await self._kör(sessions, skapande, källa, läge="preview")
        assert källa.knutna == [] and ut["created_count"] == 1

    async def test_misslyckad_knytning_gör_körningen_till_ett_fel(self, sessions, skapande):
        _, ut = await self._kör(sessions, skapande, _Källa(fel=["Girot: portalen knöt inte objektet"]))
        assert ut["failed_count"] == 1 and "knöt inte" in ut["failed"][0]["error"]

    async def test_match_ska_vara_en_kolumn_som_skrivs(self, sessions, skapande):
        block = {"fields": [{"from": "name", "to": "Title"}], "create": {"match": "Annan"}}
        with pytest.raises(aterskrivning.OgiltigAterskrivning):
            await self._kör(sessions, skapande, _Källa(), block=block)


class TestPortalensObjektUtanKälla:
    NODER2 = [
        {"id": "a", "type": "Application", "name": "Synkad", "external_source": "SHAREPOINT", "external_id": "flode:5"},
        {"id": "b", "type": "Application", "name": "Egen", "external_source": "NONE", "external_id": None},
        {"id": "c", "type": "Application", "name": "Annat flöde", "external_source": "SHAREPOINT", "external_id": "annat:9"},
        {"id": "d", "type": "Process", "name": "Process", "external_source": "NONE"},
    ]

    def test_bara_med_include_unlinked(self):
        utan = ap.build_records(self.NODER2, [], node_type="Application", source_flow_id="flode")
        med = ap.build_records(self.NODER2, [], node_type="Application", source_flow_id="flode", include_unlinked=True)
        assert [r["name"] for r in utan] == ["Synkad"]
        assert {r["name"]: r["source_item_id"] for r in med} == {"Egen": "", "Synkad": "5"}


# ── Bara det som ändrats vid källan skrivs ───────────────────────────────────

class TestBaraDetÄndrade:
    FÄLT = {"fields": [
        {"from": "name", "to": "Title", "only_changed": True},
        {"from": "attributes.leverantör", "to": "Leverantor", "only_changed": True},
        {"from": "is_critical", "to": "Kritisk", "values": {"true": "Ja", "false": "Nej"}},
    ], "connection_id": str(uuid.uuid4())}

    def _rader(self, **post):
        poster = [{"external_id": "n1", "source_item_id": "7", "name": "Excel", "is_critical": False,
                   "attributes": {"leverantör": "Microsoft"}, "changed_fields": [], **post}]
        return aterskrivning.build_rows(poster, aterskrivning.parse({"write": self.FÄLT}))[0][0]["fields"]

    def test_REGRESSION_ett_namn_som_bytts_i_listan_skrivs_inte_tillbaka(self):
        # Raden döptes om till "Microsoft Excel" i listan; portalen har kvar
        # "Excel" tills nästa inläsning. Förut skrevs "Excel" tillbaka.
        assert self._rader() == {"Kritisk": "Nej"}

    def test_det_som_ändrats_i_portalen_skrivs(self):
        assert self._rader(changed_fields=["attributes.leverantör"]) == {"Leverantor": "Microsoft", "Kritisk": "Nej"}
        assert self._rader(changed_fields=["name"]) == {"Title": "Excel", "Kritisk": "Nej"}

    def test_en_ny_rad_får_alla_fält(self):
        assert self._rader(source_item_id="") == {"Title": "Excel", "Leverantor": "Microsoft", "Kritisk": "Nej"}

    def test_portalens_ändrade_fält_följer_med_posten(self):
        noder = [{"id": "a", "type": "Application", "name": "Excel", "external_source": "SHAREPOINT",
                  "external_id": "f:7", "attributes": {},
                  "local_changes": {"name": {"at": "x"}, "attr:leverantör": {"at": "x"}}}]
        post = ap.build_records(noder, [], node_type="Application")[0]
        assert post["changed_fields"] == ["attributes.leverantör", "name"]
