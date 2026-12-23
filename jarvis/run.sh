#!/command/with-contenv bash
# Startet Jarvis und startet ihn neu, falls er doch einmal stehen bleibt.
cd /app || exit 1

# Den Eintrag „Jarvis“ in der Seitenleiste selbst einschalten, damit ihn niemand suchen muss.
python3 - <<'PY' || true
import json, os, urllib.request
try:
    r = urllib.request.Request("http://supervisor/addons/self/options", method="POST",
                               data=json.dumps({"ingress_panel": True}).encode(),
                               headers={"Authorization": "Bearer " + os.environ.get("SUPERVISOR_TOKEN", ""),
                                        "Content-Type": "application/json"})
    urllib.request.urlopen(r, timeout=15).read()
except Exception as fehler:
    print("Seitenleiste nicht eingeschaltet:", type(fehler).__name__)
PY

kind=0
beenden() {
    [ "$kind" -ne 0 ] && kill -TERM "$kind" 2>/dev/null
    wait "$kind" 2>/dev/null
    exit 0
}
trap beenden TERM INT

pause=5
while true; do
    beginn=$(date +%s)
    python3 /app/bot.py &
    kind=$!
    wait "$kind"
    code=$?
    # lief er länger als 5 Minuten, war es kein Startfehler: wieder schnell neu starten
    if [ $(( $(date +%s) - beginn )) -gt 300 ]; then pause=5; fi
    echo "Jarvis wurde beendet (Code ${code}). Neustart in ${pause} Sekunden."
    sleep "$pause" &
    wait $!
    pause=$(( pause * 2 ))
    if [ "$pause" -gt 60 ]; then pause=60; fi
done
