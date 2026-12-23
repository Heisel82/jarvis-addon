"""Wächter: alles, was Jarvis von selbst tut.

Timer, Gerät für eine Zeit einschalten, Türklingel-Ansage, Energie-Tipp, Kalender-Erinnerung, wiederkehrende
Aufgaben, Tagebuch und der tägliche stille Selbsttest.

Reihenfolge der Werte: einstellungen["waechter"][x] > einstellungen["erkannt"][x] > STANDARD[x].
Ist etwas im Haus nicht vorhanden, bleibt der zugehörige Teil einfach still.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import time

import umgebung

log = logging.getLogger("jarvis")
ZUSTAND_DATEI = umgebung.DATEN / "waechter.json"
TAGEBUCH_DATEI = umgebung.DATEN / "tagebuch.jsonl"
WIEDERHOLUNG = re.compile(r"\[alle (\d+) Tage?\]", re.I)
WEG = ("unknown", "unavailable")

STANDARD = {
    "satellit": "", "mikrofon_stumm": "",
    "ruhe_von": 22, "ruhe_bis": 7,                 # in dieser Zeit nur Klingel und Timer ansagen
    "klingel": "", "klingel_kamera": "",
    "klingel_ansagen": True,
    "klingel_beschreiben": True,                   # Kamerabild kurz beschreiben (kostet je Klingeln wenige Cent)
    "energie_tipp": False,                         # erst mit eingetragenem Netz-Sensor sinnvoll
    "netz_sensor": "",                             # Leistung in Watt, negativ = Einspeisung
    "akku_sensor": "",
    "ueberschuss_watt": 1500, "ueberschuss_minuten": 10,
    "kalender": [], "kalender_schreiben": "",
    "termine_ansagen": True,
    "erinnerung_minuten": 60,
    "vorschau_uhrzeit": "19:00",                   # Termine von morgen ansagen ("" = aus)
    "selbsttest_uhrzeit": "09:00",
    "handy": "",
    "personen": [],
}


def _uhrzeit_ok(text: str) -> bool:
    return bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text or ""))


class Waechter:
    def __init__(self, gehirn):
        self.g, self.ha = gehirn, gehirn.ha
        self.z = umgebung.json_lesen(ZUSTAND_DATEI, {})
        for name, art in (("timer", list), ("erinnert", dict), ("tag", dict), ("ausschalten", list)):
            if not isinstance(self.z.get(name), art):
                self.z[name] = art()
        self.letzte: dict[str, str] = {}        # entity -> letzter Zustand
        self.ueberschuss_seit = 0.0
        self.aufgaben: list[asyncio.Task] = []

    # ------------------------------------------------------------ Grundlagen
    def e(self, name: str):
        cfg = umgebung.einstellungen()
        for quelle in (cfg.get("waechter"), cfg.get("erkannt")):
            if isinstance(quelle, dict) and quelle.get(name) is not None:
                return quelle[name]
        return STANDARD[name]

    def sichern(self) -> None:
        heute = dt.date.today().isoformat()
        self.z["tag"] = {k: v for k, v in self.z["tag"].items() if k >= heute}
        grenze = time.time() - 3 * 86400
        self.z["erinnert"] = {k: v for k, v in self.z["erinnert"].items() if v > grenze}
        umgebung.json_schreiben(ZUSTAND_DATEI, self.z)

    def heute_schon(self, flag: str) -> bool:
        """True, wenn das heute schon erledigt war; merkt es sich sonst als erledigt."""
        tag = self.z["tag"].setdefault(dt.date.today().isoformat(), {})
        if tag.get(flag):
            return True
        tag[flag] = True
        self.sichern()
        return False

    def tagebuch(self, text: str) -> None:
        try:
            with TAGEBUCH_DATEI.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"zeit": dt.datetime.now().isoformat(timespec="seconds"), "text": text[:400]},
                                   ensure_ascii=False) + "\n")
        except OSError as fehler:
            log.warning("Tagebuch nicht schreibbar: %s", fehler)

    def _tagebuch_zeilen(self) -> list[dict]:
        try:
            roh = TAGEBUCH_DATEI.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        aus = []
        for z in roh:
            try:
                d = json.loads(z)
                if isinstance(d["zeit"], str) and isinstance(d["text"], str):
                    aus.append(d)
            except (ValueError, KeyError, TypeError):
                continue
        return aus

    def tagebuch_lesen(self, tag: str) -> list[str]:
        return [f"{d['zeit'][11:16]} {d['text']}" for d in self._tagebuch_zeilen() if d["zeit"].startswith(tag)]

    def tagebuch_kuerzen(self, tage: int = 60) -> None:
        grenze = (dt.date.today() - dt.timedelta(days=tage)).isoformat()
        zeilen = self._tagebuch_zeilen()
        behalten = [d for d in zeilen if d["zeit"] >= grenze]
        if len(behalten) < len(zeilen):
            neben = TAGEBUCH_DATEI.with_name("tagebuch.neu")
            neben.write_text("".join(json.dumps(d, ensure_ascii=False) + "\n" for d in behalten), encoding="utf-8")
            neben.replace(TAGEBUCH_DATEI)

    def ruhezeit(self) -> bool:
        h, von, bis = dt.datetime.now().hour, self.e("ruhe_von"), self.e("ruhe_bis")
        return (h >= von or h < bis) if von > bis else (von <= h < bis)

    async def zustand(self, entity_id: str) -> dict | None:
        if not entity_id:
            return None
        try:
            return await self.ha.get("/states/" + entity_id)
        except Exception:  # noqa: BLE001
            return None

    async def zahl(self, entity_id: str) -> float | None:
        z = await self.zustand(entity_id)
        try:
            return float(z["state"])
        except (TypeError, KeyError, ValueError):
            return None

    async def ansagen(self, text: str, wichtig: bool = False) -> bool:
        """Spricht von selbst über das Gerät. In der Ruhezeit nur Wichtiges."""
        still = self.ruhezeit() and not wichtig
        self.tagebuch(("Nachts nicht angesagt: " if still else "Ansage: ") + text)
        satellit = self.e("satellit")
        if still or not satellit:
            return False
        try:
            # HA antwortet erst, wenn die Ansage zu Ende gesprochen ist
            await self.ha.dienst("assist_satellite", "announce", {"entity_id": satellit, "message": text[:600]},
                                 zeitlimit=120)
            log.info("Von selbst angesagt: %s", text)
            return True
        except asyncio.TimeoutError:
            return True                            # wurde gesprochen, nur die Rückmeldung kam zu spät
        except Exception as fehler:  # noqa: BLE001
            log.warning("Ansage fehlgeschlagen: %s", fehler)
            return False

    async def handy(self, titel: str, text: str) -> bool:
        """Mitteilung aufs Handy; gibt es keins, als Benachrichtigung in Home Assistant."""
        ziel = self.e("handy")
        if ziel:
            try:
                await self.ha.dienst("notify", ziel, {"title": titel, "message": text})
                return True
            except Exception as fehler:  # noqa: BLE001
                log.warning("Handy-Nachricht fehlgeschlagen: %s", fehler)
        return await self.hinweis("jarvis_hinweis", titel, text)

    async def hinweis(self, kennung: str, titel: str, text: str) -> bool:
        try:
            await self.ha.dienst("persistent_notification", "create",
                                 {"notification_id": kennung, "title": titel, "message": text})
            return True
        except Exception as fehler:  # noqa: BLE001
            log.debug("Hinweis fehlgeschlagen: %s", fehler)
            return False

    async def hinweis_weg(self, kennung: str) -> None:
        try:
            await self.ha.dienst("persistent_notification", "dismiss", {"notification_id": kennung})
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ Timer
    async def timer_anzeigen(self) -> None:
        """Den nächsten ablaufenden Timer aufs Display legen (kennt das Gerät das nicht, passiert nichts)."""
        jetzt = time.time()
        offen = sorted((t for t in self.z["timer"] if t["ende"] > jetzt), key=lambda t: t["ende"])
        d = {"name": "", "sekunden": 0}
        if offen:
            d = {"name": offen[0]["name"][:20], "sekunden": max(1, int(offen[0]["ende"] - jetzt))}
        try:
            await self.g.geraet("zeige_timer", d)
        except Exception as fehler:  # noqa: BLE001
            log.debug("Timer-Anzeige: %s", fehler)

    async def timer_stellen(self, name: str, sekunden: int) -> str:
        if len(self.z["timer"]) >= 20:
            return "FEHLER: Es laufen schon 20 Timer."
        name = name.strip()[:40] or "Timer"
        self.z["timer"] = [t for t in self.z["timer"] if t["name"].lower() != name.lower()]
        self.z["timer"].append({"name": name, "ende": time.time() + sekunden})
        self.sichern()
        await self.timer_anzeigen()
        return f"Timer '{name}' läuft {sekunden // 60} min {sekunden % 60} s."

    async def timer_loeschen(self, name: str) -> str:
        vorher = len(self.z["timer"])
        self.z["timer"] = [t for t in self.z["timer"] if name.lower() not in t["name"].lower()] if name else []
        self.sichern()
        await self.timer_anzeigen()
        return f"{vorher - len(self.z['timer'])} Timer gelöscht."

    def timer_liste(self) -> str:
        jetzt = time.time()
        zeilen = []
        for t in sorted(self.z["timer"], key=lambda t: t["ende"]):
            rest = max(0, int(t["ende"] - jetzt))
            zeilen.append(f"- {t['name']}: noch {rest // 60} min {rest % 60} s")
        return "\n".join(zeilen) or "Kein Timer läuft."

    async def timer_pruefen(self) -> None:
        jetzt = time.time()
        fertig = [t for t in self.z["timer"] if t["ende"] <= jetzt and t.get("wieder", 0) <= jetzt]
        for t in fertig:
            zu_spaet = jetzt - t["ende"] > 120      # z. B. nach einem Neustart
            text = f"Der Timer {t['name']} ist abgelaufen." + (" Schon vor einer Weile." if zu_spaet else "")
            ok = await self.ansagen(text, wichtig=True)
            t["versuche"] = t.get("versuche", 0) + 1
            if not ok and t["versuche"] < 5:        # Gerät spricht gerade oder ist kurz weg: gleich noch einmal
                t["wieder"] = time.time() + 15
                continue
            if not ok:
                await self.handy("Timer abgelaufen", text)
            self.z["timer"] = [x for x in self.z["timer"] if x is not t]
        if fertig:
            self.sichern()
            await self.timer_anzeigen()

    # ------------------------------------------------------------ Gerät nach einer Zeit ausschalten
    def ausschalten_planen(self, entity_id: str, sekunden: int) -> None:
        self.z["ausschalten"] = [a for a in self.z["ausschalten"] if a["entity_id"] != entity_id]
        self.z["ausschalten"].append({"entity_id": entity_id, "ende": time.time() + sekunden})
        self.sichern()

    async def ausschalten_pruefen(self) -> None:
        jetzt = time.time()
        for a in [a for a in self.z["ausschalten"] if a["ende"] <= jetzt]:
            try:
                await self.ha.dienst(a["entity_id"].split(".", 1)[0], "turn_off", {"entity_id": a["entity_id"]})
            except Exception as fehler:  # noqa: BLE001
                log.warning("Ausschalten von %s: %s", a["entity_id"], fehler)
                if jetzt - a["ende"] < 900:         # HA startet vielleicht gerade neu: 15 Minuten lang weiter versuchen
                    continue
            self.z["ausschalten"] = [x for x in self.z["ausschalten"] if x is not a]
            self.sichern()

    # ------------------------------------------------------------ Türklingel
    async def klingel_pruefen(self) -> None:
        eid = self.e("klingel")
        z = await self.zustand(eid)
        if not z or z.get("state") in WEG:
            return
        alt = self.letzte.get(eid)
        self.letzte[eid] = z["state"]
        if alt is None or alt == z["state"]:
            return
        if eid.startswith("binary_sensor.") and z["state"] != "on":
            return
        if time.time() - self.z["erinnert"].get("klingel", 0) < 20:       # Sturmklingeln nicht dauernd ansagen
            return
        self.z["erinnert"]["klingel"] = time.time()
        self.sichern()
        self.tagebuch("Es hat an der Haustür geklingelt.")
        if not self.e("klingel_ansagen"):
            return
        satz = "Es hat gerade an der Haustür geklingelt."
        kamera = self.e("klingel_kamera")
        if kamera and self.e("klingel_beschreiben") and umgebung.schluessel("anthropic"):
            await asyncio.sleep(4)                 # die Klingel braucht einen Moment für das neue Standbild
            try:
                satz = await asyncio.wait_for(self.g.ereignis(
                    "[Automatisches Ereignis, niemand hat dich angesprochen] Es hat gerade an der Haustür geklingelt. "
                    f"Sieh dir mit kamera_ansehen die Kamera {kamera} an (sekunden 30) und sag in EINEM kurzen Satz, "
                    "dass es geklingelt hat und was zu sehen ist (Personen nur zählen und beschreiben, nie benennen). "
                    "Keine Rückfrage."), timeout=25)
            except Exception as fehler:  # noqa: BLE001 – dann eben ohne Beschreibung
                log.warning("Klingel-Beschreibung fehlgeschlagen: %s", type(fehler).__name__)
        await self.ansagen(satz, wichtig=True)

    # ------------------------------------------------------------ Energie
    async def energie_pruefen(self) -> None:
        if not self.e("energie_tipp") or not self.e("netz_sensor"):
            return
        stunde = dt.datetime.now().hour
        netz = await self.zahl(self.e("netz_sensor"))
        if netz is None or netz > -self.e("ueberschuss_watt") or not 9 <= stunde < 17:
            self.ueberschuss_seit = 0.0
            return
        self.ueberschuss_seit = self.ueberschuss_seit or time.time()
        if time.time() - self.ueberschuss_seit < self.e("ueberschuss_minuten") * 60:
            return
        akku = await self.zahl(self.e("akku_sensor"))
        if akku is not None and akku < 90:          # der Akku nimmt den Überschuss noch selbst auf
            return
        if not await self.jemand_da() or self.heute_schon("energie_tipp"):
            return
        kw = f"{abs(netz) / 1000:.1f}".replace(".", ",")
        await self.ansagen(f"Gerade gehen rund {kw} Kilowatt Sonnenstrom ungenutzt ins Netz. "
                           "Ein guter Moment für Waschmaschine, Trockner oder Spülmaschine.")

    async def jemand_da(self) -> bool:
        personen = self.e("personen")
        if not personen:
            return True
        for p in personen:
            z = await self.zustand(p)
            if z and z.get("state") == "home":
                return True
        return False

    async def personen_pruefen(self) -> None:
        for p in self.e("personen"):
            z = await self.zustand(p)
            if not z or z.get("state") in WEG:
                continue
            alt = self.letzte.get(p)
            self.letzte[p] = z["state"]
            if alt is not None and alt != z["state"] and "home" in (alt, z["state"]):
                name = z["attributes"].get("friendly_name", p)
                self.tagebuch(f"{name} ist {'nach Hause gekommen' if z['state'] == 'home' else 'weggegangen'}.")

    # ------------------------------------------------------------ Kalender
    async def termine(self, von: dt.datetime, bis: dt.datetime) -> list[dict]:
        kalender = self.e("kalender")
        if not kalender:
            return []
        zeit = {"start_date_time": von.strftime("%Y-%m-%d %H:%M:%S"), "end_date_time": bis.strftime("%Y-%m-%d %H:%M:%S")}
        antworten = {}
        try:
            r = await self.ha.dienst("calendar", "get_events", {"entity_id": kalender, **zeit}, antwort=True)
            antworten = r.get("service_response") or {}
        except Exception:  # noqa: BLE001 – ein gestörter Kalender soll die anderen nicht mitreißen
            fehlschlaege = 0
            for eid in kalender:
                try:
                    r = await self.ha.dienst("calendar", "get_events", {"entity_id": eid, **zeit}, antwort=True)
                    antworten.update(r.get("service_response") or {})
                except Exception as fehler:  # noqa: BLE001
                    fehlschlaege += 1
                    log.debug("Kalender %s: %s", eid, fehler)
            if fehlschlaege == len(kalender):
                raise RuntimeError("Die Kalender sind gerade nicht erreichbar.") from None
        alle, gesehen = [], set()
        for eid, d in antworten.items():
            for t in (d or {}).get("events", []):
                schluessel = (t.get("summary"), t["start"])
                if schluessel in gesehen:            # derselbe Termin in zwei Kalendern
                    continue
                gesehen.add(schluessel)
                alle.append({"titel": t.get("summary") or "Termin", "start": t["start"], "ende": t.get("end", ""),
                             "ganztag": len(t["start"]) <= 10, "ort": t.get("location") or "", "kalender": eid})
        return sorted(alle, key=lambda t: t["start"])

    async def kalender_pruefen(self) -> None:
        if not self.e("kalender") or not self.e("termine_ansagen"):
            return
        jetzt = dt.datetime.now()
        for t in await self.termine(jetzt, jetzt + dt.timedelta(minutes=self.e("erinnerung_minuten"))):
            if t["ganztag"]:
                continue
            start = dt.datetime.fromisoformat(t["start"]).replace(tzinfo=None)
            schluessel = "termin-" + t["titel"] + t["start"]
            if start <= jetzt or schluessel in self.z["erinnert"]:
                continue
            self.z["erinnert"][schluessel] = time.time()
            self.sichern()
            minuten = max(1, round((start - jetzt).total_seconds() / 60))
            await self.ansagen(f"Erinnerung: In {minuten} Minuten, um {start:%H:%M} Uhr, ist {t['titel']}"
                               + (f" in {t['ort']}" if t["ort"] else "") + ".")
        uhr = self.e("vorschau_uhrzeit")
        if _uhrzeit_ok(uhr) and jetzt.strftime("%H:%M") >= uhr and not self.ruhezeit() and not self.heute_schon("vorschau"):
            morgen = (jetzt + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            liste = await self.termine(morgen, morgen + dt.timedelta(days=1))
            if liste:
                teile = [t["titel"] + ("" if t["ganztag"] else f" um {t['start'][11:16]} Uhr") for t in liste[:4]]
                await self.ansagen("Morgen steht an: " + ", ".join(teile) + ".")

    # ------------------------------------------------------------ wiederkehrende Aufgaben
    async def todos_pruefen(self) -> None:
        eid = self.g.todo_liste()
        if not eid:
            return
        r = await self.ha.dienst("todo", "get_items", {"entity_id": eid, "status": "completed"}, antwort=True)
        for i in ((r.get("service_response") or {}).get(eid) or {}).get("items", []):
            m = WIEDERHOLUNG.search(i.get("description") or "")
            if not m:
                continue
            faellig = (dt.date.today() + dt.timedelta(days=int(m.group(1)))).isoformat()
            # Erst neu anlegen, dann löschen: bei einem Fehler dazwischen geht die Aufgabe nicht verloren.
            # Klappt nur das Löschen nicht, merkt sich "wiederholt" das, damit sie nicht mehrfach angelegt wird.
            marke = "wiederholt-" + str(i.get("uid") or i["summary"])
            if marke not in self.z["erinnert"]:
                await self.ha.dienst("todo", "add_item", {"entity_id": eid, "item": i["summary"],
                                                          "description": i["description"], "due_date": faellig})
                self.z["erinnert"][marke] = time.time()
                self.sichern()
            await self.ha.dienst("todo", "remove_item", {"entity_id": eid, "item": i.get("uid") or i["summary"]})
            if not i.get("uid"):                    # ohne Kennung wäre die neue Aufgabe sonst auch gesperrt
                self.z["erinnert"].pop(marke, None)
            self.tagebuch(f"Aufgabe erledigt: {i['summary']} (kommt am {faellig} wieder).")

    # ------------------------------------------------------------ Selbsttest
    async def selbsttest(self, erzwingen: bool = False) -> str:
        uhr = self.e("selbsttest_uhrzeit")
        if not erzwingen and (not _uhrzeit_ok(uhr) or dt.datetime.now().strftime("%H:%M") < uhr
                              or self.heute_schon("selbsttest")):
            return ""
        probleme = []
        satellit = self.e("satellit")
        if satellit:
            sat = await self.zustand(satellit)
            if not sat or sat.get("state") in WEG:
                probleme.append("Das Jarvis-Gerät ist nicht erreichbar. Bitte prüfen, ob es Strom und WLAN hat.")
            stumm = await self.zustand(self.e("mikrofon_stumm"))
            if stumm and stumm.get("state") == "on":
                probleme.append("Das Mikrofon ist stumm geschaltet.")
        elif erzwingen:
            probleme.append("Es ist noch kein Jarvis-Gerät in Home Assistant aufgenommen.")
        problem = await self.g.claude_pruefen()     # kostenlose Abfrage
        if problem:
            probleme.append(problem)
        self.tagebuch_kuerzen()
        ergebnis = "Selbsttest ohne Befund." if not probleme else "Selbsttest: " + " ".join(probleme)
        self.tagebuch(ergebnis)
        log.info(ergebnis)
        # dasselbe Problem nicht jeden Tag erneut melden
        if not erzwingen and probleme != self.z.get("letzte_probleme", []):
            self.z["letzte_probleme"] = probleme
            self.sichern()
            if probleme:
                await self.handy("Jarvis: Selbsttest", " ".join(probleme))
        return ergebnis

    # ------------------------------------------------------------ Schleifen
    async def _schleife(self, name: str, sekunden: float, aufgabe, start: float) -> None:
        await asyncio.sleep(start)
        letzter = ""
        while True:
            try:
                await aufgabe()
                letzter = ""
            except Exception as fehler:  # noqa: BLE001
                text = f"{type(fehler).__name__}: {fehler}"
                if text != letzter:                 # gleicher Fehler nur einmal ins Protokoll
                    log.warning("Wächter %s: %s", name, text)
                letzter = text
            await asyncio.sleep(sekunden)

    def starten(self) -> None:
        for name, sekunden, aufgabe, start in (
                ("timer", 1, self.timer_pruefen, 5), ("ausschalten", 5, self.ausschalten_pruefen, 6),
                ("klingel", 3, self.klingel_pruefen, 10), ("personen", 60, self.personen_pruefen, 15),
                ("energie", 60, self.energie_pruefen, 30), ("kalender", 300, self.kalender_pruefen, 50),
                ("todos", 300, self.todos_pruefen, 25), ("selbsttest", 300, self.selbsttest, 120)):
            self.aufgaben.append(asyncio.create_task(self._schleife(name, sekunden, aufgabe, start)))
        log.info("Wächter gestartet (%d Aufgaben)", len(self.aufgaben))

    async def stoppen(self) -> None:
        for a in self.aufgaben:
            a.cancel()
        await asyncio.gather(*self.aufgaben, return_exceptions=True)
        self.aufgaben.clear()
