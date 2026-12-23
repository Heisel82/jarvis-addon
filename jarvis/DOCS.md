# Jarvis

Jarvis ist Ihr Sprachassistent. Dieses Add-on ist sein Gehirn: Es versteht Ihre Fragen, schaltet Geräte und antwortet
über das Jarvis-Gerät.

## So geht es los

1. Auf **Installieren** drücken. Das dauert beim ersten Mal einige Minuten.
2. Diese drei Schalter einschalten: **Beim Booten starten**, **Watchdog** (startet Jarvis neu, falls er hängt) und
   **In der Seitenleiste anzeigen**.
3. Auf **Starten** drücken.
4. Links in der Seitenleiste **Jarvis** öffnen. Die Seite führt Sie durch den Rest und sagt bei jedem Schritt, was zu tun ist.

## Was Sie sagen können

- „Hey Jarvis, mach das Licht im Flur für eine Stunde an.“
- „Hey Jarvis, stell einen Timer auf zehn Minuten.“
- „Hey Jarvis, was steht morgen im Kalender?“
- „Hey Jarvis, setz Milch auf die Aufgabenliste.“
- „Hey Jarvis, gute Nacht.“ – er sagt, ob noch Fenster offen oder Lichter an sind.
- „Hey Jarvis, sag mir abends nicht mehr die Termine an.“ – er stellt es für Sie um.
- „Hey Jarvis, mach einen Selbsttest.“

Jarvis bietet nur an, was es in Ihrem Home Assistant auch gibt. Kommt später ein Kalender oder eine Kamera dazu, merkt er
das nach etwa zehn Minuten von selbst.

## Was Jarvis nie tut

Türschlösser, Türöffner, Tore, die Alarmanlage und Grundeinstellungen der Heizung schaltet er nicht. Personen auf
Kamerabildern beschreibt er nur, er sagt nie, wer es ist. Zwischen 22 und 7 Uhr meldet er sich von selbst nur bei
Türklingel und Timer.

Jarvis erkennt solche Geräte an ihrer Art und an ihrem Namen. Hat zum Beispiel ein Türöffner in Home Assistant einen Namen, dem man
das nicht ansieht („Relais 3“), geben Sie ihm bitte einen eindeutigen Namen wie „Türöffner“.

## Schlüssel und Kosten

Jarvis denkt mit Claude von der Firma Anthropic. Dafür braucht er einen Schlüssel mit Guthaben. Ist das Startguthaben
aufgebraucht, sagt Jarvis Bescheid. Den eigenen Schlüssel tragen Sie auf der Jarvis-Seite ein; er gilt sofort.

Ihre gesprochenen Sätze, die Namen und Zustände der dafür nötigen Geräte und angeforderte Kamerabilder werden zur Beantwortung
an Anthropic geschickt. Der Schlüssel liegt nur in diesem Add-on (und in Ihren Home-Assistant-Sicherungen).

## Wenn etwas nicht klappt

| Was passiert | Was hilft |
|---|---|
| Jarvis sagt, sein Schlüssel fehlt oder ist aufgebraucht | Jarvis-Seite öffnen und einen Schlüssel eintragen |
| Jarvis sagt, er kommt nicht ins Internet | Router prüfen, dann noch einmal fragen |
| Jarvis hört „Hey Jarvis“ nicht | Ist das Mikrofon am Gerät stumm geschaltet? |
| Jarvis antwortet gar nicht | Hier auf **Neu starten** drücken und eine Minute warten |
| Es hilft alles nichts | Reiter **Protokoll** öffnen: Dort steht, was schiefgeht |
