"""SharePoint connector — fetches list data from Microsoft Graph API.

Authentication uses OAuth2 client credentials flow:
  - The connector stores tenant_id, client_id, and client_secret
  - On each fetch it requests a fresh access token from Azure AD
  - No manual token management needed

How to set up:
  1. Register an app in Azure Portal → Microsoft Entra ID → App registrations
  2. Add API permission: Microsoft Graph → Application → Sites.Read.All
  3. Grant admin consent
  4. Create a client secret
  5. Provide tenant_id, client_id, client_secret to the connector

Writing back (``write``, used by services/aterskrivning.py) updates columns on
rows that already exist – it never creates or deletes a row. It needs write
access to the site: ``Sites.Selected`` with the role *write* on that site
(or ``Sites.ReadWrite.All``). Text, choice, number and yes/no columns are
written with their value; lookup and person columns by name, resolved to the
id of the row or user they point at. Hyperlink columns cannot be written
through Microsoft Graph and are skipped with a warning.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import quote

import httpx
import structlog

from app.connectors.base import BaseConnector
from app.connectors.registry import register_connector

log = structlog.get_logger(__name__)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"


@register_connector
class SharePointConnector(BaseConnector):
    connector_type = "sharepoint"
    supports_write = True

    async def _get_access_token(self, client: httpx.AsyncClient) -> str:
        """Request an access token using OAuth2 client credentials flow."""
        tenant_id = self.credentials.get("tenant_id", "")
        client_id = self.credentials.get("client_id", "")
        client_secret = self.credentials.get("client_secret", "")

        if not all([tenant_id, client_id, client_secret]):
            raise ValueError("Missing credentials: tenant_id, client_id, and client_secret are all required")

        resp = await client.post(
            TOKEN_URL.format(tenant_id=tenant_id),
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "scope": "https://graph.microsoft.com/.default",
                "grant_type": "client_credentials",
            },
        )
        if resp.status_code != 200:
            body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            error_desc = body.get("error_description", body.get("error", resp.text[:500]))
            raise ValueError(f"Azure AD token error: {error_desc}")
        token = resp.json().get("access_token")
        if not token:
            raise ValueError("No access_token in Azure AD response")
        return token

    async def fetch(self, params: dict | None = None) -> list[dict]:
        mode = self.config.get("mode", "mock")
        if mode == "mock":
            return self._fetch_mock()
        return await self._fetch_api()

    def _fetch_mock(self) -> list[dict]:
        seed_path = Path(__file__).resolve().parents[2] / "seed" / "sharepoint_systems.json"
        return json.loads(seed_path.read_text(encoding="utf-8"))

    def _decode_field_name(self, name: str) -> str:
        """Decode SharePoint's _xHHHH_ encoded field names back to readable text.

        E.g. Po_x00e4_ng → Poäng, Bed_x00f6_mning → Bedömning
        """
        import re
        def _replace(m: re.Match) -> str:
            return chr(int(m.group(1), 16))
        return re.sub(r"_x([0-9a-fA-F]{4})_", _replace, name)

    _SKIP_PREFIXES = ("_", "odata", "App", "Author", "Editor", "ItemChild", "FolderChild")
    _SKIP_EXACT = {"Edit", "Attachments", "ContentType", "@odata.etag", "id"}

    def _is_skipped_field(self, key: str) -> bool:
        """Internal/metadata fields that never reach the records."""
        return key in self._SKIP_EXACT or key.startswith(self._SKIP_PREFIXES)

    def _clean_fields(self, fields: dict) -> dict:
        """Clean up SharePoint fields: decode names, resolve lookups, remove metadata."""
        # First pass: collect resolved lookup values
        # Key by both the original display name AND a normalized no-space version
        resolved = {}
        resolved_nospace = {}
        for key, value in fields.items():
            if key.startswith("_resolved_"):
                display_name = key[len("_resolved_"):]
                resolved[display_name] = value
                resolved_nospace[display_name.replace(" ", "").lower()] = (display_name, value)

        cleaned = {}
        for key, value in fields.items():
            # Skip internal/metadata fields
            if self._is_skipped_field(key):
                continue

            decoded_key = self._decode_field_name(key)

            # Skip LookupId fields — use resolved display value if available
            if decoded_key.endswith("LookupId"):
                base_name = decoded_key[:-len("LookupId")]
                base_nospace = base_name.replace(" ", "").lower()

                # Try exact match, then no-space match, then prefix match
                if base_name in resolved:
                    cleaned[base_name] = resolved[base_name]
                elif base_nospace in resolved_nospace:
                    display_name, display_val = resolved_nospace[base_nospace]
                    cleaned[display_name] = display_val
                else:
                    # Try prefix match (SP truncates long internal names)
                    found = False
                    for rkey, (display_name, display_val) in resolved_nospace.items():
                        if rkey.startswith(base_nospace) or base_nospace.startswith(rkey):
                            cleaned[display_name] = display_val
                            found = True
                            break
                    if not found:
                        cleaned[base_name + "_id"] = value
                continue

            cleaned[decoded_key] = value

        return cleaned

    def _column_record_keys(self, columns: list[dict]) -> list[str]:
        """The record key each list column ends up under after _clean_fields.

        Lookup and person columns surface under their display name (resolved
        value); everything else under the decoded internal name.
        """
        keys = []
        for col in columns:
            internal = col.get("name", "")
            if not internal or self._is_skipped_field(internal):
                continue
            if "lookup" in col or "personOrGroup" in col:
                keys.append(col.get("displayName") or internal)
            else:
                keys.append(self._decode_field_name(internal))
        return keys

    async def _fetch_api(self) -> list[dict]:
        site_id = self.config.get("site_id", "").strip()
        list_id = self.config.get("list_id", "").strip().strip("{}")

        if not site_id or not list_id:
            raise ValueError("site_id and list_id are required for API mode")

        async with httpx.AsyncClient(timeout=30.0) as client:
            token = await self._get_access_token(client)
            headers = {"Authorization": f"Bearer {token}"}

            # Step 1: Fetch list columns to find lookup columns and their referenced lists
            columns_url = f"{GRAPH_BASE}/sites/{site_id}/lists/{list_id}/columns"
            col_resp = await client.get(columns_url, headers=headers)
            col_resp.raise_for_status()
            columns = col_resp.json().get("value", [])

            # Map: display name → { ref_list_id, internal_name }
            # Also build internal_name → display_name map for matching
            lookup_columns: dict[str, dict] = {}
            all_col_map: dict[str, str] = {}  # internal_name → display_name
            person_columns: set[str] = set()  # display names of person/user columns
            user_columns: list[dict] = []  # user-defined columns, to emit even when empty

            for col in columns:
                col_display = col.get("displayName", col.get("name", ""))
                col_internal = col.get("name", "")
                all_col_map[col_internal] = col_display
                if not col.get("readOnly") and not col.get("hidden"):
                    user_columns.append(col)

                lookup_info = col.get("lookup")
                if lookup_info and lookup_info.get("listId"):
                    lookup_columns[col_display] = {
                        "internal_name": col_internal,
                        "ref_list_id": lookup_info["listId"],
                    }

                # Detect person columns (personOrGroup type)
                person_info = col.get("personOrGroup")
                if person_info:
                    person_columns.add(col_display)

            log.info("sharepoint.columns", total=len(columns),
                     lookups=list(lookup_columns.keys()),
                     person_columns=list(person_columns))

            # Step 2: Fetch all items
            all_items: list[dict] = []
            url: str | None = f"{GRAPH_BASE}/sites/{site_id}/lists/{list_id}/items?$expand=fields&$top=200"

            while url:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                items = data.get("value", [])
                all_items.extend(items)
                url = data.get("@odata.nextLink")

            # Step 3: Discover ALL lookup fields from the data and match to columns
            skip_system = {"AuthorLookupId", "EditorLookupId", "AppAuthorLookupId", "AppEditorLookupId"}
            all_lookup_keys: set[str] = set()
            for item in all_items:
                for fk in item.get("fields", {}):
                    if fk.endswith("LookupId") and fk not in skip_system:
                        all_lookup_keys.add(fk)

            # Build matching helpers: column display name without spaces → (display_name, ref_list_id)
            # SharePoint internal names strip spaces and truncate, so we match by stripping spaces
            col_nospace_map: dict[str, tuple[str, str | None]] = {}
            for col_display, info in lookup_columns.items():
                key = col_display.replace(" ", "").lower()
                col_nospace_map[key] = (col_display, info["ref_list_id"])
            # Also add person columns — they reference the User Information List
            for col_display in person_columns:
                key = col_display.replace(" ", "").lower()
                if key not in col_nospace_map:
                    col_nospace_map[key] = (col_display, "__user_info__")

            # Also build from all_col_map (internal_name → display_name)
            for internal, display in all_col_map.items():
                key = display.replace(" ", "").lower()
                if key not in col_nospace_map:
                    col_nospace_map[key] = (display, None)

            # Match each LookupId field to a column
            lookup_field_map: dict[str, tuple[str, str | None]] = {}
            unmatched_keys: list[str] = []
            # Graph names the field "<internal column name>LookupId", so the internal
            # name is the exact match. Guessing from the heading (below) only works
            # until someone renames the column in SharePoint.
            by_internal: dict[str, tuple[str, str | None]] = {}
            for col in columns:
                display = col.get("displayName") or col.get("name", "")
                if (col.get("lookup") or {}).get("listId"):
                    by_internal[col.get("name", "")] = (display, col["lookup"]["listId"])
                elif col.get("personOrGroup") is not None:
                    by_internal[col.get("name", "")] = (display, "__user_info__")

            for encoded_key in all_lookup_keys:
                if encoded_key[:-len("LookupId")] in by_internal:
                    lookup_field_map[encoded_key] = by_internal[encoded_key[:-len("LookupId")]]
                    continue
                decoded = self._decode_field_name(encoded_key)
                base_decoded = decoded[:-len("LookupId")]
                base_nospace = base_decoded.replace(" ", "").lower()

                # Try exact match first, then prefix match (SP truncates long names)
                matched = False
                for col_key, (col_display, ref_id) in col_nospace_map.items():
                    if col_key == base_nospace or col_key.startswith(base_nospace) or base_nospace.startswith(col_key):
                        lookup_field_map[encoded_key] = (col_display, ref_id)
                        matched = True
                        break

                if not matched:
                    # Unmatched but still a LookupId — likely a person field not in columns API
                    # Use the decoded name and assume User Information List
                    lookup_field_map[encoded_key] = (base_decoded, "__user_info__")
                    log.info("sharepoint.assumed_person_lookup", encoded_key=encoded_key, decoded=base_decoded)

            log.info("sharepoint.lookup_field_map",
                     mapping={k: v[0] for k, v in lookup_field_map.items()})

            # Step 4: Fetch referenced lookup list items to resolve IDs → display values
            lookup_cache: dict[str, dict[str, str]] = {}
            ref_list_ids_needed: set[str] = set()
            needs_user_info = False
            for _, (_, ref_id) in lookup_field_map.items():
                if ref_id == "__user_info__":
                    needs_user_info = True
                elif ref_id:
                    ref_list_ids_needed.add(ref_id)

            # Fetch each referenced list
            for ref_list_id in ref_list_ids_needed:
                if ref_list_id in lookup_cache:
                    continue
                try:
                    ref_url = f"{GRAPH_BASE}/sites/{site_id}/lists/{ref_list_id}/items?$expand=fields&$top=500"
                    ref_resp = await client.get(ref_url, headers=headers)
                    if ref_resp.status_code == 200:
                        ref_items = ref_resp.json().get("value", [])
                        cache_map = {}
                        for ri in ref_items:
                            rf = ri.get("fields", {})
                            display = rf.get("Title", "")
                            if not display:
                                for fk, fv in rf.items():
                                    if isinstance(fv, str) and fv and not fk.startswith("_") and fk not in ("ContentType", "Edit", "id"):
                                        display = fv
                                        break
                            cache_map[str(ri["id"])] = display or f"Item {ri['id']}"
                        lookup_cache[ref_list_id] = cache_map
                        log.info("sharepoint.lookup_loaded", ref_list=ref_list_id, items=len(ref_items))
                except Exception as e:
                    log.warning("sharepoint.lookup_fetch_failed", ref_list=ref_list_id, error=str(e))

            # Fetch User Information List for person fields
            if needs_user_info:
                try:
                    # The User Information List is at the root site
                    # We can access it via /sites/{site_id}/lists('User Information List')/items
                    # or via the site users endpoint
                    user_url = f"{GRAPH_BASE}/sites/{site_id}/lists/User%20Information%20List/items?$expand=fields($select=Title)&$top=500"
                    user_resp = await client.get(user_url, headers=headers)
                    if user_resp.status_code == 200:
                        user_items = user_resp.json().get("value", [])
                        user_cache = {
                            str(ui["id"]): ui.get("fields", {}).get("Title", f"User {ui['id']}")
                            for ui in user_items
                        }
                        lookup_cache["__user_info__"] = user_cache
                        log.info("sharepoint.user_list_loaded", users=len(user_items))
                    else:
                        log.warning("sharepoint.user_list_error", status=user_resp.status_code)
                except Exception as e:
                    log.warning("sharepoint.user_list_failed", error=str(e))

            log.info("sharepoint.fetched", items=len(all_items), lookup_lists_resolved=len(lookup_cache))

            # Graph omits empty fields, so a column nobody has filled in yet would
            # never reach the records — and the pipeline editor, which derives its
            # field list from stored records, could never offer it.
            empty_record_keys = self._column_record_keys(user_columns)

            # Step 5: Process items — resolve lookups and clean fields
            records = []
            debug_first = True
            for item in all_items:
                fields = item.get("fields", {})

                # Resolve lookup ids to display values. A value matched on the
                # column's internal name is set directly under the heading after
                # cleaning; _clean_fields can only pair the two by similar names.
                fields = dict(fields)
                resolved_direct: dict[str, str] = {}
                for encoded_key, (display_name, ref_list_id) in lookup_field_map.items():
                    lookup_id = str(fields.get(encoded_key, ""))
                    if not lookup_id:
                        continue
                    if ref_list_id and ref_list_id in lookup_cache:
                        display_val = lookup_cache[ref_list_id].get(lookup_id)
                        if display_val and encoded_key[:-len("LookupId")] in by_internal:
                            resolved_direct[display_name] = display_val
                            del fields[encoded_key]
                        elif display_val:
                            fields[f"_resolved_{display_name}"] = display_val
                        elif debug_first:
                            log.warning("sharepoint.lookup_id_not_found",
                                        field=display_name, lookup_id=lookup_id, ref_list=ref_list_id,
                                        cache_size=len(lookup_cache.get(ref_list_id, {})))
                    elif debug_first:
                        log.warning("sharepoint.no_cache_for_ref",
                                    field=display_name, ref_list_id=ref_list_id,
                                    available_caches=list(lookup_cache.keys()))

                if debug_first:
                    resolved_keys = [k for k in fields if k.startswith("_resolved_")]
                    log.info("sharepoint.first_record_resolved", resolved=resolved_keys)
                    debug_first = False

                cleaned = self._clean_fields(fields)
                cleaned.update(resolved_direct)
                for key in empty_record_keys:
                    cleaned.setdefault(key, None)
                cleaned["external_id"] = str(item.get("id", ""))
                records.append(cleaned)
            return records

    # ── Writing back ─────────────────────────────────────────────────────────

    # The column kinds Graph lets us write through an item's fields.
    _WRITABLE = ("text", "choice", "number", "boolean")
    # … and the ones written as the id of what they point at: a row in another
    # list, or a person in the site's user list. One value only.
    _REFERENCES = ("lookup", "personOrGroup")
    _USER_LIST = "User Information List"
    _MAX_CHANGES = 100   # how many changed rows the result lists in full
    _MAX_VALUE = 300     # … and how much of a value it shows

    @staticmethod
    def _text(value) -> str:
        if value is None:
            return ""
        return str(value).replace("\r\n", "\n").replace("\r", "\n").strip()

    def _wanted(self, value, column: dict, kind: str):
        """The value as the column should hold it (ValueError when it cannot)."""
        if kind == "boolean":
            if isinstance(value, bool):
                return value
            if self._text(value).lower() in ("true", "1", "ja", "yes"):
                return True
            if self._text(value).lower() in ("false", "0", "nej", "no", ""):
                return False
            raise ValueError(f"{value!r} är inte ja eller nej")
        if kind == "number":
            if value is None or self._text(value) == "":
                return None
            try:
                return float(str(value).replace(",", "."))
            except ValueError:
                raise ValueError(f"{value!r} är inte ett tal") from None
        text = self._text(value)
        if kind == "choice":
            choices = (column.get("choice") or {}).get("choices") or []
            if text and text not in choices and not (column.get("choice") or {}).get("allowTextEntry"):
                raise ValueError(f"värdet {text!r} finns inte bland kolumnens val ({', '.join(choices)})")
        elif not (column.get("text") or {}).get("allowMultipleLines") and len(text) > 255:
            raise ValueError(f"texten är {len(text)} tecken; en enradig textkolumn rymmer 255")
        return text

    def _current(self, value, kind: str):
        """What the row holds now, in the same form as ``_wanted``."""
        if kind == "boolean":
            return bool(value)
        if kind == "number":
            try:
                return None if value is None or value == "" else float(value)
            except (TypeError, ValueError):
                return None
        return self._text(value)

    def _shown(self, value):
        if isinstance(value, str) and len(value) > self._MAX_VALUE:
            return value[: self._MAX_VALUE] + "…"
        return value

    async def _send_fields(
        self, client: httpx.AsyncClient, url: str, headers: dict, fields: dict, *, new: bool = False,
    ) -> str:
        """PATCH one row's fields – or, with ``new``, POST a new row and return
        its id. Waits and retries when Graph throttles."""
        for attempt in range(5):
            if new:
                resp = await client.post(url, headers=headers, json={"fields": fields})
            else:
                resp = await client.patch(url, headers=headers, json=fields)
            if resp.status_code in (429, 503, 504) and attempt < 4:
                try:
                    wait = min(float(resp.headers.get("Retry-After", "")), 60.0)
                except ValueError:
                    wait = 2.0 * (attempt + 1)
                await asyncio.sleep(wait)
                continue
            if resp.status_code >= 300:
                body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
                message = (body.get("error") or {}).get("message") or resp.text[:200]
                if resp.status_code == 403:
                    message = f"{message} – appen saknar skrivrätt på sajten (Sites.Selected med rollen write)"
                raise ValueError(f"SharePoint svarade {resp.status_code}: {message}")
            return str(resp.json().get("id", "")) if new else ""
        return ""

    async def _reference_ids(
        self, client: httpx.AsyncClient, headers: dict, site_id: str, column: dict, kind: str,
    ) -> tuple[dict[str, list[str]], dict[str, str]]:
        """What a lookup or person column can point at: name → ids, and id → name.

        A person goes by display name or e-mail; a lookup by the column it
        shows. Names are matched without regard to case. Several rows may
        share a name – the caller refuses to guess."""
        if kind == "personOrGroup":
            ref_list, shown = quote(self._USER_LIST), ["Title", "EMail"]
        else:
            lookup = column.get("lookup") or {}
            ref_list, shown = lookup.get("listId", ""), [lookup.get("columnName") or "Title"]
        names: dict[str, list[str]] = {}
        shown_as: dict[str, str] = {}
        url: str | None = (
            f"{GRAPH_BASE}/sites/{site_id}/lists/{ref_list}/items"
            f"?$expand=fields($select={','.join(shown)})&$select=id&$top=500"
        )
        while url:
            resp = await client.get(url, headers=headers)
            if resp.status_code >= 300:
                raise ValueError(
                    f"listan som kolumnen {column.get('displayName')!r} pekar på gick inte att läsa ({resp.status_code})"
                )
            data = resp.json()
            for item in data.get("value", []):
                fields = item.get("fields") or {}
                item_id = str(item.get("id", ""))
                shown_as[item_id] = self._text(fields.get(shown[0]))
                for name in {self._text(fields.get(f)).casefold() for f in shown} - {""}:
                    names.setdefault(name, []).append(item_id)
            url = data.get("@odata.nextLink")
        return names, shown_as

    async def write(self, rows: list[dict], *, dry_run: bool = True, create: dict | None = None) -> dict:
        """Update the given columns on existing list rows; see BaseConnector.write.

        Only columns named in ``rows`` are touched, only where the value
        differs from what the row holds, and only on rows that exist. With
        ``create`` a row without key gets a row of its own – or takes the one
        that already bears its name."""
        if self.config.get("mode", "mock") != "api":
            raise ValueError("Återskrivning kräver en SharePoint-koppling i läget api")
        site_id = self.config.get("site_id", "").strip()
        list_id = self.config.get("list_id", "").strip().strip("{}")
        if not site_id or not list_id:
            raise ValueError("site_id and list_id are required for API mode")

        result: dict = {
            "updated": 0, "unchanged": 0, "without_key": 0, "missing": [], "failed": [],
            "changes": [], "warnings": [], "created": [], "linked": [],
        }
        defaults: dict = dict((create or {}).get("defaults") or {})
        match = str((create or {}).get("match") or "")
        wanted_columns = sorted({c for row in rows for c in (row.get("fields") or {})} | set(defaults))
        base = f"{GRAPH_BASE}/sites/{site_id}/lists/{list_id}"

        async with httpx.AsyncClient(timeout=60.0) as client:
            token = await self._get_access_token(client)
            headers = {"Authorization": f"Bearer {token}"}

            columns: dict[str, dict] = {}
            url: str | None = f"{base}/columns?$top=200"
            while url:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                columns.update({c.get("name", ""): c for c in data.get("value", [])})
                url = data.get("@odata.nextLink")

            usable: dict[str, str] = {}  # internal column name → kind
            for name in wanted_columns:
                column = columns.get(name)
                if column is None:
                    result["warnings"].append(f"Kolumnen {name!r} finns inte i listan (ange det interna namnet) – hoppas över")
                elif column.get("readOnly") or column.get("hidden"):
                    result["warnings"].append(f"Kolumnen {name!r} är skrivskyddad eller dold – hoppas över")
                else:
                    kind = next((k for k in (*self._WRITABLE, *self._REFERENCES) if k in column), None)
                    many = (
                        (column.get("lookup") or {}).get("allowMultipleValues")
                        or (column.get("personOrGroup") or {}).get("allowMultipleSelection")
                    )
                    if kind is None:
                        result["warnings"].append(
                            f"Kolumnen {column.get('displayName') or name!r} har en typ som inte går att skriva via "
                            "Microsoft Graph (t.ex. hyperlänk) – hoppas över"
                        )
                    elif kind in self._REFERENCES and many:
                        result["warnings"].append(
                            f"Kolumnen {column.get('displayName') or name!r} tar flera värden – hoppas över"
                        )
                    else:
                        usable[name] = kind
            if not usable:
                return result

            # What a lookup or person column can point at: name → ids, and back.
            references: dict[str, dict[str, list[str]]] = {}
            shown_as: dict[str, dict[str, str]] = {}
            for name, kind in list(usable.items()):
                if kind not in self._REFERENCES:
                    continue
                try:
                    references[name], shown_as[name] = await self._reference_ids(
                        client, headers, site_id, columns[name], kind,
                    )
                except ValueError as e:
                    result["warnings"].append(f"{str(e)[:1].upper()}{str(e)[1:]} – hoppas över")
                    del usable[name]
            if not usable:
                return result

            # A reference column's value is read and written as <name>LookupId.
            field_of = {n: f"{n}LookupId" if k in self._REFERENCES else n for n, k in usable.items()}

            current: dict[str, dict] = {}
            select = ",".join(field_of.values())
            url = f"{base}/items?$expand=fields($select={select})&$select=id&$top=200"
            while url:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                for item in data.get("value", []):
                    current[str(item.get("id", ""))] = item.get("fields") or {}
                url = data.get("@odata.nextLink")

            def plan(fields: dict, held: dict) -> tuple[dict, dict]:
                """(what differs, what to send) for one row against what it holds."""
                diff: dict[str, dict] = {}
                send: dict = {}
                for name, value in fields.items():
                    if name not in usable:
                        continue
                    kind = usable[name]
                    shown = columns[name].get("displayName") or name
                    if kind in self._REFERENCES:
                        text = self._text(value)
                        ids = references[name].get(text.casefold(), []) if text else []
                        many = "användare" if kind == "personOrGroup" else "rader"
                        if text and not ids:
                            one = "användare" if kind == "personOrGroup" else "rad"
                            raise ValueError(f"{shown}: {text!r} finns inte som {one} i listan kolumnen pekar på")
                        old_id = self._text(held.get(field_of[name]))
                        if len(ids) > 1 and old_id not in ids:
                            raise ValueError(f"{shown}: {text!r} finns som flera {many} – går inte att avgöra vilken")
                        new_id = old_id if old_id in ids else (ids[0] if ids else "")
                        if new_id != old_id:
                            diff[name] = {"from": self._shown(shown_as[name].get(old_id, old_id)), "to": text}
                            send[field_of[name]] = int(new_id) if new_id else None
                        continue
                    try:
                        new = self._wanted(value, columns[name], kind)
                    except ValueError as e:
                        raise ValueError(f"{shown}: {e}") from None
                    old = self._current(held.get(name), kind)
                    if new != old:
                        diff[name] = {"from": self._shown(old), "to": self._shown(new)}
                        send[name] = None if new == "" else new
                return diff, send

            # Rows by name, for the records that have no row yet: a record
            # whose name already stands on a free row takes that row.
            taken = {str(row.get("key") or "").strip() for row in rows} - {""}
            by_name: dict[str, list[str]] = {}
            if create and match in usable:
                for item_id, held in current.items():
                    name = self._text(held.get(match)).casefold()
                    if name:
                        by_name.setdefault(name, []).append(item_id)
            elif create:
                result["warnings"].append(
                    f"Kolumnen som bär radens namn ({match!r}) går inte att läsa – inga rader skapas"
                )

            changed = 0
            for row in rows:
                key = str(row.get("key") or "").strip()
                label = row.get("label")
                fields = row.get("fields") or {}
                record_id = str(row.get("record_id") or "")
                is_new = False
                if not key:
                    name = self._text(fields.get(match)).casefold() if create and match in usable else ""
                    if not name:
                        result["without_key"] += 1
                        continue
                    same = by_name.get(name, [])
                    free = [i for i in same if i not in taken]
                    if len(free) > 1:
                        result["failed"].append({"key": "", "label": label, "error": (
                            f"Flera rader heter {self._text(fields.get(match))!r} (rad {', '.join(free)}) – "
                            "går inte att avgöra vilken som är objektets"
                        )})
                        continue
                    if same and not free:
                        # The name belongs to a row another record already has.
                        result["without_key"] += 1
                        result["warnings"].append(
                            f"{label}: raden {same[0]} heter redan så och hör till en annan post – ingen ny rad skapas"
                        )
                        continue
                    if free:
                        key = free[0]
                        taken.add(key)
                        result["linked"].append({"record_id": record_id, "key": key, "label": label})
                    else:
                        is_new = True
                elif key not in current:
                    result["missing"].append({"key": key, "label": label})
                    continue
                try:
                    if is_new:
                        diff, send = plan({**defaults, **fields}, {})
                        if not dry_run:
                            key = await self._send_fields(client, f"{base}/items", headers, send, new=True)
                            current[key] = {}
                            taken.add(key)
                            by_name.setdefault(self._text(fields.get(match)).casefold(), []).append(key)
                        result["created"].append({"record_id": record_id, "key": key, "label": label})
                        continue
                    diff, send = plan(fields, current[key])
                    if not diff:
                        result["unchanged"] += 1
                        continue
                    if not dry_run:
                        await self._send_fields(client, f"{base}/items/{key}/fields", headers, send)
                except ValueError as e:
                    result["failed"].append({"key": key, "label": label, "error": str(e)})
                    continue
                changed += 1
                if len(result["changes"]) < self._MAX_CHANGES:
                    result["changes"].append({"key": key, "label": label, "fields": diff})
            result["updated"] = changed

        log.info(
            "sharepoint.write", dry_run=dry_run, updated=result["updated"], unchanged=result["unchanged"],
            missing=len(result["missing"]), failed=len(result["failed"]), created=len(result["created"]),
        )
        return result

    async def test_connection(self) -> bool:
        mode = self.config.get("mode", "mock")
        if mode == "mock":
            return True
        # Let exceptions propagate so the API returns the actual error message
        site_id = self.config.get("site_id", "").strip()
        async with httpx.AsyncClient(timeout=10.0) as client:
            token = await self._get_access_token(client)
            resp = await client.get(
                f"{GRAPH_BASE}/sites/{site_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 200:
                return True
            body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
            error_msg = body.get("error", {}).get("message", resp.text[:300])
            raise ValueError(f"SharePoint API error ({resp.status_code}): {error_msg}")

    @classmethod
    def config_schema(cls) -> dict:
        return {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["mock", "api"],
                    "default": "mock",
                    "description": "mock = seed data, api = live Microsoft Graph API",
                },
                "site_id": {
                    "type": "string",
                    "description": "SharePoint site ID in format: hostname,site-collection-id,web-id",
                },
                "list_id": {
                    "type": "string",
                    "format": "uuid",
                    "description": "SharePoint list GUID",
                },
            },
        }
