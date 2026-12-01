# Stromzaehler-modbus

Gateway von D0/IEC 62056-21 zu Modbus TCP.

## Gateway manuell mit Wertausgabe starten

Mit `-v` gibt das Gateway bei jedem Lesezyklus alle konfigurierten OBIS-Werte
auf `stdout` aus. Nicht im aktuellen Telegramm ermittelte Werte erscheinen als
`n/a`. Zusätzlich ermittelte, aber nicht konfigurierte OBIS-Werte werden
separat aufgeführt.

```bash
python3 serial2modbustcp.py -c ./config.json -v
```

Der systemd-Dienst verwendet diesen Modus nicht.

## Modbus-Werte live testen

Der Testclient verwendet ausschließlich die Python-Standardbibliothek und
benötigt weder ein Virtual Environment noch zusätzliche Pakete:

```bash
./test/modbus_live_test.py
```

Er verwendet zuerst `/etc/serial2modbustcp/config.json`. Ist diese Datei nicht
vorhanden, werden eine lokale `config.json` oder `config.json.example`
verwendet. Ein in der Konfiguration eingetragenes `0.0.0.0` wird für den
lokalen Test automatisch als `127.0.0.1` angesprochen.

Einen Server auf einem anderen Rechner testen:

```bash
./test/modbus_live_test.py --host 192.168.1.50
```

Weitere nützliche Optionen:

```bash
# Nur einen Messwert-Snapshot ausgeben
./test/modbus_live_test.py --once

# Andere Konfiguration und Aktualisierung alle fünf Sekunden
./test/modbus_live_test.py --config ./config.json --interval 5
```

Der Client liest die OBIS-Zuordnung, Skalierungsfaktoren, den Modbus-Port und
die Adresse der Statusregister aus derselben JSON-Konfiguration wie der
Server. `Strg+C` beendet die Live-Anzeige.

## Viertelstundenwerte nach Neon

`modbus2neon.py` ist ein eigener Dienst. Er liest zur Mitte jeder
Viertelstunde (`:07:30`, `:22:30`, `:37:30`, `:52:30` UTC) die in
`modbus2neon.json` genannten Holding-Register und schreibt den dekodierten
Stand nach Neon. Wirk- und Blindenergie sind die Zaehlerstaende zum
Abtastzeitpunkt.

Jede Zeile in `messung` traegt die vierstellige `instanz` des Zaehlers sowie
`periodenstart` und `periodenende` in UTC. Die Periode ist fest 15 Minuten.
Die Messgroesse steht in `messgroesse` (`einheit`, `art`, `faktor`) und ist
ueber `messgroesse_id` verknuepft. Weitere Groessen sind weitere Eintraege in
`obis`. Fehlt die Liste, gelten die acht Leistungs- und Energiewerte aus
`modbus2neon.json.example`.

Zwei Konfigurationsdateien:

- `config.json` beschreibt den Zaehler und die Modbus-Register.
- `modbus2neon.json` nennt `instanz` (genau vier Zeichen) und verweist mit
  `gateway_config` auf die Zaehlerdatei.

Ein `modbus_host` von `0.0.0.0` wird lokal als `127.0.0.1` gelesen. Ein
zweiter Zaehler bekommt eine eigene `modbus2neon.json` mit eigener `instanz`.

Die Verbindung steht in `/etc/serial2modbustcp/neon.env` als `DATABASE_URL`
(direkte Neon-Verbindung, `sslmode=require`). Ist Neon nicht erreichbar,
landet der Satz in `/var/lib/serial2modbustcp/spool.sqlite` und wird
nachgeholt. Eintraege, die aelter als 30 Tage sind, werden verworfen.

```bash
sudo systemctl start modbus2neon.service
sudo journalctl -u modbus2neon.service -f
```

