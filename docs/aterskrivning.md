# Återskrivning

Ett flöde hämtar normalt data *till* plattformen. Med återskrivning går en
körning ett steg till: posterna skrivs till kolumner på rader som redan finns
i ett annat system. Det första (och hittills enda) målet är en
SharePoint-lista.

Det vanliga fallet: objekten i Arkitekturportalen kommer från en
SharePoint-lista, men relationerna mellan dem – vilka processer en
applikation stödjer, var ett informationsobjekt finns – och markeringen
*Kritisk* uppstår i portalen. Återskrivningen för tillbaka dem till listan,
så att den som arbetar där ser samma sak.

## Vad som skrivs – och inte

- Bara de kolumner flödet räknar upp, och bara där värdet skiljer sig från
  det som står på raden.
- Rader skapas aldrig och tas aldrig bort. En post utan motsvarande rad
  redovisas som saknad.
- I läget `preview` (förvalet) skrivs ingenting. Körningen redovisar vad som
  skulle ändras, rad för rad.
- En kolumn vars fält ingen post har hoppas över med en varning – en
  felstavning ska inte kunna tömma en kolumn. (Matas kolumnen av flera fält
  räcker det att ett av dem finns.)
- Varje kolumn bör ha en ägare. En kolumn som skrivs härifrån ska inte
  ändras för hand i listan; nästa körning skriver över den.

## Så sätts det upp

Återskrivningen ställs in genom API:t (administratörsnyckel eller
administratörsinloggning). Webbklienten visar sedan inställningen och det
senaste utfallet på flödets sida, och där byter en administratör mellan
förhandsvisning och skarp skrivning.

### 1. En koppling som läser portalen

`POST /api/v1/connections`

```json
{
  "name": "Arkitekturportalen – applikationer",
  "connector_type": "arkitekturportalen",
  "auth_type": "api_key",
  "config": {
    "base_url": "https://portal.example.org/api/v1",
    "public_url": "https://portal.example.org",
    "node_type": "Application",
    "source_flow_id": "<id för flödet som läser in listan>"
  },
  "credentials": { "api_key": "<portalens API_KEY>" }
}
```

- `node_type`: `Process`, `Application`, `InformationObject`,
  `InformationSource`, `TechnologyComponent`, `Server` eller `ServerService`.
- `source_flow_id` begränsar till de objekt som synkats in från just det
  flödet; deras `source_item_id` är då radens id i källan (listan).
- Ligger portalen på en intern adress ska värden stå i
  `CONNECTOR_ALLOWED_HOSTS` (se `docs/sakerhet.md`).
- `include_unlinked: true` tar också med de objekt som skapats i portalen och
  som ingen källa har än. De saknar `source_item_id`; en återskrivning med
  `create` (nedan) ger dem en rad.
- Nyckeln är portalens tjänstenyckel – portalen har ingen nyckel som bara
  läser. Den lagras krypterad. Läsningen skickar bara `GET`; det enda som
  skrivs är vilken rad ett objekt fått när återskrivningen skapat den
  (`POST /nodes/{id}/source`).

Varje post bär `name`, `description`, `is_critical`, `url` (objektets sida i
portalen), `attributes` (objektets fält) och ett fält per slags relation med
de andra objektens namn, ett per rad:

| Fält | Innehåll |
|---|---|
| `SUPPORTS:out:Process` | objekt den här pekar på (här: processerna applikationen stödjer) |
| `CONTAINS:in:Application` | objekt som pekar på den här |
| `INTEGRATES_WITH` | alla integrationer med riktning sedd från objektet: `→` till, `←` från, `↔` åt båda håll |

Mönstret är `<kopplingstyp>:<out eller in>:<den andra objekttypen>`. Kör
flödet en gång och titta på posterna under *Data* för att se vilka fält som
finns.

### 2. Ett flöde med ett write-block

`POST /api/v1/flows` (eller `PUT /api/v1/flows/{id}` för ett befintligt)

```json
{
  "name": "Portalen → Systemlistan",
  "connection_id": "<kopplingen från steg 1>",
  "flow_definition": {
    "write": {
      "connection_id": "<SharePoint-kopplingen för listan>",
      "mode": "preview",
      "key_field": "source_item_id",
      "fields": [
        { "from": "is_critical", "to": "Kritisk", "values": { "true": "Ja", "false": "Nej" } },
        { "from": "SUPPORTS:out:Process", "to": "St_x00f6_djerprocesser" },
        { "from": ["RUNS_ON:out:Server", "RUNS_ON:out:TechnologyComponent"], "to": "K_x00f6_rsp_x00e5_" }
      ]
    }
  }
}
```

- `to` är kolumnens **interna** namn i listan (inte rubriken).
- `from` är ett fält i posten, eller flera som slås ihop med ett per rad.
  Ett namn med punkt läser inuti ett fält: `attributes.status`.
- `values` översätter värden – `true`/`false` och exakta texter.
- `only_changed: true` på ett fält säger att kolumnen är MÅLETS: den skrivs
  bara för en post som säger att fältet ändrats vid källan (postens
  `changed_fields`; kopplingen *Arkitekturportalen* fyller den med de fält som
  ändrats i portalen och ännu inte finns i listan) och när en rad skapas.
  Utan den äger posterna kolumnen, och den skrivs så fort den skiljer sig –
  använd det bara för kolumner som ingen fyller i för hand i målet.
- `key_field` är fältet som bär radens id i målet (förval `source_item_id`).
- `mode`: `preview` eller `write`.

Flödets vanliga steg (filter, byt namn …) körs före skrivningen, och flödet
kan schemaläggas som andra flöden.

### Skapa rader för det som saknar rad

Utan vidare uppdateras bara rader som finns. Med `create` i blocket får en
post utan rad-id en egen rad:

```json
"create": {
  "match": "Title",
  "defaults": { "TillEA_x002d_portalen_x003f_": "Ja" }
}
```

- `match` är den kolumn (bland `fields`) som bär radens namn. Står postens
  namn redan på en rad som ingen annan post har, tas den raden i stället för
  att en ny skapas. Heter flera lediga rader så blir det ett fel – ingenting
  gissas. Hör raden med det namnet redan till en annan post skapas ingen rad.
- `defaults` är kolumner som sätts när raden skapas och aldrig därefter.
- Källan får veta vilken rad varje post fick (kopplingen *Arkitekturportalen*
  knyter objektet till raden), så att nästa körning hittar raden. Kan källan
  inte ta emot det blir körningen ett fel.
- Förhandsvisningen redovisar vilka rader som skulle skapas och vilka poster
  som skulle ta en befintlig rad.

### 3. Förhandsvisa, läs utfallet, slå på

Kör flödet. Utfallet står på flödets sida under *Write-back* och i
körningens `details.write`: hur många rader som skulle ändras, vilka som
saknas i målet, varningar, och de första hundra ändringarna med värdet före
och efter. När utfallet ser rätt ut: byt läge till *Write to the target* och
kör igen. En andra körning direkt efteråt ska inte ändra något.

Rader som inte gick att skriva gör körningen till ett fel (och ger larm om
`ALERT_WEBHOOK_URL` är satt); övriga rader skrivs ändå.

## SharePoint som mål

- App-registreringen behöver skrivrätt på sajten: `Sites.Selected` med rollen
  *write* på den sajten (eller `Sites.ReadWrite.All`).
- Kolumner av typen text (en eller flera rader), val, tal och ja/nej skrivs
  med sitt värde.
- **Uppslags- och personkolumner** skrivs med namnet: en uppslagskolumn med
  värdet i den kolumn den visar (oftast Rubrik), en personkolumn med
  personens visningsnamn eller e-postadress. Namnet letas upp i listan
  kolumnen pekar på – för personer sajtens användarlista, där den finns som
  någon gång haft åtkomst till sajten – utan hänsyn till stora och små
  bokstäver. Ett namn som inte finns, eller som flera delar, blir ett fel på
  den raden: ingenting gissas. En kolumn som tar flera värden hoppas över.
- **Hyperlänkkolumner går inte att skriva** via Microsoft Graph; de hoppas
  över med en varning. En länk skrivs därför till en vanlig textkolumn.
- Ett värde som inte finns bland en valkolumns alternativ, eller en text
  över 255 tecken till en enradig kolumn, blir ett fel på den raden.
- Listans egna versioner och "Ändrad av" visar app-registreringen som den
  som ändrat.
