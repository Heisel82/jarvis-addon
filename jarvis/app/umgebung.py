"""Einzige Quelle für Pfade, Einstellungen und Schlüssel (siehe SCHNITTSTELLEN.md).

Lokal testbar: Umgebungsvariable JARVIS_DATEN auf einen leeren Ordner setzen.
Werte von Schlüsseln werden hier nie protokolliert.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("jarvis")

DATEN = Path(os.environ.get("JARVIS_DATEN") or "/data")
HA_REST = os.environ.get("JARVIS_HA_REST") or "http://supervisor/core/api"
HA_WS = os.environ.get("JARVIS_HA_WS") or "ws://supervisor/core/websocket"

EINSTELLUNGEN_DATEI = DATEN / "einstellungen.json"
SCHLUESSEL_DATEI = DATEN / "schluessel.json"
SCHLUESSEL_NAMEN = ("anthropic", "elevenlabs")

STANDARD = {
    "name": "Jarvis",
    "besitzer": "",                    # Name des Nutzers; leer = aus Home Assistant (erkannt.besitzer)
    "schluessel_herkunft": "",         # "starter" oder "eigen"
    "modell": "claude-opus-5-5",
    "effort": "low",
    "max_tokens": 2048,
    "max_tool_runden": 8,
    "antwort_zeitlimit": 55,           # Sekunden; danach kommt in jedem Fall ein gesprochener Satz
    "gespraech_merken_minuten": 10,
    "humor": 5,
    "frechheit": 0,
    "ausfuehrlichkeit": 2,
    "websuche": True,
    "geraete_praefix": "",             # ESPHome-Name des Geräts, z. B. "jarvis" (wird ermittelt)
    "todo_entity": "",                 # leer = automatisch (erkannt.todo_entity)
    "erlaubte_domains": ["light", "switch", "media_player", "cover", "climate", "fan", "scene", "script",
                         "input_boolean", "button"],
    "waechter": {},                    # Abweichungen von helfer.STANDARD
    "erkannt": {},                     # was erkennung.py in Home Assistant gefunden hat
}

_sperre = threading.RLock()
_zwischenspeicher: dict[Path, tuple[tuple, object]] = {}


# ------------------------------------------------------------------ Dateien
def json_lesen(datei: Path, standard):
    """Liest eine JSON-Datei. Kaputte Dateien werden beiseitegelegt, statt das Programm anzuhalten."""
    with _sperre:
        try:
            s = datei.stat()
            marke = (s.st_mtime_ns, s.st_size)
            alt = _zwischenspeicher.get(datei)
            if alt and alt[0] == marke:
                return copy.deepcopy(alt[1])
            wert = json.loads(datei.read_text(encoding="utf-8"))
            if not isinstance(wert, type(standard)):
                raise ValueError("unerwarteter Inhalt")
            _zwischenspeicher[datei] = (marke, copy.deepcopy(wert))
            return wert
        except FileNotFoundError:
            return copy.deepcopy(standard)
        except ValueError:           # auch JSONDecodeError und UnicodeDecodeError
            log.warning("Datei %s war beschädigt und wurde beiseitegelegt.", datei.name)
            try:
                os.replace(datei, datei.with_name(f"{datei.name}.kaputt-{int(time.time())}"))
            except OSError:
                pass
            return copy.deepcopy(standard)
        except OSError as fehler:
            log.warning("Datei %s nicht lesbar: %s", datei.name, type(fehler).__name__)
            return copy.deepcopy(standard)


def json_schreiben(datei: Path, wert) -> None:
    """Schreibt vollständig oder gar nicht (Stromausfall!) und nur für den eigenen Benutzer lesbar."""
    text = json.dumps(wert, ensure_ascii=False, indent=1)
    with _sperre:
        datei.parent.mkdir(parents=True, exist_ok=True)
        neben = datei.with_name(datei.name + ".neu")
        griff = os.open(neben, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(griff, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(neben, datei)
        os.chmod(datei, 0o600)
        _zwischenspeicher.pop(datei, None)


# ------------------------------------------------------------------ öffentliche Funktionen
def ha_token() -> str:
    return os.environ.get("SUPERVISOR_TOKEN", "")


def einstellungen() -> dict:
    """Alle Einstellungen (Kopie). In der Datei stehen nur Abweichungen; alles andere kommt aus STANDARD,
    damit neue Vorgaben (z. B. ein neueres Modell) mit einem Add-on-Update auch wirklich ankommen."""
    with _sperre:
        gespeichert = json_lesen(EINSTELLUNGEN_DATEI, {})
        if not EINSTELLUNGEN_DATEI.exists():
            try:
                json_schreiben(EINSTELLUNGEN_DATEI, {})
            except OSError as fehler:
                log.warning("Einstellungen nicht speicherbar: %s", type(fehler).__name__)
        return {**copy.deepcopy(STANDARD), **gespeichert}


def einstellung_setzen(name: str, wert) -> None:
    with _sperre:
        if einstellungen().get(name) == wert:
            return
        gespeichert = json_lesen(EINSTELLUNGEN_DATEI, {})
        gespeichert[name] = wert
        json_schreiben(EINSTELLUNGEN_DATEI, gespeichert)


def schluessel(name: str) -> str | None:
    if name not in SCHLUESSEL_NAMEN:
        raise ValueError("unbekannter Schlüsselname")
    wert = json_lesen(SCHLUESSEL_DATEI, {}).get(name)
    return (wert.strip() or None) if isinstance(wert, str) else None


def schluessel_setzen(name: str, wert: str | None) -> None:
    """Speichert einen Schlüssel; leer oder None löscht ihn."""
    if name not in SCHLUESSEL_NAMEN:
        raise ValueError("unbekannter Schlüsselname")
    with _sperre:
        alle = json_lesen(SCHLUESSEL_DATEI, {})
        wert = (wert or "").strip()
        if wert:
            alle[name] = wert
        else:
            alle.pop(name, None)
        json_schreiben(SCHLUESSEL_DATEI, alle)
