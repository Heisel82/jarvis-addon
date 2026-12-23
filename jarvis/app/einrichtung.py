"""Selbsteinrichtung von Jarvis in Home Assistant (Hintergrundaufgabe + Einrichtungsseite).

Einbinden: `einrichtung.anbinden(app, gehirn)`. Alles ist wiederholbar: Jeder Durchlauf prüft den Ist-Zustand und
holt nur nach, was fehlt. Was der Nutzer von Hand geändert hat, bleibt unangetastet (Vergleich mit dem „Merker“ =
den Werten, die Jarvis selbst zuletzt gesetzt hat). Schlüssel stehen nie in Status, Diagnose oder Protokoll.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import time
from datetime import datetime
from pathlib import Path

import aiohttp
from aiohttp import web

import umgebung

log = logging.getLogger("jarvis")

DOMAIN = "jarvis_gehirn"
QUELLE = Path(__file__).parent / "custom_components" / DOMAIN
WEB = Path(__file__).parent / "web"
GEHIRN_PORT = 8781
CLAUDE_MODELLE = "https://api.anthropic.com/v1/models?limit=1"      # listet nur Modelle auf, kostet nichts
ERLAUBTE_ABSENDER = {"172.30.32.2", "127.0.0.1", "::1"}             # Ingress des Supervisors, lokaler Test
TESTSATZ = "Hallo Jarvis, bitte sag mir in einem kurzen Satz, ob du mich verstehst."
AUFGABENLISTE = "Meine Aufgaben"
ASSISTENT = "Jarvis"
DISPLAY_TEXT_MAX = 120

# Dieselben Sprungziele wie my.home-assistant.io, aber direkt im eigenen Home Assistant: my.home-assistant.io würde
# beim ersten Mal nach der Adresse der eigenen Installation fragen, und für die Cloud-Seite kennt es kein Ziel.
LINK = "/_my_redirect/"
LINK_CLOUD = {"text": "Home Assistant Cloud öffnen", "url": "/config/cloud"}
LINK_WHISPER = {"text": "Whisper öffnen (versteht Sie)", "url": LINK + "supervisor_addon?addon=core_whisper"}
LINK_PIPER = {"text": "Piper öffnen (spricht)", "url": LINK + "supervisor_addon?addon=core_piper"}
LINK_GERAETE = {"text": "Geräte & Dienste öffnen", "url": LINK + "integrations"}
LINK_ASSISTENTEN = {"text": "Sprachassistenten öffnen", "url": LINK + "voice_assistants"}

OFFEN, ERLEDIGT, FEHLER = "offen", "erledigt", "fehler"
LESE_ABSTAND = 300                       # Sekunden: so lange gilt die eingelesene Geräte- und Diensteliste im Leerlauf

SCHRITTE = (                            # Reihenfolge = Reihenfolge auf der Seite
    ("verbindung", "Verbindung zu Home Assistant"),
    ("geraet", "Jarvis-Gerät aufnehmen"),
    ("schluessel", "Zugang zur künstlichen Intelligenz"),
    ("integration", "Jarvis in Home Assistant einbauen"),
    ("eintrag", "Jarvis mit Home Assistant verbinden"),
    ("todo", "Aufgabenliste"),
    ("assistent", "Hören und Sprechen"),
    ("zuweisung", "Gerät und Assistent verbinden"),
    ("test", "Erster Testsatz"),
)


class HaFehler(Exception):
    """Home Assistant hat geantwortet, aber abgelehnt."""

    def __init__(self, code: str, text: str = ""):
        super().__init__(f"{code}: {text}" if text else code)
        self.code = code
        self.text = text


class HaWeg(Exception):
    """Home Assistant ist gerade nicht erreichbar (z. B. während eines Neustarts)."""


# ------------------------------------------------------------------ Geheimnisse
def schwaerzen(text) -> str:
    """Entfernt alles, was ein Schlüssel oder Token sein könnte."""
    text = str(text)
    for wert in (umgebung.schluessel("anthropic"), umgebung.schluessel("elevenlabs"), umgebung.ha_token()):
        if wert and len(wert) >= 6:
            text = text.replace(wert, "[entfernt]")
    text = re.sub(r"\bsk[-_][A-Za-z0-9_\-]{6,}", "[entfernt]", text)
    text = re.sub(r"\beyJ[A-Za-z0-9_\-.]{20,}", "[entfernt]", text)
    text = re.sub(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{43}=", "[entfernt]", text)      # Gerätecode
    return re.sub(r"(?i)\bbearer\s+\S+", "Bearer [entfernt]", text)


# ------------------------------------------------------------------ Zugang zu Home Assistant
class HaZugang:
    """Eine WebSocket-Verbindung je Durchlauf plus REST, beides über den Supervisor."""

    def __init__(self, sitzung: aiohttp.ClientSession):
        self._sitzung = sitzung
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._id = 0

    async def __aenter__(self) -> "HaZugang":
        try:
            self._ws = await self._sitzung.ws_connect(
                umgebung.HA_WS, max_msg_size=0,
                timeout=aiohttp.ClientWSTimeout(ws_close=3))
            async with asyncio.timeout(15):
                erste = await self._ws.receive_json()
                if erste.get("type") == "auth_required":
                    await self._ws.send_json({"type": "auth", "access_token": umgebung.ha_token()})
                    erste = await self._ws.receive_json()
            if erste.get("type") != "auth_ok":
                raise HaFehler("auth", "Zugang abgelehnt")
        except HaFehler:
            await self.__aexit__()
            raise
        except (aiohttp.ClientError, TimeoutError, OSError, TypeError, ValueError) as fehler:
            await self.__aexit__()
            raise HaWeg(type(fehler).__name__) from fehler
        return self

    async def __aexit__(self, *_) -> None:
        if self._ws is not None and not self._ws.closed:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def ws(self, typ: str, zeit: float = 20, **daten):
        self._id += 1
        nummer = self._id
        try:
            async with asyncio.timeout(zeit):
                await self._ws.send_json({"id": nummer, "type": typ, **daten})
                while True:
                    m = await self._ws.receive()
                    if m.type != aiohttp.WSMsgType.TEXT:
                        raise HaWeg("Verbindung getrennt")
                    antwort = json.loads(m.data)
                    if antwort.get("id") == nummer and antwort.get("type") == "result":
                        break
        except (aiohttp.ClientError, TimeoutError, OSError) as fehler:
            raise HaWeg(type(fehler).__name__) from fehler
        if not antwort.get("success"):
            f = antwort.get("error") or {}
            raise HaFehler(str(f.get("code") or "unbekannt"), str(f.get("message") or ""))
        return antwort.get("result")

    async def dienst(self, domain: str, name: str, daten: dict | None = None, antwort: bool = False,
                     zeit: float = 20):
        r = await self.ws("call_service", zeit=zeit, domain=domain, service=name, service_data=daten or {},
                          **({"return_response": True} if antwort else {}))
        return (r or {}).get("response")

    async def rest(self, methode: str, pfad: str, daten: dict | None = None):
        try:
            async with self._sitzung.request(
                methode, umgebung.HA_REST + pfad, json=daten,
                headers={"Authorization": "Bearer " + umgebung.ha_token()},
                timeout=aiohttp.ClientTimeout(total=40),
            ) as r:
                text = await r.text()
                if r.status in (502, 503, 504):
                    raise HaWeg(f"HTTP {r.status}")
                if r.status >= 400:
                    raise HaFehler(str(r.status), text[:300])
                return json.loads(text) if text else None
        except (aiohttp.ClientError, TimeoutError, OSError) as fehler:
            raise HaWeg(type(fehler).__name__) from fehler
        except ValueError as fehler:
            raise HaFehler("antwort", "unverständliche Antwort") from fehler

    async def zustand(self, entity_id: str) -> dict | None:
        try:
            return await self.rest("GET", f"/states/{entity_id}")
        except HaFehler as fehler:
            if fehler.code == "404":
                return None
            raise


# ------------------------------------------------------------------ reine Auswahlfunktionen
def praefix_finden(dienste: dict, bisher: str = "") -> str:
    ende = "_zeige_karte"
    alle = sorted(d[: -len(ende)] for d in dienste.get("esphome", {}) if d.endswith(ende) and d != ende)
    if bisher in alle:
        return bisher
    return next((p for p in alle if p == "jarvis"), "") or \
        next((p for p in alle if p.startswith("jarvis")), "") or (alle[0] if alle else "")


def _slug(text: str) -> str:
    text = text.lower()
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ß", "ss")):
        text = text.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def satellit_finden(entitaeten: list[dict], geraete: list[dict], praefix: str) -> dict | None:
    """Der Sprach-Satellit, der zum Gerät mit diesem Präfix gehört."""
    alle = [e for e in entitaeten if e.get("platform") == "esphome" and e["entity_id"].startswith("assist_satellite.")]
    namen = {g["id"]: {_slug(str(g.get("name") or "")), _slug(str(g.get("name_by_user") or ""))} for g in geraete}
    for e in alle:
        if praefix in namen.get(e.get("device_id"), ()):
            return e
    for e in alle:
        if e["entity_id"].split(".", 1)[1].startswith(praefix):
            return e
    return alle[0] if len(alle) == 1 else None


STT_RANG = {"cloud": 0, "elevenlabs": 1, "wyoming": 3}
TTS_RANG = {"elevenlabs": 0, "cloud": 1, "wyoming": 3, "google_translate": 9}


def maschinen_ordnen(anbieter: list[dict], plattformen: dict[str, str], cloud_aktiv: bool, rang: dict) -> list[dict]:
    """Verfügbare deutsche Hör-/Sprechdienste, der beste zuerst."""
    liste = []
    for a in anbieter:
        sprachen = a.get("supported_languages") or []
        if not sprachen or a.get("deprecated"):
            continue
        kennung = a["engine_id"]
        plattform = plattformen.get(kennung, kennung)
        if plattform == "cloud" and not cloud_aktiv:
            continue
        wert = rang.get(plattform, 5)
        if "phrase" in kennung:            # Speech-to-Phrase versteht nur feste Sätze
            wert = 8
        sprache = next((s for s in ("de-DE", "de_DE", "de") if s in sprachen), sprachen[0])
        liste.append({"engine": kennung, "sprache": sprache, "plattform": plattform, "rang": wert})
    return sorted(liste, key=lambda m: (m["rang"], m["engine"]))


def stimme_waehlen(plattform: str, stimmen: list[dict] | None) -> str | None:
    """Eine ruhige Männerstimme, wenn wir eine kennen; sonst None = Standardstimme des Anbieters."""
    kennungen = [str(s.get("voice_id")) for s in stimmen or []]
    wunsch = {"cloud": ("ConradNeural", "KlausNeural", "ChristophNeural"),
              "wyoming": ("de_DE-thorsten-high", "de_DE-thorsten-medium")}.get(plattform, ())
    return next((w for w in wunsch if w in kennungen), None)


NAMEN_DIENSTE = {"cloud": "Home Assistant Cloud", "elevenlabs": "ElevenLabs", "wyoming": "Whisper/Piper (lokal)",
                 "google_translate": "Google Übersetzer"}


def _dienstname(kennung: str | None, plattformen: dict[str, str]) -> str:
    plattform = plattformen.get(kennung or "", kennung or "")
    return NAMEN_DIENSTE.get(plattform, plattform or "keiner")


# ------------------------------------------------------------------ Einrichtung
class Einrichtung:
    def __init__(self, gehirn, ha_ordner: Path | None = None):
        self.gehirn = gehirn
        self.ha_ordner = ha_ordner or Path(os.environ.get("JARVIS_HA_KONFIG") or "/homeassistant")
        self.datei = umgebung.DATEN / "einrichtung.json"
        self._sitzung: aiohttp.ClientSession | None = None
        self._lauf_sperre = asyncio.Lock()
        self._test_sperre = asyncio.Lock()
        self._wecker = asyncio.Event()
        self._aufgabe: asyncio.Task | None = None
        self._start = time.monotonic()
        self._letzter_besuch = 0.0
        self._bald = False                       # nächster Durchlauf schon in wenigen Sekunden
        self._frisch = True                      # nächster Durchlauf liest Geräte und Dienste neu statt aus dem Speicher
        self._lese_speicher: tuple[float, dict] | None = None
        self._neustart_seit = 0.0
        self._schluessel_geprueft: tuple[str, str, float] | None = None    # (Schlüssel, Ergebnis, Zeit) nur im RAM
        self._leerer_schluessel: str | None = None   # Schlüssel, dessen Guthaben aufgebraucht ist (nur im RAM)
        self._display_zuletzt: tuple | None = None
        self._ha_version = ""
        self.gelesen: dict = {}                  # Zwischenergebnisse eines Durchlaufs
        gespeichert = self._laden()
        self.merker: dict = gespeichert.get("merker") or {}
        alte = gespeichert.get("schritte") or {}
        self.schritte = {k: self._leer(k) for k, _ in SCHRITTE}
        for k, s in alte.items():
            if k in self.schritte and isinstance(s, dict) and s.get("status") in (OFFEN, ERLEDIGT, FEHLER):
                self.schritte[k].update({f: s[f] for f in self._leer(k) if type(s.get(f)) is type(self.schritte[k][f])})

    # ---- Speicher
    @staticmethod
    def _leer(kennung: str) -> dict:
        return {"status": OFFEN, "text": "Wird gleich geprüft.", "tun": "", "knoepfe": [], "links": [], "technik": ""}

    def _laden(self) -> dict:
        try:
            wert = json.loads(self.datei.read_text(encoding="utf-8"))
            return wert if isinstance(wert, dict) else {}
        except (OSError, ValueError):
            return {}

    def _speichern(self) -> None:
        inhalt = json.dumps({"merker": self.merker, "schritte": self.schritte}, ensure_ascii=False, indent=1)
        try:
            if self.datei.exists() and self.datei.read_text(encoding="utf-8") == inhalt:
                return
            self.datei.parent.mkdir(parents=True, exist_ok=True)
            neben = self.datei.with_name(self.datei.name + ".neu")
            neben.write_text(inhalt, encoding="utf-8")
            os.replace(neben, self.datei)
        except OSError as fehler:
            log.warning("Einrichtungsstand nicht speicherbar: %s", type(fehler).__name__)

    def _setze(self, kennung: str, status: str, text: str, tun: str = "", knoepfe=(), links=(), technik="") -> None:
        alt = self.schritte[kennung]["status"]
        self.schritte[kennung] = {"status": status, "text": schwaerzen(text), "tun": schwaerzen(tun),
                                  "knoepfe": list(knoepfe), "links": list(links), "technik": schwaerzen(technik)[:300]}
        if alt != status:
            log.info("Einrichtung – %s: %s", dict(SCHRITTE)[kennung], status)

    def _warten(self, kennung: str, worauf: str) -> None:
        self._setze(kennung, OFFEN, f"Kommt von selbst an die Reihe, sobald „{worauf}“ erledigt ist.")

    def erledigt(self, kennung: str) -> bool:
        return self.schritte[kennung]["status"] == ERLEDIGT

    @property
    def fertig(self) -> bool:
        return all(self.erledigt(k) for k, _ in SCHRITTE)

    def sitzung(self) -> aiohttp.ClientSession:
        if self._sitzung is None or self._sitzung.closed:
            self._sitzung = aiohttp.ClientSession()
        return self._sitzung

    # ---- Hintergrund
    async def starten(self) -> None:
        self._aufgabe = asyncio.create_task(self._schleife(), name="jarvis-einrichtung")

    async def beenden(self) -> None:
        if self._aufgabe:
            self._aufgabe.cancel()
            await asyncio.gather(self._aufgabe, return_exceptions=True)
        if self._sitzung and not self._sitzung.closed:
            await self._sitzung.close()

    def _pause(self) -> float:
        if self._bald or not self.erledigt("verbindung"):
            return 10
        if self.fertig:
            return 600
        jetzt = time.monotonic()
        aktiv = jetzt - self._start < 1800 or (self._letzter_besuch and jetzt - self._letzter_besuch < 600)
        return 60 if aktiv else 300

    async def _schleife(self) -> None:
        while True:
            try:
                await self.lauf()
            except asyncio.CancelledError:
                raise
            except Exception as fehler:  # noqa: BLE001 - die Einrichtung darf das Gehirn nie mitreißen
                log.error("Einrichtung unterbrochen: %s", schwaerzen(f"{type(fehler).__name__}: {fehler}"))
            self._wecker.clear()
            try:
                async with asyncio.timeout(self._pause()):
                    await self._wecker.wait()
                self._frisch = True              # jemand hat auf der Seite etwas gedrückt
            except TimeoutError:
                pass

    async def lauf(self) -> None:
        """Ein vollständiger Durchlauf über alle Schritte."""
        async with self._lauf_sperre:
            if self._bald:
                self._frisch = True              # es ist gerade etwas im Gange: nicht aus dem Speicher lesen
            self._bald = False
            try:
                async with HaZugang(self.sitzung()) as ha:
                    if not self.erledigt("verbindung"):
                        self._frisch = True      # Home Assistant war weg (Neustart): danach ist alles neu zu lesen
                    if await self._s_verbindung(ha):
                        await self._alle_schritte(ha)
            except (HaWeg, HaFehler) as fehler:
                self._verbindung_weg(fehler)
            finally:
                self._speichern()

    def _verbindung_weg(self, fehler: Exception) -> None:
        self._display_zuletzt = None             # nach einem HA-Neustart braucht das Gerät den Stand erneut
        if self._neustart_seit and time.monotonic() - self._neustart_seit < 600:
            self._setze("verbindung", OFFEN, "Home Assistant startet gerade neu. Das dauert meist zwei bis fünf Minuten.",
                        "Bitte einfach warten, diese Seite macht von selbst weiter.", technik=str(fehler))
        elif isinstance(fehler, HaFehler) and fehler.code in ("auth", "401", "403"):
            self._setze("verbindung", FEHLER, "Home Assistant lässt Jarvis nicht herein.",
                        "Öffnen Sie Einstellungen → Apps (früher „Add-ons“) → Jarvis und drücken Sie „Neu starten“.", ["pruefen"],
                        technik=str(fehler))
        else:
            self._setze("verbindung", FEHLER, "Home Assistant antwortet gerade nicht.",
                        "Warten Sie fünf Minuten. Bleibt es so, starten Sie Home Assistant neu "
                        "(Einstellungen → System → oben rechts der Ein/Aus-Knopf).", ["pruefen"], technik=str(fehler))

    async def _alle_schritte(self, ha: HaZugang) -> None:
        self.gelesen = {}
        await self._einlesen(ha, frisch=self._frisch)
        self._frisch = False
        vorher = {k: v.get("status") for k, v in self.schritte.items()}
        for kennung, funktion in (
            ("geraet", self._s_geraet), ("schluessel", self._s_schluessel), ("integration", self._s_integration),
            ("eintrag", self._s_eintrag), ("todo", self._s_todo), ("assistent", self._s_assistent),
            ("zuweisung", self._s_zuweisung), ("test", self._s_test),
        ):
            try:
                await funktion(ha)
            except HaWeg:
                raise
            except Exception as fehler:  # noqa: BLE001 - ein Schritt darf die anderen nicht aufhalten
                technik = f"{type(fehler).__name__}: {fehler}"
                log.warning("Einrichtung – %s fehlgeschlagen: %s", dict(SCHRITTE)[kennung], schwaerzen(technik))
                self._setze(kennung, FEHLER, "Das hat noch nicht geklappt. Jarvis versucht es von selbst noch einmal.",
                            "Bleibt es länger als zehn Minuten rot: unten auf „Diagnose kopieren“ drücken und den Text "
                            "verschicken.", ["pruefen"], technik=technik)
        if self.fertig:
            self.merker["einmal_fertig"] = True
        # Hat sich etwas bewegt oder soll es gleich weitergehen, beim nächsten Mal wieder frisch lesen
        if self._bald or vorher != {k: v.get("status") for k, v in self.schritte.items()}:
            self._frisch = True
        await self._display(ha)

    async def _einlesen(self, ha: HaZugang, frisch: bool = True) -> None:
        """Liest Geräte, Entitäten und Dienste. Das sind in großen Häusern mehrere Megabyte und kostet Home Assistant
        spürbar Rechenzeit: im Leerlauf (frisch=False) deshalb höchstens alle fünf Minuten neu holen."""
        g = self.gelesen
        alt = self._lese_speicher
        if not frisch and alt and time.monotonic() - alt[0] < LESE_ABSTAND:
            g.update(alt[1])
        else:
            g["entitaeten"] = await ha.ws("config/entity_registry/list") or []
            g["geraete"] = await ha.ws("config/device_registry/list") or []
            g["dienste"] = await ha.ws("get_services") or {}
            self._lese_speicher = (time.monotonic(), {k: g[k] for k in ("entitaeten", "geraete", "dienste")})
        g["plattform"] = {e["entity_id"]: e.get("platform") for e in g["entitaeten"]}

    # ---- a) Verbindung
    async def _s_verbindung(self, ha: HaZugang) -> bool:
        konfig = await ha.ws("get_config") or {}
        self._ha_version = str(konfig.get("version") or "")
        if konfig.get("state") not in (None, "RUNNING"):
            self._setze("verbindung", OFFEN, "Home Assistant startet gerade noch.",
                        "Bitte einfach warten, diese Seite macht von selbst weiter.")
            return False
        self._neustart_seit = 0.0
        if konfig.get("recovery_mode") or konfig.get("safe_mode"):
            self._setze("verbindung", FEHLER, "Home Assistant läuft gerade im Notbetrieb. Darin ist Jarvis abgeschaltet.",
                        "Starten Sie Home Assistant neu: Einstellungen → System → oben rechts der Ein/Aus-Knopf.",
                        ["pruefen"])
            return False
        self._setze("verbindung", ERLEDIGT, "Jarvis ist mit Home Assistant verbunden.")
        return True

    # ---- b) Gerät
    @staticmethod
    def _entdeckt(fluesse: list[dict]) -> dict | None:
        for f in fluesse:
            if f.get("handler") == "esphome":
                platzhalter = (f.get("context") or {}).get("title_placeholders") or {}
                if "jarvis" in str(platzhalter.get("name") or "").lower():
                    return f
        return None

    async def _s_geraet(self, ha: HaZugang) -> None:
        g = self.gelesen
        praefix = praefix_finden(g["dienste"], umgebung.einstellungen().get("geraete_praefix") or "")
        satellit = satellit_finden(g["entitaeten"], g["geraete"], praefix) if praefix else None
        g["praefix"], g["satellit"] = praefix, satellit
        g["online"] = False
        if satellit:
            umgebung.einstellung_setzen("geraete_praefix", praefix)
            zustand = await ha.zustand(satellit["entity_id"])
            if zustand and zustand.get("state") != "unavailable":
                g["online"] = True
                self._setze("geraet", ERLEDIGT, "Das Jarvis-Gerät ist aufgenommen und erreichbar.")
            else:
                self._setze("geraet", FEHLER, "Das Jarvis-Gerät ist aufgenommen, antwortet aber gerade nicht.",
                            "Ziehen Sie den Stecker des Geräts, warten Sie zehn Sekunden und stecken Sie ihn wieder ein. "
                            "Nach einer Minute sollte es wieder da sein.", ["pruefen"])
            return
        if praefix:
            self._setze("geraet", OFFEN, "Das Gerät meldet sich gerade an.", "Bitte einen Moment warten.")
            self._bald = True
            return
        fluss = self._entdeckt(await ha.ws("config_entries/flow/progress") or [])
        if fluss and fluss.get("step_id") == "encryption_key":
            self._setze("geraet", OFFEN, "Ihr Jarvis-Gerät wurde gefunden. Es fragt noch nach seinem Gerätecode.",
                        "Der Code steht auf dem Bildschirm des Geräts. Tippen Sie ihn hier genau ab (Groß- und "
                        "Kleinschreibung beachten) oder scannen Sie dort den QR-Code mit dem Handy und fügen Sie den Text "
                        "ein.", ["geraetecode"])
        elif fluss:
            self._setze("geraet", OFFEN, "Ihr Jarvis-Gerät wurde im Heimnetz gefunden.",
                        "Drücken Sie auf „Gerät aufnehmen“.", ["geraet_aufnehmen"])
        else:
            self._setze("geraet", OFFEN, "Das Jarvis-Gerät wurde noch nicht gefunden.",
                        "Stecken Sie das Gerät ein und folgen Sie den Schritten auf seinem Bildschirm, bis es mit Ihrem "
                        "WLAN verbunden ist. Es muss dasselbe WLAN sein, in dem auch Home Assistant ist. Danach "
                        "erscheint hier ein Knopf zum Aufnehmen.", ["pruefen"], [LINK_GERAETE])

    async def geraet_aufnehmen(self) -> str:
        async with self._lauf_sperre, HaZugang(self.sitzung()) as ha:
            fluss = self._entdeckt(await ha.ws("config_entries/flow/progress") or [])
            if not fluss:
                return "Das Gerät wird gerade nicht gefunden. Bitte prüfen Sie, ob es eingesteckt und im WLAN ist."
            r = {"type": "form", "step_id": "encryption_key"} if fluss.get("step_id") == "encryption_key" else \
                await ha.rest("POST", f"/config/config_entries/flow/{fluss['flow_id']}", {}) or {}
            if r.get("step_id") == "encryption_key":
                self.gelesen = {}
                await self._einlesen(ha)
                await self._s_geraet(ha)         # zeigt jetzt das Feld für den Code
                return "Bitte geben Sie jetzt den Gerätecode ein, der auf dem Bildschirm des Geräts steht."
        return self._aufnahme_ergebnis(r)

    async def geraetecode(self, code: str) -> tuple[bool, str]:
        code = re.sub(r"[\s\-]+", "", code or "")     # das Display zeigt den Code in Gruppen
        if not re.fullmatch(r"[A-Za-z0-9+/]{43}=", code):
            return False, (f"Der Code hat 44 Zeichen und endet mit „=“. Eingegeben sind {len(code)} Zeichen. Bitte vergleichen "
                           "Sie ihn noch einmal mit dem Bildschirm des Geräts.")
        async with self._lauf_sperre, HaZugang(self.sitzung()) as ha:
            fluss = self._entdeckt(await ha.ws("config_entries/flow/progress") or [])
            if not fluss or fluss.get("step_id") != "encryption_key":
                return False, "Das Gerät wartet gerade nicht auf den Code. Drücken Sie auf „Erneut prüfen“."
            r = await ha.rest("POST", f"/config/config_entries/flow/{fluss['flow_id']}", {"noise_psk": code}) or {}
        fehler = (r.get("errors") or {}).get("base")
        if fehler == "invalid_psk":
            return False, "Der Code stimmt nicht. Bitte vergleichen Sie jedes Zeichen, auch Groß- und Kleinbuchstaben."
        if fehler:
            return False, "Das Gerät war gerade nicht erreichbar. Bitte drücken Sie in einer Minute noch einmal."
        text = self._aufnahme_ergebnis(r)
        self._wecker.set()
        return True, text

    def _aufnahme_ergebnis(self, r: dict) -> str:
        self._bald = True
        if r.get("type") == "create_entry" or r.get("reason") == "already_configured":
            return "Das Gerät wird aufgenommen. In wenigen Sekunden erscheint oben ein Haken."
        log.warning("Gerät nicht aufgenommen: %s", schwaerzen(
            {k: r.get(k) for k in ("type", "step_id", "reason", "errors")}))
        return ("Home Assistant möchte noch etwas wissen. Öffnen Sie Einstellungen → Geräte & Dienste. Dort steht "
                "„Jarvis“ unter „Entdeckt“. Drücken Sie auf „Hinzufügen“ und folgen Sie den Fragen.")

    # ---- c) Schlüssel
    async def _claude_pruefen(self, schluessel: str) -> str:
        """„ok“, „ungueltig“ oder „unklar“ (kein Internet, Störung). Kostet nichts."""
        try:
            async with self.sitzung().get(
                CLAUDE_MODELLE, headers={"x-api-key": schluessel, "anthropic-version": "2023-06-01"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as r:
                if r.status == 200:
                    return "ok"
                return "ungueltig" if r.status in (401, 403) else "unklar"
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
            return "unklar"

    async def _schluessel_zustand(self, schluessel: str) -> str:
        g = self._schluessel_geprueft
        if g and g[0] == schluessel and time.monotonic() - g[2] < (86400 if g[1] == "ok" else 240):
            return g[1]
        ergebnis = await self._claude_pruefen(schluessel)
        self._schluessel_geprueft = (schluessel, ergebnis, time.monotonic())
        return ergebnis

    async def _starter_holen(self, ha: HaZugang) -> str | None:
        """Fragt das Gerät. Die Antwort einer Aktion wird von Home Assistant nirgends gespeichert (anders als Ereignisse)."""
        name = f"{self.gelesen.get('praefix')}_starterschluessel_senden"
        if not self.gelesen.get("online") or name not in self.gelesen["dienste"].get("esphome", {}):
            return None
        antwort = await ha.dienst("esphome", name, antwort=True)
        wert = (antwort or {}).get("schluessel")
        return wert.strip() or None if isinstance(wert, str) else None

    def schluessel_text(self) -> str:
        wert = umgebung.schluessel("anthropic")
        if not wert:
            return "Es ist noch kein Schlüssel vorhanden."
        if umgebung.einstellungen().get("schluessel_herkunft") == "starter":
            return "Starter-Schlüssel aktiv."
        return f"Eigener Schlüssel aktiv, endet auf …{wert[-4:]}."

    async def _s_schluessel(self, ha: HaZugang) -> None:
        wert = umgebung.schluessel("anthropic")
        if not wert:
            wert = await self._starter_holen(ha)
            if wert:
                umgebung.schluessel_setzen("anthropic", wert)
                umgebung.einstellung_setzen("schluessel_herkunft", "starter")
                log.info("Starter-Schlüssel vom Gerät übernommen.")
        if not wert:
            self._setze("schluessel", OFFEN, "Es ist noch kein Schlüssel vorhanden.",
                        "Sobald das Jarvis-Gerät aufgenommen ist, holt Jarvis seinen Starter-Schlüssel von selbst. "
                        "Sie können weiter unten auch gleich einen eigenen Schlüssel eintragen.")
            return
        ergebnis = await self._schluessel_zustand(wert)
        starter = umgebung.einstellungen().get("schluessel_herkunft") == "starter"
        # Aufgebrauchtes Guthaben zeigt sich erst bei echten Fragen; das Gehirn merkt es sich.
        if getattr(self.gehirn, "letzter_fehler", None) == "guthaben":
            self._leerer_schluessel = self._leerer_schluessel or wert
        else:
            self._leerer_schluessel = None
        if wert == self._leerer_schluessel:
            self._setze("schluessel", FEHLER,
                        "Das Starter-Guthaben ist aufgebraucht." if starter else "Das Guthaben Ihres Schlüssels ist aufgebraucht.",
                        "Tragen Sie weiter unten einen eigenen Schlüssel ein." if starter else
                        "Laden Sie es auf platform.claude.com unter „Billing“ wieder auf und schicken Sie dann den Testsatz.",
                        ["test"])
        elif ergebnis == "ungueltig":
            self._setze("schluessel", FEHLER,
                        "Der Starter-Schlüssel gilt nicht mehr." if starter else "Ihr Schlüssel wird nicht angenommen.",
                        "Tragen Sie weiter unten einen eigenen neuen Schlüssel ein. Dort steht auch, wie Sie ihn bekommen.",
                        ["pruefen"] if starter else ["pruefen", "starter"])
        elif ergebnis == "ok":
            self._setze("schluessel", ERLEDIGT, "Starter-Schlüssel aktiv. Er ist für den Anfang gedacht; bitte tragen "
                        "Sie in den nächsten Tagen weiter unten einen eigenen ein." if starter
                        else "Ihr eigener Schlüssel ist aktiv.")
        else:
            self._setze("schluessel", FEHLER, "Der Schlüssel konnte gerade nicht geprüft werden.",
                        "Bitte schauen Sie, ob Ihr Internet funktioniert. Jarvis prüft es gleich noch einmal.", ["pruefen"])

    async def schluessel_eintragen(self, wert: str) -> tuple[bool, str]:
        wert = re.sub(r"\s+", "", wert or "")
        if not wert:
            return False, "Das Feld ist noch leer."
        if not re.fullmatch(r"sk-ant-[A-Za-z0-9_\-]{20,300}", wert):
            if wert.startswith("sk-") and not wert.startswith("sk-ant"):
                return False, ("Das ist ein Schlüssel von einem anderen Anbieter (z. B. ChatGPT). Jarvis braucht einen von "
                               "Claude. Er beginnt mit „sk-ant-“.")
            return False, "Das sieht nicht nach einem vollständigen Schlüssel aus. Er beginnt mit „sk-ant-“ und ist sehr lang."
        ergebnis = await self._claude_pruefen(wert)
        if ergebnis == "ungueltig":
            return False, "Claude nimmt diesen Schlüssel nicht an. Bitte kopieren Sie ihn noch einmal vollständig."
        if ergebnis == "unklar":
            return False, "Der Schlüssel konnte gerade nicht geprüft werden. Geht Ihr Internet? Bitte gleich noch einmal versuchen."
        umgebung.schluessel_setzen("anthropic", wert)
        umgebung.einstellung_setzen("schluessel_herkunft", "eigen")
        self._schluessel_geprueft = (wert, "ok", time.monotonic())
        self._setze("schluessel", ERLEDIGT, "Ihr eigener Schlüssel ist aktiv.")
        self._speichern()
        self._wecker.set()
        return True, "Geschafft. Ihr eigener Schlüssel ist geprüft und aktiv."

    async def starter_wieder(self) -> str:
        async with self._lauf_sperre, HaZugang(self.sitzung()) as ha:
            await self._einlesen(ha)
            await self._s_geraet(ha)
            wert = await self._starter_holen(ha)
        if not wert:
            return "Das Gerät hat gerade keinen Starter-Schlüssel geschickt. Ist es eingesteckt und im WLAN?"
        ergebnis = await self._claude_pruefen(wert)
        if ergebnis != "ok":
            return ("Der Starter-Schlüssel gilt nicht mehr. Bitte tragen Sie einen eigenen ein." if ergebnis == "ungueltig"
                    else "Der Schlüssel konnte gerade nicht geprüft werden. Bitte gleich noch einmal versuchen.")
        umgebung.schluessel_setzen("anthropic", wert)
        umgebung.einstellung_setzen("schluessel_herkunft", "starter")
        return "Der Starter-Schlüssel ist wieder aktiv."

    # ---- d) Integration kopieren, Neustart
    async def _hostname(self) -> str:
        wurzel = umgebung.HA_REST.removesuffix("/core/api")
        try:
            async with self.sitzung().get(
                wurzel + "/addons/self/info", headers={"Authorization": "Bearer " + umgebung.ha_token()},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                if r.status == 200:
                    name = ((await r.json()).get("data") or {}).get("hostname")
                    if name:
                        return str(name)
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError, AttributeError):
            pass
        return socket.gethostname()          # der Supervisor setzt ihn auf denselben Namen

    def _kopieren(self, url: str) -> bool:
        """Kopiert nur, was anders ist; manifest.json zuletzt. True, wenn Programmdateien geändert wurden."""
        ziel = self.ha_ordner / "custom_components" / DOMAIN
        dateien = [p for p in QUELLE.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts and p.name != "adresse.json"]
        dateien.sort(key=lambda p: p.name == "manifest.json")
        geaendert = False
        inhalte = [(p.relative_to(QUELLE), p.read_bytes()) for p in dateien]
        inhalte.append((Path("adresse.json"), json.dumps({"url": url}).encode()))
        for rel, inhalt in inhalte:
            d = ziel / rel
            if d.is_file() and d.read_bytes() == inhalt:
                continue
            d.parent.mkdir(parents=True, exist_ok=True)
            neben = d.with_name(d.name + ".neu")
            neben.write_bytes(inhalt)
            os.replace(neben, d)
            geaendert = geaendert or rel.name != "adresse.json"
        return geaendert

    async def _s_integration(self, ha: HaZugang) -> None:
        self.gelesen["integration_laeuft"] = False
        if not self.ha_ordner.is_dir():
            self._setze("integration", FEHLER, "Jarvis kommt nicht an den Ordner von Home Assistant heran.",
                        "Öffnen Sie Einstellungen → Apps (früher „Add-ons“) → Jarvis, drücken Sie „Neu starten“ und prüfen Sie dann erneut.",
                        ["pruefen"])
            return
        url = f"http://{await self._hostname()}:{GEHIRN_PORT}"
        try:
            if await asyncio.to_thread(self._kopieren, url):
                log.info("Integration %s nach Home Assistant kopiert.", DOMAIN)
        except OSError as fehler:
            self._setze("integration", FEHLER, "Jarvis konnte sich nicht in Home Assistant einbauen.",
                        "Vielleicht ist der Speicher voll. Schauen Sie unter Einstellungen → System → Speicher nach und "
                        "prüfen Sie dann erneut.", ["pruefen"], technik=f"{type(fehler).__name__}: {fehler}")
            return
        soll = json.loads((QUELLE / "manifest.json").read_text(encoding="utf-8"))["version"]
        try:
            ist = (await ha.ws("manifest/get", integration=DOMAIN) or {}).get("version")
        except HaFehler:
            ist = None
        # Läuft noch eine ältere Fassung, funktioniert Jarvis damit weiter; erst der Neustart lädt die neue.
        self.gelesen["integration_laeuft"] = ist is not None
        if ist == soll:
            self._setze("integration", ERLEDIGT, "Jarvis ist in Home Assistant eingebaut.")
        elif ist is None:
            self._setze("integration", OFFEN, "Jarvis ist eingebaut. Home Assistant muss einmal neu starten, damit es ihn "
                        "bemerkt.", "Drücken Sie auf „Home Assistant jetzt neu starten“. Licht, Heizung und Automationen "
                        "sind dann für ein paar Minuten nicht über Home Assistant bedienbar.", ["neustart"])
        else:
            self._setze("integration", OFFEN, "Für Jarvis gibt es eine neue Fassung. Sie wird nach einem Neustart von Home "
                        "Assistant aktiv; bis dahin läuft die alte weiter.",
                        "Drücken Sie auf „Home Assistant jetzt neu starten“, wenn es gerade passt.", ["neustart"])

    async def neu_starten(self) -> str:
        async with self._lauf_sperre:
            async with HaZugang(self.sitzung()) as ha:
                self._neustart_seit = time.monotonic()
                try:
                    # Home Assistant prüft dabei zuerst selbst seine Einstellungen und lehnt bei Fehlern ab.
                    await ha.dienst("homeassistant", "restart", zeit=90)
                except HaWeg:
                    pass                      # normal: Home Assistant legt beim Neustart auf
                except HaFehler as fehler:
                    self._neustart_seit = 0.0
                    log.warning("Neustart abgelehnt: %s", schwaerzen(fehler))
                    return ("Home Assistant möchte nicht neu starten, weil in seinen Einstellungen ein Fehler steckt. Bitte "
                            "drücken Sie unten „Diagnose kopieren“ und schicken Sie den Text. Meldung: "
                            + schwaerzen(fehler.text)[:200])
            self._setze("verbindung", OFFEN, "Home Assistant startet gerade neu. Das dauert meist zwei bis fünf Minuten.",
                        "Bitte einfach warten, diese Seite macht von selbst weiter.")
        self._bald = True
        return "Home Assistant startet neu. Bitte zwei bis fünf Minuten warten, hier geht es von selbst weiter."

    # ---- e) Konfigurationseintrag
    async def _s_eintrag(self, ha: HaZugang) -> None:
        g = self.gelesen
        g["agent"] = None
        if not g.get("integration_laeuft"):
            self._warten("eintrag", dict(SCHRITTE)["integration"])
            return
        eintraege = await ha.ws("config_entries/get", domain=DOMAIN) or []
        if not eintraege:
            r = await ha.rest("POST", "/config/config_entries/flow", {"handler": DOMAIN}) or {}
            if r.get("type") == "form":
                r = await ha.rest("POST", f"/config/config_entries/flow/{r['flow_id']}", {}) or {}
            if r.get("type") != "create_entry":
                raise HaFehler("eintrag", str({k: r.get(k) for k in ("type", "step_id", "reason", "errors")}))
            g["entitaeten"] = await ha.ws("config/entity_registry/list") or []
            g["plattform"] = {e["entity_id"]: e.get("platform") for e in g["entitaeten"]}
            eintraege = await ha.ws("config_entries/get", domain=DOMAIN) or []
        e = eintraege[0] if eintraege else {}
        if e.get("disabled_by"):
            self._setze("eintrag", FEHLER, "„Jarvis Gehirn“ wurde in Home Assistant ausgeschaltet.",
                        "Öffnen Sie Einstellungen → Geräte & Dienste → Jarvis Gehirn und schalten Sie es wieder ein.",
                        ["pruefen"], [LINK_GERAETE])
            return
        if e.get("state") != "loaded":
            if e.get("state") in ("setup_error", "not_loaded", "setup_retry") and e.get("entry_id"):
                await ha.rest("POST", f"/config/config_entries/entry/{e['entry_id']}/reload")
            self._bald = True
            self._setze("eintrag", OFFEN, "Die Verbindung wird gerade hergestellt.", "Bitte einen Moment warten.",
                        technik=f"state={e.get('state')}")
            return
        agent = next((x for x in g["entitaeten"]
                      if x.get("platform") == DOMAIN and x["entity_id"].startswith("conversation.")), None)
        if agent is None:
            self._bald = True
            self._setze("eintrag", OFFEN, "Die Verbindung wird gerade hergestellt.", "Bitte einen Moment warten.")
            return
        if agent.get("disabled_by"):
            self._setze("eintrag", FEHLER, "Der Gesprächspartner „Jarvis Gehirn“ ist ausgeschaltet.",
                        "Öffnen Sie Einstellungen → Geräte & Dienste → Jarvis Gehirn und aktivieren Sie ihn.",
                        ["pruefen"], [LINK_GERAETE])
            return
        g["agent"] = agent["entity_id"]
        self._setze("eintrag", ERLEDIGT, "Jarvis und Home Assistant sind verbunden.")

    # ---- f) Aufgabenliste
    async def _s_todo(self, ha: HaZugang) -> None:
        listen = [e for e in self.gelesen["entitaeten"] if e["entity_id"].startswith("todo.")
                  and e.get("platform") != "shopping_list" and not e.get("disabled_by")]
        if listen:
            self._setze("todo", ERLEDIGT, "Eine Aufgabenliste ist vorhanden.")
            return
        if self.merker.get("todo_angelegt"):
            self._setze("todo", ERLEDIGT, "Die Aufgabenliste wurde gelöscht; Jarvis legt sie nicht erneut an.")
            return
        r = await ha.rest("POST", "/config/config_entries/flow", {"handler": "local_todo"}) or {}
        if r.get("type") == "form":
            r = await ha.rest("POST", f"/config/config_entries/flow/{r['flow_id']}", {"todo_list_name": AUFGABENLISTE}) or {}
        if r.get("type") != "create_entry" and r.get("reason") != "already_configured":
            raise HaFehler("todo", str({k: r.get(k) for k in ("type", "step_id", "reason", "errors")}))
        self.merker["todo_angelegt"] = True
        self._setze("todo", ERLEDIGT, f"Die Aufgabenliste „{AUFGABENLISTE}“ wurde angelegt.")

    # ---- g) Assistent
    async def _lokale_sprache_uebernehmen(self, ha: HaZugang) -> bool:
        """Whisper/Piper wurden als Add-on installiert, warten aber noch auf Bestätigung: das nimmt Jarvis ab."""
        neu = False
        for f in await ha.ws("config_entries/flow/progress") or []:
            kontext = f.get("context") or {}
            name = str((kontext.get("title_placeholders") or {}).get("name") or "")
            if f.get("handler") == "wyoming" and kontext.get("source") == "hassio" and \
                    re.search(r"whisper|piper", name, re.I):
                r = await ha.rest("POST", f"/config/config_entries/flow/{f['flow_id']}", {}) or {}
                neu = neu or r.get("type") == "create_entry"
        return neu

    async def _maschinen(self, ha: HaZugang) -> tuple[list[dict], list[dict]]:
        try:
            cloud = await ha.ws("cloud/status") or {}
        except HaFehler:
            cloud = {}
        aktiv = bool(cloud.get("logged_in") and cloud.get("active_subscription"))
        plattform = self.gelesen["plattform"]
        stt = maschinen_ordnen((await ha.ws("stt/engine/list", language="de", country="DE") or {}).get("providers") or [],
                               plattform, aktiv, STT_RANG)
        tts = maschinen_ordnen((await ha.ws("tts/engine/list", language="de", country="DE") or {}).get("providers") or [],
                               plattform, aktiv, TTS_RANG)
        return stt, tts

    async def _stimme(self, ha: HaZugang, m: dict) -> str | None:
        try:
            r = await ha.ws("tts/engine/voices", engine_id=m["engine"], language=m["sprache"]) or {}
        except HaFehler:
            return None
        return stimme_waehlen(m["plattform"], r.get("voices"))

    async def _s_assistent(self, ha: HaZugang) -> None:
        g = self.gelesen
        g["assistent"] = None
        if not g.get("agent"):
            self._warten("assistent", dict(SCHRITTE)["eintrag"])
            return
        stt, tts = await self._maschinen(ha)
        if (not stt or not tts or tts[0]["plattform"] == "google_translate") and await self._lokale_sprache_uebernehmen(ha):
            self._bald = True

        alle = (await ha.ws("assist_pipeline/pipeline/list") or {}).get("pipelines") or []
        merker = self.merker.setdefault("assistent", {})
        p = next((x for x in alle if x["id"] == merker.get("id")), None) or \
            next((x for x in alle if x.get("conversation_engine") == g["agent"] and x["id"] != g["agent"]), None)
        if p is None or p["id"] != merker.get("id"):
            merker = self.merker["assistent"] = {"id": p["id"]} if p else {}
        if p is None:
            belegt = {x["name"] for x in alle}
            name = next(n for n in (ASSISTENT, *(f"{ASSISTENT} {i}" for i in range(2, 100))) if n not in belegt)
            soll = {"name": name, "language": "de", "conversation_engine": g["agent"], "conversation_language": "de",
                    "stt_engine": None, "stt_language": None, "tts_engine": None, "tts_language": None,
                    "tts_voice": None, "wake_word_entity": None, "wake_word_id": None, "prefer_local_intents": False}
            merker["conversation_engine"] = g["agent"]
        else:
            soll = {k: p.get(k) for k in ("name", "language", "conversation_engine", "conversation_language", "stt_engine",
                                          "stt_language", "tts_engine", "tts_language", "tts_voice", "wake_word_entity",
                                          "wake_word_id")}
            soll["prefer_local_intents"] = bool(p.get("prefer_local_intents"))
            if soll["conversation_engine"] == merker.get("conversation_engine"):
                soll["conversation_engine"] = merker["conversation_engine"] = g["agent"]

        # Nur ändern, was leer ist oder was Jarvis selbst zuletzt so gesetzt hat.
        if self._ersetzen(soll["stt_engine"], [soll["stt_engine"], soll["stt_language"]], merker.get("stt"), stt):
            soll["stt_engine"], soll["stt_language"] = stt[0]["engine"], stt[0]["sprache"]
            merker["stt"] = [soll["stt_engine"], soll["stt_language"]]
        if self._ersetzen(soll["tts_engine"], [soll["tts_engine"], soll["tts_language"], soll["tts_voice"]],
                          merker.get("tts"), tts):
            soll["tts_engine"], soll["tts_language"] = tts[0]["engine"], tts[0]["sprache"]
            soll["tts_voice"] = await self._stimme(ha, tts[0])
            merker["tts"] = [soll["tts_engine"], soll["tts_language"], soll["tts_voice"]]

        if p is None:
            p = await ha.ws("assist_pipeline/pipeline/create", **soll)
            merker["id"] = p["id"]
            log.info("Assistent „%s“ angelegt.", soll["name"])
        elif any(p.get(k) != v for k, v in soll.items() if k != "prefer_local_intents"):
            p = await ha.ws("assist_pipeline/pipeline/update", pipeline_id=p["id"], **soll)
            log.info("Assistent „%s“ verbessert.", soll["name"])
        g["assistent"] = p["name"]
        self._assistent_melden(p, stt, tts)

    @staticmethod
    def _ersetzen(maschine: str | None, ist: list, gemerkt: list | None, verfuegbar: list[dict]) -> bool:
        if not verfuegbar:
            return False
        if maschine is None:
            return True
        if ist != gemerkt:
            return False                         # vom Nutzer gewählt
        jetzt = next((m for m in verfuegbar if m["engine"] == maschine), None)
        return jetzt is None or verfuegbar[0]["rang"] < jetzt["rang"]

    def _assistent_melden(self, p: dict, stt: list[dict], tts: list[dict]) -> None:
        plattform = self.gelesen["plattform"]
        if p.get("conversation_engine") != self.gelesen["agent"]:
            self._setze("assistent", FEHLER, f"Im Assistenten „{p['name']}“ ist ein anderer Gesprächspartner eingestellt.",
                        "Soll wieder Jarvis antworten? Dann drücken Sie auf „Wieder Jarvis einstellen“.",
                        ["assistent_zuruecksetzen"], [LINK_ASSISTENTEN])
            return
        hoert = p.get("stt_engine") and (any(m["engine"] == p["stt_engine"] for m in stt) or
                                         self.merker["assistent"].get("stt", [None])[0] != p["stt_engine"])
        spricht = p.get("tts_engine") and (any(m["engine"] == p["tts_engine"] for m in tts) or
                                           self.merker["assistent"].get("tts", [None])[0] != p["tts_engine"])
        if hoert and "phrase" in p["stt_engine"]:
            hoert = False
        if hoert and spricht:
            text = (f"Jarvis hört mit: {_dienstname(p['stt_engine'], plattform)}. "
                    f"Er spricht mit: {_dienstname(p['tts_engine'], plattform)}.")
            self._setze("assistent", ERLEDIGT, text)
            return
        if self._bald:
            self._setze("assistent", OFFEN, "Whisper und Piper wurden gefunden und werden gerade eingebunden.",
                        "Bitte einen Moment warten.")
            return
        fehlt = "Jarvis kann Sie noch nicht hören" + ("" if spricht else " und noch nicht sprechen") if not hoert \
            else "Jarvis kann noch nicht sprechen"
        self._setze("assistent", OFFEN, fehlt + ". Dafür braucht Home Assistant einen Sprachdienst.",
                    "Wählen Sie einen der beiden Wege. Weg 1 (einfach und schnell, kostet eine Monatsgebühr): Home Assistant "
                    "Cloud öffnen, anmelden, fertig. Weg 2 (kostenlos, etwas langsamer): Whisper und Piper öffnen, jeweils "
                    "auf „Installieren“ und danach auf „Starten“ drücken. Den Rest macht Jarvis von selbst.",
                    ["pruefen"], [LINK_CLOUD, LINK_WHISPER, LINK_PIPER])

    async def assistent_zuruecksetzen(self) -> str:
        async with self._lauf_sperre, HaZugang(self.sitzung()) as ha:
            alle = (await ha.ws("assist_pipeline/pipeline/list") or {}).get("pipelines") or []
            p = next((x for x in alle if x["id"] == (self.merker.get("assistent") or {}).get("id")), None)
            if p:                                # als „von Jarvis gesetzt“ merken, dann stellt der nächste Lauf ihn um
                self.merker["assistent"]["conversation_engine"] = p.get("conversation_engine")
        return "Wird umgestellt."

    # ---- h) Zuweisung
    async def _s_zuweisung(self, ha: HaZugang) -> None:
        g = self.gelesen
        if not g.get("satellit") or not g.get("online"):
            self._warten("zuweisung", dict(SCHRITTE)["geraet"])
            return
        if not g.get("assistent"):
            self._warten("zuweisung", dict(SCHRITTE)["assistent"])
            return
        auswahl = {}
        for e in g["entitaeten"]:
            if e.get("device_id") == g["satellit"].get("device_id") and e["entity_id"].startswith("select."):
                for ende in ("-pipeline", "-vad_sensitivity"):
                    if str(e.get("unique_id") or "").endswith(ende):
                        auswahl[ende] = e["entity_id"]
        zustand = await ha.zustand(auswahl["-pipeline"]) if "-pipeline" in auswahl else None
        if zustand is None or zustand.get("state") in ("unavailable", "unknown"):
            self._setze("zuweisung", FEHLER, "Am Gerät lässt sich der Assistent gerade nicht auswählen.",
                        "Ziehen Sie den Stecker des Geräts kurz ab und stecken Sie ihn wieder ein. Prüfen Sie dann erneut.",
                        ["pruefen"], technik=f"select fehlt oder {zustand and zustand.get('state')}")
            return
        merker = self.merker.setdefault("zuweisung", {})
        # Bei einem neu aufgenommenen Gerät beginnt die Zuweisung von vorn.
        if merker.get("geraet") != g["satellit"].get("device_id"):
            merker = self.merker["zuweisung"] = {"geraet": g["satellit"].get("device_id")}
        ist = zustand["state"]
        if ist != g["assistent"] and (not merker.get("name") or ist in ("preferred", merker["name"])):
            await ha.dienst("select", "select_option", {"entity_id": auswahl["-pipeline"], "option": g["assistent"]})
            ist = g["assistent"]
        if ist == g["assistent"]:
            merker["name"] = ist
        if "-vad_sensitivity" in auswahl and not merker.get("vad"):
            vad = await ha.zustand(auswahl["-vad_sensitivity"])
            if vad and vad.get("state") != "relaxed" and "relaxed" in (vad.get("attributes") or {}).get("options", []):
                await ha.dienst("select", "select_option", {"entity_id": auswahl["-vad_sensitivity"], "option": "relaxed"})
            merker["vad"] = bool(vad)
        self._setze("zuweisung", ERLEDIGT, "Das Gerät spricht jetzt mit Jarvis." if ist == g["assistent"] else
                    f"Am Gerät haben Sie „{ist}“ ausgewählt. Das bleibt so.")

    # ---- i) Test
    async def _s_test(self, ha: HaZugang) -> None:
        g = self.gelesen
        if not self.merker.get("test_ok") and g.get("agent") and self.erledigt("schluessel"):
            # Hat schon jemand mit dem Gerät gesprochen? Der Zustand des Gesprächspartners ist der letzte Zeitpunkt.
            zustand = await ha.zustand(g["agent"])
            try:
                zeit = datetime.fromisoformat((zustand or {}).get("state", "")).timestamp()
            except ValueError:
                zeit = 0
            if self.erledigt("zuweisung") and self.erledigt("assistent") and zeit > self.merker.get("test_zeit", 0):
                self.merker["test_ok"] = True
        if self.merker.get("test_ok"):
            self._test_melden()
        elif not self.erledigt("schluessel") or not g.get("agent"):
            fehlt = "schluessel" if not self.erledigt("schluessel") else "eintrag"
            self._warten("test", dict(SCHRITTE)[fehlt])
        elif self.schritte["test"]["status"] != FEHLER:
            self._setze("test", OFFEN, "Jetzt fehlt nur noch die Probe.",
                        "Drücken Sie auf „Testsatz schicken“. Die Antwort erscheint hier als Text, es ist nichts zu hören.",
                        ["test"])

    def _test_melden(self) -> None:
        if self.erledigt("assistent") and self.erledigt("zuweisung"):
            self._setze("test", ERLEDIGT, "Jarvis hat geantwortet. Sagen Sie einfach „Hey Jarvis“.", "", ["test", "hallo"])
        else:
            self._setze("test", ERLEDIGT, "Jarvis hat auf den Text geantwortet. Zum Sprechen fehlen noch die Schritte darüber.",
                        "", ["test"])

    async def testen(self) -> dict:
        """Schickt einen Satz denselben Weg wie die Sprache: Home Assistant → Integration → Gehirn. Ohne Ton."""
        if self._test_sperre.locked():
            return {"ok": False, "text": "Der Test läuft schon."}
        async with self._test_sperre:
            ok, antwort, technik = False, "", ""
            async with self._lauf_sperre:        # laufenden Durchlauf abwarten, sonst fehlen die Zwischenergebnisse
                agent = self.gelesen.get("agent")
            if not umgebung.schluessel("anthropic"):
                return {"ok": False, "text": "Es fehlt noch der Schlüssel (siehe weiter oben)."}
            try:
                if agent:
                    async with HaZugang(self.sitzung()) as ha:
                        r = await ha.ws("conversation/process", zeit=75, text=TESTSATZ, language="de", agent_id=agent) or {}
                    antwort = str((((r.get("response") or {}).get("speech") or {}).get("plain") or {}).get("speech") or "")
                else:
                    async with asyncio.timeout(75):
                        antwort, _ = await self.gehirn.antworte(TESTSATZ, "einrichtung-test")
                ok = bool(antwort) and not self._fehlersatz(antwort)
            except Exception as fehler:  # noqa: BLE001
                technik = f"{type(fehler).__name__}: {fehler}"
            self.merker["test_zeit"] = time.time()
            if ok and agent:
                self.merker["test_ok"] = True
                self._test_melden()
            elif ok:
                self._setze("test", OFFEN, "Jarvis denkt schon richtig. Die Verbindung zum Gerät fehlt noch.",
                            "Erledigen Sie bitte die Schritte darüber.", ["test"])
            elif not self.merker.get("test_ok"):
                self._setze("test", FEHLER, "Die Probe hat nicht geklappt." + (f" Jarvis meldet: {antwort}" if antwort else ""),
                            "Warten Sie eine Minute und drücken Sie noch einmal auf „Testsatz schicken“.", ["test"],
                            technik=technik)
            self._speichern()
            self._wecker.set()
            return {"ok": ok, "text": schwaerzen(antwort) or "Es kam keine Antwort. Bitte in einer Minute noch einmal versuchen."}

    def _fehlersatz(self, antwort: str) -> bool:
        """Erkennt Sätze, mit denen Integration oder Gehirn eine Störung melden."""
        if getattr(self.gehirn, "letzter_fehler", None):
            return True
        return bool(re.search(r"Gehirn antwortet gerade nicht|dauert mir gerade zu lange", antwort, re.I))

    async def hallo(self) -> str:
        async with self._lauf_sperre:
            satellit = (self.gelesen.get("satellit") or {}).get("entity_id")
        if not satellit:
            return "Das Gerät ist noch nicht aufgenommen."
        async with HaZugang(self.sitzung()) as ha:
            await ha.dienst("assist_satellite", "announce", {
                "entity_id": satellit, "message": "Hallo, ich bin Jarvis. Schön, dass ich hier sein darf.",
                "preannounce": False}, zeit=60)
        return "Jarvis hat gerade Hallo gesagt. Nichts gehört? Dann bitte die Lautstärke am Gerät höher stellen."

    # ---- j) Display
    def display_stand(self) -> tuple[int, str]:
        """(höchster lückenlos erledigter Schritt 2–6, was als Nächstes zu tun ist)"""
        if self.merker.get("einmal_fertig"):     # einmal fertig: eine kurze Störung holt die Einrichtung nicht zurück
            return 6, "Fertig. Sagen Sie einfach „Hey Jarvis“."
        if not self.erledigt("schluessel"):
            return 2, "Der Schlüssel fehlt noch. Bitte in Home Assistant links auf „Jarvis“ tippen."
        if not (self.erledigt("integration") or self.gelesen.get("integration_laeuft")):
            return 3, "Bitte Home Assistant neu starten: links auf „Jarvis“ tippen, dann auf „Neu starten“."
        if not (self.erledigt("eintrag")):
            return 3, "Jarvis wird gerade eingebaut. Bitte einen Moment warten."
        if not self.erledigt("assistent"):
            return 4, "Es fehlt noch ein Sprachdienst. Bitte in Home Assistant links auf „Jarvis“ tippen."
        if not self.erledigt("zuweisung"):
            return 4, "Das Gerät wird gerade verbunden. Bitte einen Moment warten."
        return 5, "Fast fertig! Sagen Sie: „Hey Jarvis, wie geht es dir?“"

    async def _display(self, ha: HaZugang) -> None:
        g = self.gelesen
        if not g.get("online"):
            self._display_zuletzt = None         # nach dem Wiederkommen neu schicken
            return
        name = f"{g['praefix']}_einrichtung_status"
        stand = self.display_stand()
        if name not in g["dienste"].get("esphome", {}) or stand == self._display_zuletzt:
            return
        try:
            await ha.dienst("esphome", name, {"schritt": stand[0], "meldung": stand[1][:DISPLAY_TEXT_MAX]})
            self._display_zuletzt = stand
        except HaFehler as fehler:
            log.warning("Stand nicht ans Display geschickt: %s", schwaerzen(fehler))

    # ---- Ausgaben für die Seite
    def status(self) -> dict:
        schritte = [{"id": k, "titel": titel,
                     **{f: w for f, w in self.schritte[k].items() if f != "technik"}} for k, titel in SCHRITTE]
        herkunft = umgebung.einstellungen().get("schluessel_herkunft") or ""
        return {"fertig": self.fertig, "schritte": schritte,
                "schluessel": {"vorhanden": bool(umgebung.schluessel("anthropic")), "herkunft": herkunft,
                               "text": self.schluessel_text()}}

    def diagnose(self) -> str:
        """Bericht zum Verschicken: ohne Schlüssel, ohne Schlüssel-Ende, ohne Gesprächsinhalte."""
        version = json.loads((QUELLE / "manifest.json").read_text(encoding="utf-8")).get("version")
        herkunft = umgebung.einstellungen().get("schluessel_herkunft") or "unbekannt"
        zeilen = [f"Jarvis-Diagnose vom {datetime.now():%d.%m.%Y %H:%M}",
                  f"Home Assistant {self._ha_version or 'unbekannt'}, Integration {version}, "
                  f"Laufzeit {int((time.monotonic() - self._start) / 60)} min",
                  "Schlüssel: " + (f"vorhanden ({herkunft}, Prüfung: "
                                   f"{self._schluessel_geprueft[1] if self._schluessel_geprueft else 'noch keine'})"
                                   if umgebung.schluessel("anthropic") else "fehlt"),
                  f"Gerät: {self.gelesen.get('praefix') or 'nicht gefunden'}, "
                  f"{'erreichbar' if self.gelesen.get('online') else 'nicht erreichbar'}", ""]
        for k, titel in SCHRITTE:
            s = self.schritte[k]
            zeilen.append(f"[{s['status']}] {titel}: {s['text']}")
            if s["technik"]:
                zeilen.append(f"    Technik: {s['technik']}")
        a = self.merker.get("assistent") or {}
        zeilen += ["", f"Hören: {(a.get('stt') or ['selbst gewählt/keiner'])[0]}, "
                       f"Sprechen: {(a.get('tts') or ['selbst gewählt/keiner'])[0]}"]
        return schwaerzen("\n".join(zeilen))

    # ---- Web
    async def aktion(self, name: str) -> dict:
        knopf = {"geraet_aufnehmen": self.geraet_aufnehmen, "neustart": self.neu_starten, "starter": self.starter_wieder,
                 "assistent_zuruecksetzen": self.assistent_zuruecksetzen,
                 "hallo": self.hallo}
        if name == "pruefen":
            self._schluessel_geprueft = None if (self._schluessel_geprueft or ("", "ok"))[1] != "ok" \
                else self._schluessel_geprueft
            await self.lauf()
            return {"ok": True, "text": "Geprüft."}
        if name == "test":
            return await self.testen()
        if name not in knopf:
            raise web.HTTPBadRequest(text="Unbekannter Knopf")
        try:
            text = await knopf[name]()
        except (HaWeg, HaFehler) as fehler:
            log.warning("Knopf %s: %s", name, schwaerzen(fehler))
            return {"ok": False, "text": "Home Assistant hat das gerade nicht angenommen. Bitte in einer Minute noch einmal "
                                         "versuchen."}
        self._wecker.set()
        return {"ok": True, "text": text}


def _nur_ingress(funktion):
    """Die Einrichtung ist nur über Home Assistant (angemeldete Nutzer) erreichbar, nie direkt aus dem Netz."""
    async def huelle(request: web.Request) -> web.StreamResponse:
        if (request.remote or "").removeprefix("::ffff:") not in ERLAUBTE_ABSENDER:
            raise web.HTTPForbidden(text="Bitte öffnen Sie Jarvis über Home Assistant.")
        if request.method == "POST" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        antwort = await funktion(request)
        antwort.headers["Cache-Control"] = "no-store"
        return antwort
    return huelle


async def _koerper(request: web.Request) -> dict:
    try:
        daten = await request.json()
    except ValueError:
        daten = None
    if not isinstance(daten, dict):
        raise web.HTTPBadRequest(text="Ungültige Anfrage")
    return daten


def anbinden(app: web.Application, gehirn) -> Einrichtung:
    """Hängt Seite, Routen und Hintergrundaufgabe an die aiohttp-App."""
    e = Einrichtung(gehirn)

    async def seite(_request):
        return web.FileResponse(WEB / "index.html")

    async def status(_request):
        e._letzter_besuch = time.monotonic()
        return web.json_response(e.status())

    async def aktion(request):
        return web.json_response(await e.aktion(str((await _koerper(request)).get("aktion") or "")))

    async def schluessel(request):
        ok, text = await e.schluessel_eintragen(str((await _koerper(request)).get("schluessel") or ""))
        return web.json_response({"ok": ok, "text": text})

    async def geraetecode(request):
        try:
            ok, text = await e.geraetecode(str((await _koerper(request)).get("code") or ""))
        except (HaWeg, HaFehler) as fehler:
            log.warning("Gerätecode: %s", schwaerzen(fehler))
            ok, text = False, "Home Assistant hat das gerade nicht angenommen. Bitte in einer Minute noch einmal versuchen."
        return web.json_response({"ok": ok, "text": text})

    async def diagnose(_request):
        return web.Response(text=e.diagnose())

    app.router.add_get("/", _nur_ingress(seite))
    app.router.add_get("/einrichtung/status", _nur_ingress(status))
    app.router.add_post("/einrichtung/aktion", _nur_ingress(aktion))
    app.router.add_post("/einrichtung/schluessel", _nur_ingress(schluessel))
    app.router.add_post("/einrichtung/geraetecode", _nur_ingress(geraetecode))
    app.router.add_get("/einrichtung/diagnose", _nur_ingress(diagnose))

    async def lebenszeit(_app):
        await e.starten()
        yield
        await e.beenden()

    app.cleanup_ctx.append(lebenszeit)
    return e
