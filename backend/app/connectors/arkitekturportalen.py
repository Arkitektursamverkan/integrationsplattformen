"""Arkitekturportalen connector — reads the portal's objects with their relations.

The other connectors bring data *to* the portal. This one reads what the
portal itself knows — above all the relations drawn there (which processes an
application supports, where an information object lives) and the mark
*Kritisk* — so that a flow can write it back to the list an object came from
(services/aterskrivning.py).

One record per object of the chosen type:

  external_id        the object's id in the portal
  name, description, type, external_source
  source_external_id the id the object was synced in under (``<flow>:<row>``)
  source_item_id     the row's own id in the source (the part after the colon)
  is_critical        true/false
  url                the object's page in the portal
  attributes         the object's fields, as they are in the portal
  changed_fields     the fields edited in the portal that the source does not
                     have yet ("name", "attributes.<key>") – what a write-back
                     with ``only_changed`` writes
  <relations>        one field per kind of relation, the other objects' names
                     one per line, sorted:
                       ``SUPPORTS:out:Process``   objects this one points at
                       ``CONTAINS:in:Application`` objects pointing at this one
                     and ``INTEGRATES_WITH``: every integration with its
                     direction seen from this object (→ to, ← from, ↔ both).

Every relation field that occurs for the type is present on every record
(empty when the object has none), so that a relation removed in the portal
also empties the column it was written to.

The portal is read with its API key (X-API-Key). The key is the portal's
service key — the portal has no read-only key — and is stored encrypted like
other credentials. Reading sends only GET. The one thing written is ``link``:
when the write-back created a row for an object the portal had made itself,
the portal is told the row's id (POST /nodes/{id}/source).
"""
from __future__ import annotations

from urllib.parse import urlsplit

import structlog

from app.connectors import natverk
from app.connectors.base import BaseConnector
from app.connectors.registry import register_connector

log = structlog.get_logger(__name__)

NODE_TYPES = (
    "Process", "Application", "InformationObject", "InformationSource",
    "TechnologyComponent", "Server", "ServerService",
)

# Where the portal shows an object of each type (its frontend's routes).
_PAGE = {
    "Process": "/processes",
    "Application": "/systems",
    "InformationObject": "/info-objects",
    "InformationSource": "/info-sources",
    "TechnologyComponent": "/tech-components",
    "Server": "/servers",
    "ServerService": "/server-services",
}

_PAGE_SIZE = 1000
INTEGRATION = "INTEGRATES_WITH"
# The arrow an integration gets, by the edge's direction and which end we stand at.
_ARROW = {
    ("SOURCE_TO_TARGET", "source"): "→", ("SOURCE_TO_TARGET", "target"): "←",
    ("TARGET_TO_SOURCE", "source"): "←", ("TARGET_TO_SOURCE", "target"): "→",
}


class PortalFel(ValueError):
    """Portalen gick inte att läsa – texten är till för administratören."""


def _sorted(names: set[str]) -> str:
    return "\n".join(sorted(names, key=lambda n: (n.casefold(), n)))


def build_records(
    nodes: list[dict], edges: list[dict], *, node_type: str, source_flow_id: str = "", public_url: str = "",
    include_unlinked: bool = False,
) -> list[dict]:
    """The records for the objects of ``node_type``, relations resolved to names.

    With ``source_flow_id`` only the objects synced in from that flow – and,
    with ``include_unlinked``, also the objects created in the portal that no
    source has yet (they carry no ``source_item_id``: the write-back can then
    give them a row)."""
    by_id = {str(n["id"]): n for n in nodes}
    prefix = f"{source_flow_id}:" if source_flow_id else ""

    def wanted(n: dict) -> bool:
        if n.get("type") != node_type or n.get("archived"):
            return False
        if not prefix or str(n.get("external_id") or "").startswith(prefix):
            return True
        return include_unlinked and str(n.get("external_source") or "NONE") == "NONE"

    chosen = [n for n in nodes if wanted(n)]
    chosen_ids = {str(n["id"]) for n in chosen}

    relations: dict[str, dict[str, set[str]]] = {i: {} for i in chosen_ids}
    keys: set[str] = set()

    def add(node_id: str, key: str, value: str) -> None:
        keys.add(key)
        relations[node_id].setdefault(key, set()).add(value)

    for e in edges:
        source, target = by_id.get(str(e.get("source_id"))), by_id.get(str(e.get("target_id")))
        if source is None or target is None:  # the other end is archived or hidden from us
            continue
        etype = str(e.get("type") or "")
        direction = str((e.get("attributes") or {}).get("direction") or "BIDIRECTIONAL")
        for me, other, end in ((source, target, "source"), (target, source, "target")):
            mid = str(me["id"])
            if mid not in chosen_ids:
                continue
            way = "out" if end == "source" else "in"
            add(mid, f"{etype}:{way}:{other.get('type')}", str(other.get("name") or ""))
            if etype == INTEGRATION:
                add(mid, INTEGRATION, f"{_ARROW.get((direction, end), '↔')} {other.get('name') or ''}")

    records = []
    for n in chosen:
        nid = str(n["id"])
        source_external_id = str(n.get("external_id") or "") if str(n.get("external_source") or "NONE") != "NONE" else ""
        record = {
            "external_id": nid,
            "name": n.get("name"),
            "description": n.get("description"),
            "type": n.get("type"),
            "external_source": n.get("external_source"),
            "source_external_id": source_external_id,
            "source_item_id": source_external_id.rsplit(":", 1)[-1] if source_external_id else "",
            "is_critical": bool(n.get("is_critical")),
            "url": f"{public_url}{_PAGE.get(node_type, '')}?id={nid}" if public_url else "",
            "attributes": n.get("attributes") or {},
            # The fields edited in the portal that the source does not have
            # yet (the portal's local_changes), named as a write-back's
            # ``from`` names them: "name", "description", "attributes.<key>".
            "changed_fields": sorted(
                f"attributes.{k[5:]}" if k.startswith("attr:") else k
                for k in (n.get("local_changes") or {})
            ),
        }
        for key in sorted(keys):
            record[key] = _sorted(relations[nid].get(key, set()))
        records.append(record)
    records.sort(key=lambda r: (str(r["name"] or "").casefold(), r["external_id"]))
    return records


@register_connector
class ArkitekturportalenConnector(BaseConnector):
    connector_type = "arkitekturportalen"

    def _api(self) -> str:
        url = str(self.config.get("base_url") or "").strip().rstrip("/")
        if not url:
            raise PortalFel("Portalens API-adress saknas (base_url), t.ex. https://portal.example.org/api/v1")
        return url

    def _public_url(self) -> str:
        url = str(self.config.get("public_url") or "").strip().rstrip("/")
        if url:
            return url
        parts = urlsplit(self._api())
        return f"{parts.scheme}://{parts.netloc}"

    def _headers(self) -> dict:
        key = str(self.credentials.get("api_key") or "")
        return {"X-API-Key": key} if key else {}

    async def _get(self, client, path: str, params: dict | None = None):
        try:
            resp = await client.get(f"{self._api()}{path}", headers=self._headers(), params=params)
        except natverk.SpärradAdress:
            raise
        except Exception as e:
            raise PortalFel(f"Portalen svarar inte på {self._api()}: {e}") from e
        if resp.status_code in (401, 403):
            raise PortalFel("Portalen godtog inte API-nyckeln (X-API-Key)")
        if resp.status_code != 200:
            raise PortalFel(f"Portalen svarade {resp.status_code} på {path}")
        return resp.json()

    async def _all_nodes(self, client) -> list[dict]:
        nodes: list[dict] = []
        offset = 0
        while True:
            page = await self._get(client, "/nodes", {"limit": _PAGE_SIZE, "offset": offset})
            if not isinstance(page, list):
                raise PortalFel("Portalens svar på /nodes är inte en lista")
            nodes.extend(page)
            if len(page) < _PAGE_SIZE:
                return nodes
            offset += _PAGE_SIZE

    async def fetch(self, params: dict | None = None) -> list[dict]:
        node_type = str(self.config.get("node_type") or "")
        if node_type not in NODE_TYPES:
            raise PortalFel(f"Objekttypen (node_type) ska vara en av: {', '.join(NODE_TYPES)}")
        async with natverk.klient(timeout=60.0) as client:
            nodes = await self._all_nodes(client)
            edges = await self._get(client, "/edges")
        if not isinstance(edges, list):
            raise PortalFel("Portalens svar på /edges är inte en lista")
        records = build_records(
            nodes, edges, node_type=node_type,
            source_flow_id=str(self.config.get("source_flow_id") or "").strip(),
            public_url=self._public_url(),
            include_unlinked=bool(self.config.get("include_unlinked")),
        )
        log.info("arkitekturportalen.fetched", node_type=node_type, records=len(records))
        return records

    supports_link = True

    async def link(self, links: list[dict]) -> list[str]:
        """Tell the portal which row in the source list each object got.

        The portal ties the object to the flow that reads the list
        (``source_flow_id``), so the next sync recognises the row as this
        object instead of bringing it in as a new one."""
        flow_id = str(self.config.get("source_flow_id") or "").strip()
        if not flow_id:
            return ["Kopplingen saknar source_flow_id – objekten går inte att knyta till sina rader"]
        errors: list[str] = []
        async with natverk.klient(timeout=60.0) as client:
            for link in links:
                try:
                    resp = await client.post(
                        f"{self._api()}/nodes/{link['record_id']}/source",
                        headers=self._headers(), json={"flow_id": flow_id, "item_id": str(link["key"])},
                    )
                except natverk.SpärradAdress:
                    raise
                except Exception as e:
                    errors.append(f"{link.get('label')}: portalen svarar inte ({e})")
                    continue
                if resp.status_code != 200:
                    detail = ""
                    try:
                        detail = str(resp.json().get("detail") or "")
                    except Exception:
                        pass
                    errors.append(
                        f"{link.get('label')}: portalen knöt inte objektet till rad {link['key']} "
                        f"({resp.status_code}{': ' + detail if detail else ''})"
                    )
        return errors

    async def test_connection(self) -> bool:
        # Let the error text reach the administrator (like the SharePoint connector).
        async with natverk.klient(timeout=15.0) as client:
            await self._get(client, "/nodes", {"limit": 1})
        return True

    @classmethod
    def config_schema(cls) -> dict:
        return {
            "type": "object",
            "required": ["base_url", "node_type"],
            "properties": {
                "base_url": {"type": "string", "description": "The portal's API address, e.g. https://portal.example.org/api/v1"},
                "public_url": {"type": "string", "description": "The address people open the portal at (for links). Default: the API address' origin."},
                "node_type": {"type": "string", "enum": list(NODE_TYPES), "description": "The object type to read"},
                "source_flow_id": {"type": "string", "description": "Only objects synced in from this flow here in the platform (their source_item_id is then the row's id in that source)"},
                "include_unlinked": {"type": "boolean", "description": "Also the objects created in the portal that no source has yet – for a write-back that creates their rows"},
            },
        }
