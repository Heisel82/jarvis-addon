# Fester Stand, damit das Add-on in einem Jahr noch genauso gebaut wird (amd64 und aarch64 in einem Image).
FROM ghcr.io/home-assistant/base-python:3.14-alpine3.23

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# Zeitzonen: ohne tzdata gingen Timer, Nachtruhe und Termine nach der falschen Uhr
RUN apk add --no-cache tzdata

# Erst die Pakete (bleiben bei Programm-Updates im Zwischenspeicher). Nur fertige Pakete, nichts wird übersetzt.
COPY app/requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir --only-binary=:all: -r /app/requirements.txt

COPY app/ /app/
COPY run.sh /run.sh

# Windows-Zeilenenden und fehlendes Ausführrecht abfangen; Probe-Import, damit ein Fehler beim Bauen auffällt
RUN sed -i 's/\r$//' /run.sh \
    && chmod a+x /run.sh \
    && cd /app \
    && JARVIS_DATEN=/tmp/probe python3 -c "import bot" \
    && rm -rf /tmp/probe

WORKDIR /app

LABEL \
    org.opencontainers.image.title="Jarvis" \
    org.opencontainers.image.description="Persönlicher Sprachassistent für Home Assistant"

CMD [ "/run.sh" ]
