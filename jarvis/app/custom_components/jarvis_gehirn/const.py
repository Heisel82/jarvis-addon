"""Feste Werte der Integration „Jarvis Gehirn“."""

DOMAIN = "jarvis_gehirn"
NAME = "Jarvis Gehirn"

# Diese Datei schreibt das Jarvis-Add-on beim Start neben die Integration:
# {"url": "http://<name-des-add-ons>:8781"}
ADRESSDATEI = "adresse.json"
STANDARD_ADRESSE = "http://local-jarvis:8781"

ZEIT_VERBINDEN = 5   # Sekunden, bis „nicht erreichbar“ feststeht
ZEIT_GESAMT = 60     # Sekunden, die das Gehirn höchstens nachdenken darf

SATZ_NICHT_ERREICHBAR = (
    "Mein Gehirn antwortet gerade nicht. Bitte schauen Sie in Home Assistant nach, "
    "ob Jarvis dort läuft."
)
SATZ_ZU_LANGSAM = "Das dauert mir gerade zu lange. Bitte fragen Sie mich gleich noch einmal."
