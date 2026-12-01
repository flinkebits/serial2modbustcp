-- Katalog der Messgroessen. Weitere Groessen sind weitere Zeilen, keine neuen Spalten.

CREATE TABLE IF NOT EXISTS messgroesse (
    id smallserial PRIMARY KEY,
    code text NOT NULL UNIQUE,
    obis text NOT NULL UNIQUE,
    name text NOT NULL,
    einheit text NOT NULL,
    art text NOT NULL,
    modbus_register integer NOT NULL,
    faktor double precision NOT NULL
);

-- Ein Schnappschuss pro Messgroesse und Viertelstunde. Zeiten sind UTC.
-- date_bin ist an den Unix-Epoch gebunden und unabhaengig von der Session-Zeitzone.

CREATE TABLE IF NOT EXISTS messung (
    instanz char(4) NOT NULL,
    messgroesse_id smallint NOT NULL REFERENCES messgroesse (id),
    periodenstart timestamptz NOT NULL,
    periodenende timestamptz NOT NULL,
    wert double precision NOT NULL,
    PRIMARY KEY (instanz, messgroesse_id, periodenstart),
    CONSTRAINT messung_instanz_4 CHECK (char_length(btrim(instanz)) = 4),
    CONSTRAINT messung_periode_15min CHECK (
        periodenende = periodenstart + interval '15 minutes'
        AND periodenstart = date_bin(
            interval '15 minutes',
            periodenstart,
            timestamptz '1970-01-01 00:00:00+00'
        )
    )
);
