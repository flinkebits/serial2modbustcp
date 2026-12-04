#!/usr/bin/env python3
"""
modbus2neon - Viertelstundenwerte von Modbus TCP nach Neon.

Liest zur Mitte jedes 15-Minuten-Fensters die konfigurierten Holding-Register
und schreibt sie per PostgreSQL-Protokoll. Ist Neon nicht erreichbar, bleiben
die Werte in einer lokalen SQLite-Datei und werden nachgeholt.
"""

import argparse
import importlib
import json
import logging
import os
import socket
import sqlite3
import struct
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("modbus2neon")

PERIOD = timedelta(minutes=15)
PERIOD_SECONDS = int(PERIOD.total_seconds())
SAMPLE_OFFSET = timedelta(minutes=7, seconds=30)
READ_DEADLINE_MARGIN = timedelta(seconds=30)
MODBUS_RETRY = timedelta(seconds=10)
FLUSH_BACKOFF_START = 30
FLUSH_BACKOFF_MAX = 300
SPOOL_RETENTION = timedelta(days=30)
STATUS_REGISTER_COUNT = 4
DEFAULT_SPOOL_PATH = Path("/var/lib/serial2modbustcp/spool.sqlite")
DEFAULT_CONFIG_PATH = Path("/etc/serial2modbustcp/modbus2neon.json")
DEFAULT_GATEWAY_CONFIG = "config.json"
SCHEMA_PATH = Path(__file__).with_name("schema.sql")
MAX_READ_REGISTERS = 125
CONNECT_TIMEOUT_SECONDS = 10

DEFAULT_TIMESERIES_OBIS = (
    {"code": "active_power_import", "obis": "1-0:1.7.0", "art": "power"},
    {"code": "active_power_export", "obis": "1-0:2.7.0", "art": "power"},
    {"code": "active_energy_import", "obis": "1-0:1.8.0", "art": "energy"},
    {"code": "active_energy_export", "obis": "1-0:2.8.0", "art": "energy"},
    {"code": "reactive_energy_import", "obis": "1-0:3.8.0", "art": "energy"},
    {"code": "reactive_energy_export", "obis": "1-0:4.8.0", "art": "energy"},
    {"code": "reactive_power_import", "obis": "1-0:3.7.0", "art": "power"},
    {"code": "reactive_power_export", "obis": "1-0:4.7.0", "art": "power"},
    {"code": "active_power_max_import_t1", "obis": "1-0:1.6.1", "art": "power"},
    {"code": "active_power_max_import_t2", "obis": "1-0:1.6.2", "art": "power"},
    {"code": "active_power_max_export_t1", "obis": "1-0:2.6.1", "art": "power"},
    {"code": "active_power_max_export_t2", "obis": "1-0:2.6.2", "art": "power"},
    {"code": "active_power_cummax_import_t1", "obis": "1-0:1.2.1", "art": "power"},
    {"code": "active_power_cummax_import_t2", "obis": "1-0:1.2.2", "art": "power"},
    {"code": "active_power_cummax_export_t1", "obis": "1-0:2.2.1", "art": "power"},
    {"code": "active_power_cummax_export_t2", "obis": "1-0:2.2.2", "art": "power"},
)


class ModbusError(Exception):
    """Fehler bei der Modbus-TCP-Kommunikation."""


class MeterOffline(Exception):
    """Das Gateway meldet keinen verbundenen Zaehler."""


@dataclass(frozen=True)
class Quantity:
    """Eine Zeile fuer die Tabelle messgroesse."""

    code: str
    obis: str
    name: str
    einheit: str
    art: str
    register: int
    faktor: float


@dataclass(frozen=True)
class Reading:
    """Ein gepufferter Viertelstundenwert."""

    instanz: str
    obis: str
    periodenstart: datetime
    periodenende: datetime
    wert: float


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    unit_id: int
    status_register: int
    instanz: str
    quantities: Tuple[Quantity, ...]

    @property
    def known_obis(self) -> set:
        return {item.obis for item in self.quantities}


def as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("Zeitstempel ohne Zeitzone")
    return moment.astimezone(timezone.utc)


def period_for(moment: datetime) -> Tuple[datetime, datetime]:
    """15-Minuten-Fenster in UTC, das moment enthaelt. Ende ist exklusiv."""
    epoch = int(as_utc(moment).timestamp())
    start_epoch = epoch - (epoch % PERIOD_SECONDS)
    start = datetime.fromtimestamp(start_epoch, tz=timezone.utc)
    return start, start + PERIOD


def sample_time(period_start: datetime) -> datetime:
    return as_utc(period_start) + SAMPLE_OFFSET


def next_sample_time(now: datetime) -> datetime:
    """Naechster faelliger Abtastzeitpunkt. Liegt now genau darauf, ist es now."""
    start, end = period_for(now)
    current = sample_time(start)
    if as_utc(now) <= current:
        return current
    return sample_time(end)


def decode_value(high: int, low: int, faktor: float) -> float:
    """Zwei Holding-Register, wie vom Gateway als Tausendstel abgelegt."""
    raw_value = (high << 16) | low
    if raw_value & 0x80000000:
        raw_value -= 1 << 32
    return raw_value / (faktor * 1000)


def sql_statements(script: str) -> List[str]:
    statements = []
    for part in script.split(";"):
        lines = [
            line for line in part.splitlines() if not line.strip().startswith("--")
        ]
        statement = "\n".join(lines).strip()
        if statement:
            statements.append(statement)
    return statements


def ensure_sslmode(database_url: str) -> str:
    if "sslmode=" in database_url:
        return database_url
    if database_url.startswith(("postgres://", "postgresql://")):
        separator = "&" if "?" in database_url else "?"
        return f"{database_url}{separator}sslmode=require"
    return f"{database_url} sslmode=require"


def resolve_config_path(explicit_path: Optional[str]) -> Path:
    if explicit_path:
        return Path(explicit_path)
    script_dir = Path(__file__).resolve().parent
    candidates = (
        DEFAULT_CONFIG_PATH,
        script_dir / "modbus2neon.json",
        script_dir / "modbus2neon.json.example",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return DEFAULT_CONFIG_PATH


def parse_instanz(value: object) -> str:
    """Zaehlerkennung: genau vier Zeichen, ohne Leerzeichen."""
    if not isinstance(value, str) or len(value) != 4 or any(character.isspace() for character in value):
        raise ValueError("instanz muss genau 4 Zeichen ohne Leerzeichen haben")
    return value


def resolve_gateway_config(service_path: Path, service: dict) -> Path:
    raw = service.get("gateway_config", DEFAULT_GATEWAY_CONFIG)
    if not isinstance(raw, str) or not raw:
        raise ValueError("gateway_config muss ein Dateipfad sein")
    path = Path(raw)
    if not path.is_absolute():
        path = service_path.parent / path
    if path.is_file():
        return path
    example = path.with_name(path.name + ".example")
    if example.is_file():
        return example
    raise ValueError(f"Gateway-Konfiguration nicht gefunden: {path}")


def load_config(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as config_file:
            config = json.load(config_file)
    except FileNotFoundError as exc:
        raise ValueError(f"Konfiguration nicht gefunden: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Ungueltige JSON-Konfiguration: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError("Konfiguration muss ein JSON-Objekt sein")
    return config


def _local_modbus_host(host: str) -> str:
    if host in ("0.0.0.0", ""):
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


def load_settings(service: dict, gateway: dict) -> Settings:
    instanz = parse_instanz(service.get("instanz"))
    mapping = gateway.get("obis_mapping")
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("Gateway-Konfiguration enthaelt kein gueltiges obis_mapping")

    catalog = service.get("obis", DEFAULT_TIMESERIES_OBIS)
    if not isinstance(catalog, (list, tuple)) or not catalog:
        raise ValueError("obis muss eine nicht leere Liste sein")

    port = int(gateway.get("modbus_port", 502))
    if not 1 <= port <= 0xFFFF:
        raise ValueError("Port muss zwischen 1 und 65535 liegen")
    status_register = int(gateway.get("status_register", 100))
    status_end = status_register + STATUS_REGISTER_COUNT - 1
    if status_register < 0 or status_end > 0xFFFF:
        raise ValueError("Ungueltiges status_register")
    status_addresses = set(range(status_register, status_end + 1))

    seen_codes = set()
    seen_obis = set()
    quantities = []
    for entry in catalog:
        if not isinstance(entry, dict):
            raise ValueError("Eintrag in obis muss ein Objekt sein")
        code = entry.get("code")
        obis = entry.get("obis")
        art = entry.get("art")
        if not isinstance(code, str) or not code:
            raise ValueError("Messgroesse ohne code")
        if not isinstance(obis, str) or not obis:
            raise ValueError(f"Messgroesse {code} ohne OBIS-Kennzahl")
        if not isinstance(art, str) or not art:
            raise ValueError(f"Messgroesse {code} ohne art")
        if code in seen_codes:
            raise ValueError(f"code mehrfach vergeben: {code}")
        if obis in seen_obis:
            raise ValueError(f"OBIS-Kennzahl mehrfach vergeben: {obis}")
        seen_codes.add(code)
        seen_obis.add(obis)
        item = mapping.get(obis)
        if not isinstance(item, dict):
            raise ValueError(f"OBIS-Kennzahl fehlt im obis_mapping: {obis}")
        encoding = item.get("encoding", "scaled")
        if encoding != "scaled":
            raise ValueError(
                f"{obis} hat encoding {encoding}; gespeichert werden nur skalierte Messwerte",
            )
        register = item.get("register")
        if not isinstance(register, int) or not 0 <= register <= 0xFFFE:
            raise ValueError(f"Ungueltige Registeradresse fuer {obis}")
        if status_addresses.intersection((register, register + 1)):
            raise ValueError(f"Statusregister ueberlappt {obis}")
        faktor = item.get("factor", 1)
        if not isinstance(faktor, (int, float)) or isinstance(faktor, bool) or faktor == 0:
            raise ValueError(f"Ungueltiger Faktor fuer {obis}")
        quantities.append(
            Quantity(
                code=code,
                obis=obis,
                name=str(item.get("name", obis)),
                einheit=str(item.get("unit", "")),
                art=art,
                register=register,
                faktor=float(faktor),
            )
        )

    return Settings(
        host=_local_modbus_host(str(gateway.get("modbus_host", "127.0.0.1"))),
        port=port,
        unit_id=1,
        status_register=status_register,
        instanz=instanz,
        quantities=tuple(quantities),
    )


def load_service_settings(service_path: Path) -> Settings:
    service = load_config(service_path)
    gateway = load_config(resolve_gateway_config(service_path, service))
    return load_settings(service, gateway)


class ModbusTcpClient:
    """Minimaler Modbus-TCP-Client fuer Holding Register (Function Code 3)."""

    def __init__(self, host: str, port: int, unit_id: int, timeout: float):
        self.host = host
        self.port = port
        self.unit_id = unit_id
        self.timeout = timeout
        self._socket: Optional[socket.socket] = None
        self._transaction_id = 0

    def connect(self) -> None:
        self.close()
        self._socket = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self._socket.settimeout(self.timeout)

    def close(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    @property
    def is_connected(self) -> bool:
        return self._socket is not None

    def _receive_exactly(self, size: int) -> bytes:
        if self._socket is None:
            raise ModbusError("Keine Verbindung")
        result = bytearray()
        while len(result) < size:
            chunk = self._socket.recv(size - len(result))
            if not chunk:
                raise ModbusError("Server hat die Verbindung geschlossen")
            result.extend(chunk)
        return bytes(result)

    def read_holding_registers(self, address: int, count: int) -> List[int]:
        if self._socket is None:
            raise ModbusError("Keine Verbindung")
        if not 1 <= count <= MAX_READ_REGISTERS:
            raise ValueError("Ungueltige Anzahl Register")

        self._transaction_id = (self._transaction_id % 0xFFFF) + 1
        request_pdu = struct.pack(">BHH", 3, address, count)
        request = struct.pack(
            ">HHHB",
            self._transaction_id,
            0,
            len(request_pdu) + 1,
            self.unit_id,
        ) + request_pdu
        self._socket.sendall(request)

        response_header = self._receive_exactly(7)
        transaction_id, protocol_id, length, unit_id = struct.unpack(">HHHB", response_header)
        if transaction_id != self._transaction_id or protocol_id != 0 or unit_id != self.unit_id:
            raise ModbusError("Unerwarteter Modbus-Kopf")
        expected_length = count * 2 + 3
        if length not in (3, expected_length):
            raise ModbusError("Ungueltige Antwortlaenge")

        response_pdu = self._receive_exactly(length - 1)
        function_code = response_pdu[0]
        if function_code == 0x83:
            exception_code = response_pdu[1] if len(response_pdu) > 1 else -1
            raise ModbusError(f"Modbus-Ausnahme fuer Function Code 3: {exception_code}")
        if function_code != 3 or len(response_pdu) < 2:
            raise ModbusError("Unerwartete Modbus-Antwort")
        byte_count = response_pdu[1]
        register_data = response_pdu[2:]
        if byte_count != count * 2 or len(register_data) != byte_count:
            raise ModbusError("Unvollstaendige Registerdaten")
        return list(struct.unpack(f">{count}H", register_data))


def build_read_ranges(addresses: Sequence[int]) -> List[Tuple[int, int]]:
    sorted_addresses = sorted(set(addresses))
    ranges: List[Tuple[int, int]] = []
    index = 0
    while index < len(sorted_addresses):
        start = sorted_addresses[index]
        end = start + 1
        index += 1
        while index < len(sorted_addresses):
            candidate = sorted_addresses[index]
            if candidate - start >= MAX_READ_REGISTERS:
                break
            end = candidate + 1
            index += 1
        ranges.append((start, end - start))
    return ranges


def read_registers(client: ModbusTcpClient, addresses: Sequence[int]) -> Dict[int, int]:
    registers: Dict[int, int] = {}
    for start, count in build_read_ranges(addresses):
        values = client.read_holding_registers(start, count)
        registers.update((start + offset, value) for offset, value in enumerate(values))
    return registers


def sample_period(
    client: ModbusTcpClient,
    settings: Settings,
    periodenstart: datetime,
    periodenende: datetime,
) -> List[Reading]:
    addresses = [settings.status_register]
    for quantity in settings.quantities:
        addresses.extend((quantity.register, quantity.register + 1))
    if not client.is_connected:
        client.connect()
    registers = read_registers(client, addresses)
    if not registers.get(settings.status_register):
        raise MeterOffline("Zaehler nicht verbunden")

    readings = []
    for quantity in settings.quantities:
        try:
            high = registers[quantity.register]
            low = registers[quantity.register + 1]
        except KeyError as exc:
            raise ModbusError(f"Register {quantity.register} fehlt in der Antwort") from exc
        readings.append(
            Reading(
                instanz=settings.instanz,
                obis=quantity.obis,
                periodenstart=periodenstart,
                periodenende=periodenende,
                wert=decode_value(high, low, quantity.faktor),
            )
        )
    return readings


class Spool:
    """Lokaler Puffer, der einen Neustart und einen Neon-Ausfall uebersteht."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(path)
        columns = [row[1] for row in self._conn.execute("PRAGMA table_info(spool)")]
        if columns and "instanz" not in columns:
            logger.warning("Bestehender Spool ohne instanz wird verworfen")
            self._conn.execute("DROP TABLE spool")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS spool (
                instanz TEXT NOT NULL,
                obis TEXT NOT NULL,
                periodenstart INTEGER NOT NULL,
                periodenende INTEGER NOT NULL,
                wert REAL NOT NULL,
                UNIQUE (instanz, obis, periodenstart)
            )
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def add(self, readings: Sequence[Reading], now: datetime) -> None:
        self._purge(as_utc(now))
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO spool (instanz, obis, periodenstart, periodenende, wert)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (instanz, obis, periodenstart) DO UPDATE SET
                    periodenende = excluded.periodenende,
                    wert = excluded.wert
                """,
                [
                    (
                        reading.instanz,
                        reading.obis,
                        int(reading.periodenstart.timestamp()),
                        int(reading.periodenende.timestamp()),
                        reading.wert,
                    )
                    for reading in readings
                ],
            )

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM spool").fetchone()
        return int(row[0])

    def pending(self) -> bool:
        return self.count() > 0

    def has_period(self, instanz: str, periodenstart: datetime, obis_codes: set) -> bool:
        if not obis_codes:
            return False
        rows = self._conn.execute(
            "SELECT obis FROM spool WHERE instanz = ? AND periodenstart = ?",
            (instanz, int(as_utc(periodenstart).timestamp())),
        ).fetchall()
        return obis_codes <= {row[0] for row in rows}

    def pending_groups(self) -> List[List[Reading]]:
        cursor = self._conn.execute(
            """
            SELECT instanz, obis, periodenstart, periodenende, wert
            FROM spool
            ORDER BY instanz, periodenstart, obis
            """
        )
        groups: List[List[Reading]] = []
        current_key: Optional[Tuple[str, int]] = None
        bucket: List[Reading] = []
        for instanz, obis, start, end, wert in cursor:
            key = (instanz, start)
            if key != current_key:
                if bucket:
                    groups.append(bucket)
                bucket = []
                current_key = key
            bucket.append(
                Reading(
                    instanz=instanz,
                    obis=obis,
                    periodenstart=datetime.fromtimestamp(start, tz=timezone.utc),
                    periodenende=datetime.fromtimestamp(end, tz=timezone.utc),
                    wert=wert,
                )
            )
        if bucket:
            groups.append(bucket)
        return groups

    def delete(self, readings: Sequence[Reading]) -> None:
        with self._conn:
            self._conn.executemany(
                "DELETE FROM spool WHERE instanz = ? AND obis = ? AND periodenstart = ?",
                [
                    (reading.instanz, reading.obis, int(reading.periodenstart.timestamp()))
                    for reading in readings
                ],
            )

    def _purge(self, now: datetime) -> None:
        cutoff = int((now - SPOOL_RETENTION).timestamp())
        cursor = self._conn.execute(
            "DELETE FROM spool WHERE periodenstart < ?",
            (cutoff,),
        )
        self._conn.commit()
        if cursor.rowcount:
            logger.warning(
                "Spool: %d Werte aelter als %d Tage verworfen",
                cursor.rowcount,
                SPOOL_RETENTION.days,
            )


def align_messung_schema(connection) -> None:
    """Ergaenzt instanz, wenn messung noch aus dem aelteren Schema stammt."""
    columns = {
        row[0]
        for row in connection.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'messung'
            """
        )
    }
    if "instanz" not in columns:
        connection.execute("ALTER TABLE messung ADD COLUMN instanz char(4)")
    primary_key = [
        row[0]
        for row in connection.execute(
            """
            SELECT a.attname
            FROM pg_index i
            JOIN pg_attribute a
              ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
            WHERE i.indrelid = 'messung'::regclass
              AND i.indisprimary
            ORDER BY array_position(i.indkey, a.attnum)
            """
        )
    ]
    if primary_key == ["instanz", "messgroesse_id", "periodenstart"]:
        return
    missing = connection.execute(
        "SELECT COUNT(*) FROM messung WHERE instanz IS NULL"
    ).fetchone()[0]
    if missing:
        raise RuntimeError(
            "messung enthaelt Zeilen ohne instanz und muss neu angelegt werden"
        )
    connection.execute("ALTER TABLE messung DROP CONSTRAINT messung_pkey")
    connection.execute("ALTER TABLE messung ALTER COLUMN instanz SET NOT NULL")
    connection.execute(
        "ALTER TABLE messung ADD PRIMARY KEY (instanz, messgroesse_id, periodenstart)"
    )
    connection.execute("ALTER TABLE messung DROP CONSTRAINT IF EXISTS messung_instanz_4")
    connection.execute(
        """
        ALTER TABLE messung
        ADD CONSTRAINT messung_instanz_4
        CHECK (char_length(btrim(instanz)) = 4)
        """
    )


def flush_spool(
    spool: Spool,
    write_period: Callable[[Sequence[Reading]], None],
    known_obis: set,
) -> int:
    """Schreibt gepufferte Perioden der Reihe nach. Ein Fehler stoppt den Durchgang."""
    written = 0
    for rows in spool.pending_groups():
        known = [row for row in rows if row.obis in known_obis]
        unknown = sorted({row.obis for row in rows if row.obis not in known_obis})
        if unknown:
            logger.warning("Spool enthaelt unbekannte OBIS-Kennzahlen: %s", ", ".join(unknown))
        if not known:
            continue
        write_period(known)
        spool.delete(known)
        written += len(known)
    return written


class NeonSink:
    """Eine gehaltene PostgreSQL-Verbindung. Nach einem Fehler wird neu verbunden."""

    def __init__(self, database_url: str, schema_sql: str, quantities: Sequence[Quantity]):
        self._url = ensure_sslmode(database_url)
        self._schema_sql = schema_sql
        self._quantities = list(quantities)
        self._conn = None

    def close(self) -> None:
        if self._conn is not None and not self._conn.closed:
            self._conn.close()
        self._conn = None

    def write_period(self, readings: Sequence[Reading]) -> None:
        connection = self._connection()
        try:
            with connection.transaction():
                self._upsert_catalog(connection)
                self._insert_readings(connection, readings)
        except Exception:
            self.close()
            raise

    def _connection(self):
        if self._conn is not None and not self._conn.closed:
            return self._conn
        psycopg = importlib.import_module("psycopg")
        connection = psycopg.connect(
            self._url,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            application_name="modbus2neon",
        )
        try:
            for statement in sql_statements(self._schema_sql):
                connection.execute(statement)
            align_messung_schema(connection)
            connection.commit()
        except Exception:
            connection.close()
            raise
        self._conn = connection
        return connection

    def _upsert_catalog(self, connection) -> None:
        for quantity in self._quantities:
            connection.execute(
                """
                INSERT INTO messgroesse (
                    code, obis, name, einheit, art, modbus_register, faktor
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (obis) DO UPDATE SET
                    code = EXCLUDED.code,
                    name = EXCLUDED.name,
                    einheit = EXCLUDED.einheit,
                    art = EXCLUDED.art,
                    modbus_register = EXCLUDED.modbus_register,
                    faktor = EXCLUDED.faktor
                """,
                (
                    quantity.code,
                    quantity.obis,
                    quantity.name,
                    quantity.einheit,
                    quantity.art,
                    quantity.register,
                    quantity.faktor,
                ),
            )

    def _insert_readings(self, connection, readings: Sequence[Reading]) -> None:
        for reading in readings:
            cursor = connection.execute(
                """
                INSERT INTO messung (
                    instanz, messgroesse_id, periodenstart, periodenende, wert
                )
                SELECT %s, id, %s, %s, %s FROM messgroesse WHERE obis = %s
                ON CONFLICT (instanz, messgroesse_id, periodenstart) DO UPDATE SET
                    periodenende = EXCLUDED.periodenende,
                    wert = EXCLUDED.wert
                RETURNING messgroesse_id
                """,
                (
                    reading.instanz,
                    reading.periodenstart,
                    reading.periodenende,
                    reading.wert,
                    reading.obis,
                ),
            )
            if cursor.fetchone() is None:
                raise RuntimeError(f"Messgroesse nicht im Katalog: {reading.obis}")


def run(
    settings: Settings,
    spool: Spool,
    client: ModbusTcpClient,
    sink: NeonSink,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> None:
    backoff = FLUSH_BACKOFF_START
    next_flush = clock()
    next_modbus = clock()
    handled: Optional[datetime] = None

    while True:
        now = clock()
        start, end = period_for(now)
        sample_at = sample_time(start)
        deadline = end - READ_DEADLINE_MARGIN
        wakes = []

        if handled == start or spool.has_period(settings.instanz, start, settings.known_obis):
            handled = start
            wakes.append(sample_time(end))
        elif now < sample_at:
            wakes.append(sample_at)
        elif now >= deadline:
            logger.error("Periode %s ohne Messwert ausgelassen", start.isoformat())
            handled = start
            wakes.append(sample_time(end))
        elif now < next_modbus:
            wakes.append(next_modbus)
        else:
            try:
                readings = sample_period(client, settings, start, end)
                spool.add(readings, clock())
                handled = start
                next_flush = clock()
                backoff = FLUSH_BACKOFF_START
                logger.info("Periode %s gepuffert (%d Werte)", start.isoformat(), len(readings))
            except (OSError, ModbusError, MeterOffline) as exc:
                client.close()
                logger.warning("Messwert nicht gelesen: %s", exc)
                next_modbus = min(clock() + MODBUS_RETRY, deadline)
                wakes.append(next_modbus)

        now = clock()
        if spool.pending() and now >= next_flush:
            try:
                written = flush_spool(spool, sink.write_period, settings.known_obis)
                if written:
                    logger.info("Neon: %d Werte geschrieben", written)
                backoff = FLUSH_BACKOFF_START
            except Exception as exc:
                logger.error("Neon nicht erreichbar: %s", exc)
                next_flush = clock() + timedelta(seconds=backoff)
                backoff = min(backoff * 2, FLUSH_BACKOFF_MAX)
                wakes.append(next_flush)
        elif spool.pending():
            wakes.append(next_flush)

        now = clock()
        if not wakes:
            continue
        delay = min((item - now).total_seconds() for item in wakes)
        if delay > 0:
            sleep(delay)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Liest Modbus-TCP-Register und schreibt Viertelstundenwerte nach Neon.",
    )
    parser.add_argument(
        "-c",
        "--config",
        help=(
            "Konfiguration des Dienstes; Standard: "
            "/etc/serial2modbustcp/modbus2neon.json oder lokale modbus2neon.json(.example)"
        ),
    )
    parser.add_argument(
        "--spool",
        type=Path,
        default=DEFAULT_SPOOL_PATH,
        help=f"SQLite-Puffer (Standard: {DEFAULT_SPOOL_PATH})",
    )
    parser.add_argument("-d", "--debug", action="store_true", help="Debug-Logging aktivieren")
    return parser.parse_args()


def main() -> int:
    args = parse_arguments()
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        logger.critical("DATABASE_URL ist nicht gesetzt")
        return 1

    try:
        config_path = resolve_config_path(args.config)
        settings = load_service_settings(config_path)
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.critical("Konfiguration: %s", exc)
        return 1

    try:
        spool = Spool(args.spool)
    except OSError as exc:
        logger.critical("Spool %s nicht angelegt: %s", args.spool, exc)
        return 1

    client = ModbusTcpClient(settings.host, settings.port, settings.unit_id, timeout=3)
    sink = NeonSink(database_url, schema_sql, settings.quantities)
    logger.info(
        "modbus2neon gestartet, Instanz %s, %d Messgroessen, Modbus %s:%d, Spool %s",
        settings.instanz,
        len(settings.quantities),
        settings.host,
        settings.port,
        args.spool,
    )
    try:
        run(settings, spool, client, sink)
    except KeyboardInterrupt:
        logger.info("Beendet")
        return 0
    finally:
        client.close()
        sink.close()
        spool.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
