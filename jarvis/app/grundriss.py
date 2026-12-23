"""Grundriss-Logik für Jarvis (freiwillig): liest einen Bauplan (/data/hausplan.json, falls vorhanden), rechnet Wände, Öffnungen, Heizkörper,
freie Wandabschnitte und Möbel-Konflikte und baut daraus die Formen für das Display (Geräteaktion zeige_grundriss).

Koordinaten im Plan: Meter, x von links nach rechts, y von hinten nach vorne.
Möbel werden relativ zur Raumecke hinten-links angegeben: x ab linker Wand, y ab hinterer Wand.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

FLAECHE_B, FLAECHE_H = 740, 395          # Zeichenfläche auf dem Display (Pixel)
MAX_FORMEN = 48
# Formarten (müssen zur Firmware passen)
RAUM, RAUM_GEWAEHLT, FENSTER, TUER, HEIZUNG, MOEBEL, GERAET, TEXT, KONFLIKT, AUSSEN, TREPPE = range(11)


def _bereich(w) -> tuple[float, float]:
    if isinstance(w, (list, tuple)):
        return float(w[0]), float(w[1])
    a, b = str(w).replace(",", ".").split()[:2]
    return float(a), float(b)


class Hausplan:
    def __init__(self, datei: Path):
        self.p = json.loads(Path(datei).read_text(encoding="utf-8"))

    # ---------------------------------------------------------------- Grunddaten
    def geschosse(self) -> list[str]:
        r = self.p.get("raeume")
        return list(r) if isinstance(r, dict) else []

    def raeume(self, geschoss: str) -> list[dict]:
        aus = []
        for r in self.p.get("raeume", {}).get(geschoss, []):
            try:
                x0, x1 = _bereich(r["x"]); y0, y1 = _bereich(r["y"])
            except Exception:
                continue
            aus.append({**r, "x0": x0, "x1": x1, "y0": y0, "y1": y1})
        return aus

    def finde_raum(self, name: str, geschoss: str | None = None) -> tuple[str, dict] | None:
        n = name.strip().lower()
        for g in ([geschoss] if geschoss else self.geschosse()):
            kand = self.raeume(g)
            for feld_genau in (True, False):
                for r in kand:
                    werte = [str(r.get(k, "")).lower() for k in ("name", "heute", "ha_bereich")]
                    if any((w == n) if feld_genau else (n in w or (w and w in n)) for w in werte if w):
                        return g, r
        return None

    def oeffnungen(self, geschoss: str) -> list[dict]:
        aus = []
        for o in self.p.get("oeffnungen", {}).get(geschoss, []):
            zahlen = [float(z) for z in re.findall(r"\d+(?:[.,]\d+)?", str(o.get("wand", "")).replace(",", "."))]
            if len(zahlen) < 2:
                continue
            w0, w1 = zahlen[-2], zahlen[-1]
            if "x" in o and isinstance(o["x"], (list, tuple, str)) and " y " in f" {o.get('wand', '')} ":
                a, b = _bereich(o["x"])
                rect = (a, w0, b, w1); lage = "h"
            elif "y" in o:
                a, b = _bereich(o["y"])
                rect = (w0, a, w1, b); lage = "v"
            elif "x" in o:
                a, b = _bereich(o["x"])
                rect = (a, w0, b, w1); lage = "h"
            else:
                continue
            aus.append({**o, "rect": rect, "lage": lage})
        return aus

    def heizkoerper(self, geschoss: str) -> list[dict]:
        hk = self.p.get("heizkoerper", {})
        aus = []
        if geschoss in hk.get("unter_fenstern_in", []):
            ohne = {x.lower() for x in hk.get("ohne_raeume", [])}
            raeume = self.raeume(geschoss)
            for o in self.oeffnungen(geschoss):
                if o.get("art") != "Fenster":
                    continue
                raum = next((r for r in raeume if r["name"] == o.get("raum")), None)
                if not raum or raum["name"].lower() in ohne or raum.get("aussen"):
                    continue
                x0, y0, x1, y1 = o["rect"]
                if o["lage"] == "h":
                    if abs(raum["y0"] - y1) < 0.4:      # Wand hinten am Raum
                        r = (x0, raum["y0"], x1, raum["y0"] + 0.1)
                    else:
                        r = (x0, raum["y1"] - 0.1, x1, raum["y1"])
                else:
                    if abs(raum["x0"] - x1) < 0.4:
                        r = (raum["x0"], y0, raum["x0"] + 0.1, y1)
                    else:
                        r = (raum["x1"] - 0.1, y0, raum["x1"], y1)
                aus.append({"raum": raum["name"], "rect": r})
        for e in hk.get("einzeln", []):
            if e.get("geschoss") == geschoss:
                try:
                    x0, x1 = _bereich(e["x"]); y0, y1 = _bereich(e["y"])
                    aus.append({"raum": e.get("name", ""), "rect": (x0, y0, x1, y1)})
                except Exception:
                    pass
        return aus

    def geraete(self, geschoss: str) -> list[dict]:
        aus = []
        for g in self.p.get("geraete", []):
            if g.get("geschoss", "EG") != geschoss:
                continue
            zahlen = [float(z) for z in re.findall(r"\d+(?:\.\d+)?", str(g.get("wand", "")))]
            if len(zahlen) < 2 or "y_mitte" not in g:
                continue
            w0 = zahlen[-2]
            b, t = float(g.get("breite", 0.5)), float(g.get("tiefe", 0.2))
            ym = float(g["y_mitte"])
            if "rechts" in g.get("wand", ""):
                r = (w0 - t, ym - b / 2, w0, ym + b / 2)
            else:
                r = (zahlen[-1], ym - b / 2, zahlen[-1] + t, ym + b / 2)
            aus.append({"name": g.get("name", g.get("typ", "")), "rect": r,
                        "oberkante": g.get("oberkante"), "raum": g.get("raum")})
        return aus

    def treppe(self) -> tuple | None:
        t = self.p.get("treppe", {}).get("bereich_ca")
        if not t:
            return None
        x0, x1 = _bereich(t["x"]); y0, y1 = _bereich(t["y"])
        return (x0, y0, x1, y1)

    # ---------------------------------------------------------------- Raum-Analyse
    def waende(self, geschoss: str, raum: dict) -> dict:
        """Je Wand (hinten/vorne/links/rechts): Länge, belegte Abschnitte, freie Abschnitte (raumbezogen in m)."""
        x0, x1, y0, y1 = raum["x0"], raum["x1"], raum["y0"], raum["y1"]
        w = {"hinten": {"laenge": x1 - x0, "belegt": []}, "vorne": {"laenge": x1 - x0, "belegt": []},
             "links": {"laenge": y1 - y0, "belegt": []}, "rechts": {"laenge": y1 - y0, "belegt": []}}

        def eintragen(rect, was, zugabe=0.0):
            a0, b0, a1, b1 = rect
            if a1 > x0 + 0.05 and a0 < x1 - 0.05:        # liegt horizontal im Raumbereich
                if y0 - 0.4 <= b1 <= y0 + 0.3 and b0 <= y0 + 0.15:
                    w["hinten"]["belegt"].append((max(a0, x0) - x0 - zugabe, min(a1, x1) - x0 + zugabe, was))
                elif y1 - 0.3 <= b0 <= y1 + 0.4 and b1 >= y1 - 0.15:
                    w["vorne"]["belegt"].append((max(a0, x0) - x0 - zugabe, min(a1, x1) - x0 + zugabe, was))
            if b1 > y0 + 0.05 and b0 < y1 - 0.05:
                if x0 - 0.4 <= a1 <= x0 + 0.3 and a0 <= x0 + 0.15:
                    w["links"]["belegt"].append((max(b0, y0) - y0 - zugabe, min(b1, y1) - y0 + zugabe, was))
                elif x1 - 0.3 <= a0 <= x1 + 0.4 and a1 >= x1 - 0.15:
                    w["rechts"]["belegt"].append((max(b0, y0) - y0 - zugabe, min(b1, y1) - y0 + zugabe, was))

        for o in self.oeffnungen(geschoss):
            art = o.get("art", "")
            if art in ("Tür", "Haustür"):
                eintragen(o["rect"], f"{art} ({o.get('raum', '')})", 0.1)
            elif art == "Fenster":
                eintragen(o["rect"], f"Fenster, Brüstung {o.get('bruestung', '?')} m")
        for h in self.heizkoerper(geschoss):
            eintragen(h["rect"], "Heizkörper")
        for g in self.geraete(geschoss):
            if (g.get("oberkante") or 0) < 1.8:
                eintragen(g["rect"], g["name"])
        for seite in w.values():
            beleg = sorted({(round(max(0.0, a), 2), round(min(seite["laenge"], b), 2), t) for a, b, t in seite["belegt"]})
            seite["belegt"] = [(round(a, 2), round(b, 2), t) for a, b, t in beleg]
            frei, pos = [], 0.0
            for a, b, t in beleg:
                if a - pos > 0.3:
                    frei.append((round(pos, 2), round(a, 2)))
                pos = max(pos, b)
            if seite["laenge"] - pos > 0.3:
                frei.append((round(pos, 2), round(seite["laenge"], 2)))
            seite["frei"] = frei
            seite["laenge"] = round(seite["laenge"], 2)
        return w

    def pruefe_moebel(self, geschoss: str, raum: dict, moebel: list[dict]) -> list[str]:
        x0, y0 = raum["x0"], raum["y0"]
        B, T = raum["x1"] - x0, raum["y1"] - y0
        probleme = []
        rects = []
        for m in moebel:
            r = (float(m["x"]), float(m["y"]), float(m["x"]) + float(m["b"]), float(m["y"]) + float(m["t"]))
            rects.append(r)
            if r[0] < -0.01 or r[1] < -0.01 or r[2] > B + 0.01 or r[3] > T + 0.01:
                probleme.append(f"{m['name']} ragt über die Raumgrenze ({B:.2f} × {T:.2f} m)")
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                a, b = rects[i], rects[j]
                if min(a[2], b[2]) - max(a[0], b[0]) > 0.02 and min(a[3], b[3]) - max(a[1], b[1]) > 0.02:
                    probleme.append(f"{moebel[i]['name']} überschneidet {moebel[j]['name']}")
        # Türen: 0,9 m Bewegungs-/Schwenkzone vor jeder Tür in den Raum hinein
        zonen = []
        for o in self.oeffnungen(geschoss):
            if o.get("art") not in ("Tür", "Haustür"):
                continue
            a0, b0, a1, b1 = o["rect"]
            if o["lage"] == "h" and a1 > raum["x0"] and a0 < raum["x1"]:
                if abs(b1 - raum["y0"]) < 0.4:
                    zonen.append((a0 - x0, 0, a1 - x0, 0.9, o.get("raum", "Tür")))
                elif abs(b0 - raum["y1"]) < 0.4:
                    zonen.append((a0 - x0, T - 0.9, a1 - x0, T, o.get("raum", "Tür")))
            if o["lage"] == "v" and b1 > raum["y0"] and b0 < raum["y1"]:
                if abs(a1 - raum["x0"]) < 0.4:
                    zonen.append((0, b0 - y0, 0.9, b1 - y0, o.get("raum", "Tür")))
                elif abs(a0 - raum["x1"]) < 0.4:
                    zonen.append((B - 0.9, b0 - y0, B, b1 - y0, o.get("raum", "Tür")))
        heiz = [(h["rect"][0] - x0 - 0.05, h["rect"][1] - y0 - 0.15, h["rect"][2] - x0 + 0.05, h["rect"][3] - y0 + 0.15)
                for h in self.heizkoerper(geschoss)]
        for m, r in zip(moebel, rects):
            for z in zonen:
                if min(r[2], z[2]) - max(r[0], z[0]) > 0.05 and min(r[3], z[3]) - max(r[1], z[1]) > 0.05:
                    probleme.append(f"{m['name']} versperrt die Tür ({z[4]})")
            for h in heiz:
                if min(r[2], h[2]) - max(r[0], h[0]) > 0.05 and min(r[3], h[3]) - max(r[1], h[1]) > 0.02:
                    probleme.append(f"{m['name']} steht vor einem Heizkörper")
        return probleme

    # ---------------------------------------------------------------- Zeichnen
    def formen(self, geschoss: str, raum: dict | None, moebel: list[dict], konflikt_namen: set[str]):
        alle = self.raeume(geschoss)
        if raum:
            vx0, vy0, vx1, vy1 = raum["x0"] - 0.6, raum["y0"] - 0.6, raum["x1"] + 0.6, raum["y1"] + 0.6
        else:
            vx0, vy0 = 0.0, 0.0
            vx1 = float(self.p.get("haus", {}).get("breite_x", 13.5)); vy1 = float(self.p.get("haus", {}).get("tiefe_y", 11.0))
        s = min(FLAECHE_B / (vx1 - vx0), (FLAECHE_H - 4) / (vy1 - vy0))
        ox = (FLAECHE_B - (vx1 - vx0) * s) / 2
        oy = (FLAECHE_H - (vy1 - vy0) * s) / 2
        f = []

        def add(art, rect, name=""):
            a0, b0, a1, b1 = rect
            a0, a1 = max(a0, vx0), min(a1, vx1); b0, b1 = max(b0, vy0), min(b1, vy1)
            if a1 <= a0 or b1 <= b0:
                return
            f.append((art, int(ox + (a0 - vx0) * s), int(oy + (b0 - vy0) * s),
                      max(2, int((a1 - a0) * s)), max(2, int((b1 - b0) * s)), name))

        def kurz(t, px):
            return t if len(t) * 8 < px else (t[: max(0, int(px / 8) - 1)] + "." if px > 30 else "")

        for r in alle:
            gew = raum is not None and r["name"] == raum["name"]
            art = RAUM_GEWAEHLT if gew else (AUSSEN if r.get("aussen") else RAUM)
            breite_px = (min(r["x1"], vx1) - max(r["x0"], vx0)) * s
            name = "" if gew and moebel else kurz(r.get("heute") or r["name"], breite_px)
            add(art, (r["x0"], r["y0"], r["x1"], r["y1"]), name)
        t = self.treppe()
        if t:
            add(TREPPE, t, "Treppe" if (t[2] - t[0]) * s > 60 else "")
        for o in self.oeffnungen(geschoss):
            add(FENSTER if o.get("art") in ("Fenster", "Glasbausteine") else TUER, o["rect"])
        for h in self.heizkoerper(geschoss):
            add(HEIZUNG, h["rect"])
        for g in self.geraete(geschoss):
            add(GERAET, g["rect"])
        if raum:
            for m in moebel:
                x0, y0 = raum["x0"] + float(m["x"]), raum["y0"] + float(m["y"])
                bpx = float(m["b"]) * s
                add(KONFLIKT if m["name"] in konflikt_namen else MOEBEL,
                    (x0, y0, x0 + float(m["b"]), y0 + float(m["t"])), kurz(m["name"], max(bpx, 70)))
            # Maße am Rand
            B, T = raum["x1"] - raum["x0"], raum["y1"] - raum["y0"]
            add(TEXT, (raum["x0"], raum["y0"] - 0.45, raum["x1"], raum["y0"] - 0.05), f"{B:.2f} m".replace(".", ","))
            add(TEXT, (raum["x0"] - 0.58, raum["y0"], raum["x0"] - 0.02, raum["y1"]), f"{T:.2f}".replace(".", ","))
        if len(f) > MAX_FORMEN:            # Text-/Nebensachen zuerst opfern: Räume bleiben, Möbel bleiben
            wichtig = [x for x in f if x[0] in (RAUM_GEWAEHLT, MOEBEL, KONFLIKT, FENSTER, TUER)]
            rest = [x for x in f if x not in wichtig]
            f = (rest[: MAX_FORMEN - len(wichtig)] + wichtig)[:MAX_FORMEN]
            f.sort(key=lambda x: (x[0] not in (RAUM, AUSSEN, RAUM_GEWAEHLT), x[0] in (MOEBEL, KONFLIKT, TEXT)))
        return f, s
