"""Findet in Home Assistant, was Jarvis braucht: sein eigenes Gerät, Personen, Kalender, Aufgabenlisten, Klingel,
Kameras, Handy, Wetter. Nichts davon ist fest verdrahtet; was fehlt, wird später gar nicht erst angeboten.

`auswerten` ist eine reine Funktion (ohne Netz) und deshalb leicht zu testen.
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("jarvis")

KLINGEL = re.compile(r"klingel|doorbell|t(ue|u|ü)r_?glocke|(^|[._ ])ding($|[_ ])", re.I)
HAUSTUER = re.compile(r"haust(ue|u|ü)r|eingang|klingel|doorbell|front_?door", re.I)
TODO_ANLEGEN, TODO_LOESCHEN, TODO_AENDERN, TODO_DATUM, TODO_BESCHREIBUNG = 1, 2, 4, 16, 64
KALENDER_ANLEGEN = 1
ANZEIGEN = ("zeige_karte", "zeige_diagramm", "zeige_kamera", "zeige_timer", "zeige_grundriss")


def _name(z: dict) -> str:
    return str((z.get("attributes") or {}).get("friendly_name") or z["entity_id"])


def _merkmale(z: dict) -> int:
    try:
        return int((z.get("attributes") or {}).get("supported_features") or 0)
    except (TypeError, ValueError):
        return 0


def praefix_ermitteln(esphome_dienste, bisher: str = "") -> str:
    """Gerätepräfix aus dem Dienst `<präfix>_zeige_karte`. Ist das Gerät gerade weg, bleibt das bisherige gültig."""
    gefunden = sorted(d[: -len("_zeige_karte")] for d in esphome_dienste
                      if d.endswith("_zeige_karte") and d != "_zeige_karte")
    if not gefunden or bisher in gefunden:
        return bisher
    return next((p for p in gefunden if p == "jarvis"), None) or \
        next((p for p in gefunden if p.startswith("jarvis")), gefunden[0])


def _enthaelt(objekt: str, praefix: str) -> bool:
    """True, wenn der Gerätename als ganzes Wortstück in der Kennung steckt (jarvis in wohnzimmer_jarvis_licht)."""
    return f"_{praefix}_" in f"_{objekt}_"


def satellit_ermitteln(zustaende: list[dict], praefix: str) -> str:
    alle = sorted(z["entity_id"] for z in zustaende if z["entity_id"].startswith("assist_satellite."))
    if praefix:
        eigene = [e for e in alle if e.split(".", 1)[1].startswith(praefix)]
        if eigene:
            return eigene[0]
        # Neuere Home-Assistant-Fassungen setzen den Raum davor: assist_satellite.wohnzimmer_jarvis_assist_satellit
        eigene = [e for e in alle if _enthaelt(e.split(".", 1)[1], praefix)]
        if eigene:
            return eigene[0]
    return alle[0] if len(alle) == 1 else ""


def auswerten(zustaende: list[dict], dienste: list[dict], config: dict, einstellungen: dict,
              geraet_entitaeten=(), besitzer_id: str = "", klingel_geraet=()) -> dict:
    nach_domain: dict[str, list[dict]] = {}
    for z in zustaende:
        nach_domain.setdefault(z["entity_id"].split(".", 1)[0], []).append(z)
    dienst = {d["domain"]: set(d.get("services") or {}) for d in dienste}
    esphome = dienst.get("esphome", set())
    praefix = praefix_ermitteln(esphome, einstellungen.get("geraete_praefix") or "")
    satellit = satellit_ermitteln(zustaende, praefix)

    # Eigene Entitäten des Geräts (Weckwort-Regler, Stummschalter, Lautsprecher)
    eigene = {e for e in geraet_entitaeten}
    if praefix:
        eigene |= {z["entity_id"] for z in zustaende if _enthaelt(z["entity_id"].split(".", 1)[1], praefix)}
    if satellit:
        eigene.add(satellit)

    def eigene_mit(domain: str, muster: str) -> str:
        for z in nach_domain.get(domain, []):
            if z["entity_id"] in eigene and re.search(muster, z["entity_id"] + " " + _name(z), re.I):
                return z["entity_id"]
        return ""

    # Personen und Besitzer
    personen = sorted(z["entity_id"] for z in nach_domain.get("person", []))
    besitzer = None
    if besitzer_id:
        besitzer = next((z for z in nach_domain.get("person", [])
                         if (z.get("attributes") or {}).get("user_id") == besitzer_id), None)
    if besitzer is None and len(personen) == 1:
        besitzer = nach_domain["person"][0]

    # Handy: Dienst notify.mobile_app_<gerät>; nur wenn eindeutig oder dem Besitzer zugeordnet
    apps = sorted(d for d in dienst.get("notify", set()) if d.startswith("mobile_app_"))
    handy = ""
    if besitzer is not None:
        tracker = (besitzer.get("attributes") or {}).get("device_trackers") or []
        handy = next((a for a in apps for t in tracker if t.split(".", 1)[-1] == a[len("mobile_app_"):]), "")
    if not handy and len(apps) == 1:
        handy = apps[0]

    # Kalender
    kalender = sorted(z["entity_id"] for z in nach_domain.get("calendar", []))
    beschreibbar = [z for z in nach_domain.get("calendar", []) if _merkmale(z) & KALENDER_ANLEGEN]
    beschreibbar.sort(key=lambda z: (not re.search(r"famil|kalender|calendar|privat|termine",
                                                   z["entity_id"].split(".", 1)[1] + _name(z), re.I), z["entity_id"]))

    # Aufgabenliste: Einstellung > "Meine Aufgaben" > beliebige beschreibbare, die keine Einkaufsliste ist
    listen = {z["entity_id"]: z for z in nach_domain.get("todo", []) if _merkmale(z) & TODO_ANLEGEN}
    todo = einstellungen.get("todo_entity") or ""
    if todo not in listen:
        todo = "todo.meine_aufgaben" if "todo.meine_aufgaben" in listen else next(
            (e for e in sorted(listen) if not re.search(r"shopping|einkauf", e + _name(listen[e]), re.I)), "")

    # Türklingel: Ereignis mit Klasse "doorbell", sonst nach Namen
    klingel = ""
    for z in sorted(nach_domain.get("event", []), key=lambda z: z["entity_id"]):
        if (z.get("attributes") or {}).get("device_class") == "doorbell":
            klingel = z["entity_id"]
            break
    if not klingel:
        for domain in ("event", "binary_sensor"):
            for z in sorted(nach_domain.get(domain, []), key=lambda z: z["entity_id"]):
                text = z["entity_id"].split(".", 1)[1] + " " + _name(z)
                klasse = (z.get("attributes") or {}).get("device_class")
                if KLINGEL.search(text) and z["entity_id"] not in eigene \
                        and klasse not in ("battery", "connectivity", "problem", "update", "motion", "button",
                                           "tamper", "door", "window", "opening"):
                    klingel = z["entity_id"]
                    break
            if klingel:
                break

    kameras = {z["entity_id"]: _name(z) for z in nach_domain.get("camera", []) if z["entity_id"] not in eigene}
    klingel_kamera = next((k for k in sorted(kameras) if k in set(klingel_geraet)), "") or \
        next((k for k in sorted(kameras) if HAUSTUER.search(k + " " + kameras[k])), "")

    wetter = sorted((z["entity_id"] for z in nach_domain.get("weather", [])),
                    key=lambda e: (not re.search(r"home|zuhause|forecast", e), e))
    zigbee = next((z["entity_id"] for z in nach_domain.get("switch", [])
                   if z["entity_id"].endswith("bridge_permit_join")), "")

    return {
        "geraete_praefix": praefix,
        "geraete_dienste": [a for a in ANZEIGEN if praefix and f"{praefix}_{a}" in esphome],
        "satellit": satellit,
        "lautsprecher": eigene_mit("media_player", "."),
        "weckwort_regler": eigene_mit("select", r"weckwort|empfindlich|wake|sensitiv"),
        "mikrofon_stumm": eigene_mit("switch", r"stumm|mute"),
        # Regler des eigenen Geräts für geraet_einstellen
        "regler": {k: v for k, v in {
            "weckwort_empfindlichkeit": eigene_mit("select", r"weckwort|empfindlich"),
            "mikrofon_verstaerkung": eigene_mit("number", r"weckwort.?verst"),
            "lautstaerke": eigene_mit("media_player", "."),
            "helligkeit": eigene_mit("light", r"helligkeit"),
            "bildschirmschoner": eigene_mit("switch", r"bildschirmschoner"),
            "weiterhoeren": eigene_mit("switch", r"weiterh"),
            "bild_gedreht": eigene_mit("switch", r"gedreht"),
        }.items() if v},
        "geraet_entitaeten": sorted(eigene),
        "personen": personen,
        "personen_namen": [_name(z) for z in nach_domain.get("person", [])],
        "besitzer": _name(besitzer).split()[0] if besitzer is not None and not _name(besitzer).startswith("person.") else "",
        "handy": handy,
        "kalender": kalender,
        "kalender_schreiben": beschreibbar[0]["entity_id"] if beschreibbar else "",
        "todo_entity": todo,
        "todo_merkmale": _merkmale(listen[todo]) if todo else 0,
        "klingel": klingel,
        "klingel_kamera": klingel_kamera,
        "kameras": kameras,
        "wetter": wetter[0] if wetter else "",
        "zigbee_schalter": zigbee if "mqtt" in dienst else "",
        "zeitzone": str(config.get("time_zone") or ""),
        "land": str(config.get("country") or ""),
    }


async def _geraet_entitaeten(ha, entity_id: str) -> list[str]:
    """Alle Entitäten desselben Geräts (unabhängig davon, wie sie umbenannt wurden)."""
    if not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", entity_id or ""):
        return []
    try:
        text = await ha.vorlage("{%% set d = device_id('%s') %%}{{ device_entities(d) | join(',') if d else '' }}" % entity_id)
        return [t.strip() for t in text.split(",") if "." in t]
    except Exception as fehler:  # noqa: BLE001 – nur ein Zusatz, Namen genügen meistens
        log.debug("Geräte-Entitäten nicht ermittelbar: %s", fehler)
        return []


async def erkennen(ha, einstellungen: dict) -> dict:
    """Fragt Home Assistant ab. Wirft eine Ausnahme, wenn HA nicht erreichbar ist (alte Werte bleiben dann gültig)."""
    zustaende = await ha.get("/states")
    dienste = await ha.get("/services")
    config = await ha.get("/config")
    besitzer_id = ""
    try:
        for benutzer in await ha.ws({"type": "config/auth/list"}):
            if benutzer.get("is_owner"):
                besitzer_id = benutzer.get("id") or ""
    except Exception as fehler:  # noqa: BLE001
        log.debug("Besitzer nicht ermittelbar: %s", fehler)
    erst = auswerten(zustaende, dienste, config, einstellungen, besitzer_id=besitzer_id)
    eigene = await _geraet_entitaeten(ha, erst["satellit"]) if erst["satellit"] else []
    klingel = await _geraet_entitaeten(ha, erst["klingel"]) if erst["klingel"] else []
    return auswerten(zustaende, dienste, config, einstellungen, eigene, besitzer_id, klingel)


async def bereiche(ha) -> dict[str, str]:
    """entity_id -> Raumname, damit „Licht im Wohnzimmer“ auch gefunden wird, wenn der Raum nicht im Namen steht."""
    text = await ha.vorlage("{% for a in areas() %}{% for e in area_entities(a) %}{{ e }}|{{ area_name(a) }}\n"
                            "{% endfor %}{% endfor %}")
    aus = {}
    for zeile in text.splitlines():
        eid, _, raum = zeile.strip().partition("|")
        if eid and raum:
            aus[eid] = raum
    return aus
