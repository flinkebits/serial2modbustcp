#!/usr/bin/env python3
"""Perioden, Register-Dekodierung und Spool von modbus2neon, ohne Neon."""

import json
import logging
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import modbus2neon as neon

logging.getLogger("modbus2neon").setLevel(logging.CRITICAL)


def utc(year, month, day, hour, minute, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


class PeriodTest(unittest.TestCase):
    def test_midpoint_belongs_to_opened_quarter(self):
        start, end = neon.period_for(utc(2026, 11, 30, 10, 7, 30))
        self.assertEqual(start, utc(2026, 11, 30, 10, 0))
        self.assertEqual(end, utc(2026, 11, 30, 10, 15))

    def test_exact_quarter_boundary_opens_the_new_period(self):
        start, end = neon.period_for(utc(2026, 11, 30, 10, 15))
        self.assertEqual(start, utc(2026, 11, 30, 10, 15))
        self.assertEqual(end, utc(2026, 11, 30, 10, 30))

    def test_just_after_quarter_boundary_stays_in_the_new_period(self):
        start, end = neon.period_for(utc(2026, 11, 30, 10, 15, 1))
        self.assertEqual(start, utc(2026, 11, 30, 10, 15))
        self.assertEqual(end, utc(2026, 11, 30, 10, 30))

    def test_sample_time_is_due_exactly_at_the_midpoint(self):
        self.assertEqual(
            neon.next_sample_time(utc(2026, 11, 30, 10, 7, 30)),
            utc(2026, 11, 30, 10, 7, 30),
        )

    def test_sample_time_moves_to_the_next_quarter_just_after_the_midpoint(self):
        self.assertEqual(
            neon.next_sample_time(utc(2026, 11, 30, 10, 7, 31)),
            utc(2026, 11, 30, 10, 22, 30),
        )


class DecodeTest(unittest.TestCase):
    def test_scaled_register_pair_roundtrip(self):
        raw = int(12.345 * 1000) & 0xFFFFFFFF
        value = neon.decode_value(raw >> 16, raw & 0xFFFF, 1)
        self.assertAlmostEqual(value, 12.345)

    def test_negative_scaled_register_pair(self):
        raw = int(-1.5 * 1000) & 0xFFFFFFFF
        value = neon.decode_value(raw >> 16, raw & 0xFFFF, 1)
        self.assertAlmostEqual(value, -1.5)

    def test_factor_scales_the_stored_thousandths(self):
        raw = int(2.5 * 10 * 1000) & 0xFFFFFFFF
        value = neon.decode_value(raw >> 16, raw & 0xFFFF, 10)
        self.assertAlmostEqual(value, 2.5)


class SpoolTest(unittest.TestCase):
    def test_failed_write_keeps_the_row_until_a_later_write_succeeds(self):
        with tempfile.TemporaryDirectory() as directory:
            spool = neon.Spool(Path(directory) / "spool.sqlite")
            start, end = neon.period_for(utc(2026, 11, 30, 10, 7, 30))
            first = neon.Reading("ZA01", "1-0:1.7.0", start, end, 1.25)
            updated = neon.Reading("ZA01", "1-0:1.7.0", start, end, 1.5)
            spool.add([first], utc(2026, 11, 30, 10, 7, 30))
            spool.add([updated], utc(2026, 11, 30, 10, 7, 30))
            self.assertEqual(spool.count(), 1)

            attempts = []

            def write_period(rows):
                attempts.append([(row.instanz, row.wert) for row in rows])
                if len(attempts) == 1:
                    raise OSError("neon down")

            with self.assertRaises(OSError):
                neon.flush_spool(spool, write_period, {"1-0:1.7.0"})
            self.assertEqual(spool.count(), 1)

            written = neon.flush_spool(spool, write_period, {"1-0:1.7.0"})
            self.assertEqual(written, 1)
            self.assertEqual(spool.count(), 0)
            self.assertEqual(attempts, [[("ZA01", 1.5)], [("ZA01", 1.5)]])
            spool.close()


class SchedulerTest(unittest.TestCase):
    def test_outage_is_retried_without_sampling_the_same_period_again(self):
        quantity = neon.Quantity(
            "active_power_import",
            "1-0:1.7.0",
            "Wirkleistung Bezug",
            "kW",
            "power",
            4,
            1.0,
        )
        settings = neon.Settings("127.0.0.1", 502, 1, 100, "ZA01", (quantity,))
        moment = utc(2026, 11, 30, 10, 7, 30)

        class Clock:
            def __init__(self):
                self.now = moment

            def __call__(self):
                return self.now

        clock = Clock()
        writes = []

        def write_period(rows):
            writes.append(len(rows))
            if len(writes) == 1:
                raise OSError("neon down")

        def sample_period(client, active_settings, periodenstart, periodenende):
            return [
                neon.Reading(active_settings.instanz, item.obis, periodenstart, periodenende, 3.0)
                for item in active_settings.quantities
            ]

        def sleep(seconds):
            clock.now += timedelta(seconds=seconds)
            if seconds > neon.FLUSH_BACKOFF_START:
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as directory:
            spool = neon.Spool(Path(directory) / "spool.sqlite")
            sink = type("Sink", (), {"write_period": staticmethod(write_period)})()
            with patch("modbus2neon.sample_period", side_effect=sample_period) as sampled:
                with self.assertRaises(KeyboardInterrupt):
                    neon.run(
                        settings,
                        spool,
                        client=object(),
                        sink=sink,
                        sleep=sleep,
                        clock=clock,
                    )
            self.assertEqual(sampled.call_count, 1)
            self.assertEqual(writes, [1, 1])
            self.assertEqual(spool.count(), 0)
            spool.close()


class ExampleConfigTest(unittest.TestCase):
    def test_example_lists_the_eight_quantities(self):
        path = Path(__file__).resolve().parent.parent / "modbus2neon.json.example"
        settings = neon.load_service_settings(path)
        self.assertEqual(settings.instanz, "ZA01")
        self.assertEqual(
            [item.obis for item in settings.quantities],
            [entry["obis"] for entry in neon.DEFAULT_TIMESERIES_OBIS],
        )
        self.assertEqual(settings.host, "127.0.0.1")
        by_obis = {item.obis: item for item in settings.quantities}
        self.assertEqual(by_obis["1-0:1.8.0"].einheit, "kWh")
        self.assertEqual(by_obis["1-0:1.8.0"].art, "energy")
        self.assertEqual(by_obis["1-0:3.7.0"].register, 48)
        self.assertEqual(by_obis["1-0:1.7.0"].faktor, 1.0)

    def test_missing_obis_list_uses_the_eight_defaults(self):
        root = Path(__file__).resolve().parent.parent
        gateway = json.loads((root / "config.json.example").read_text(encoding="utf-8"))
        settings = neon.load_settings({"instanz": "HZ01"}, gateway)
        self.assertEqual(len(settings.quantities), 8)
        self.assertEqual(settings.instanz, "HZ01")

    def test_instanz_must_be_four_characters(self):
        self.assertEqual(neon.parse_instanz("AB12"), "AB12")
        with self.assertRaises(ValueError):
            neon.parse_instanz("AB1")
        with self.assertRaises(ValueError):
            neon.parse_instanz("ABCDE")
        with self.assertRaises(ValueError):
            neon.parse_instanz("AB 1")


if __name__ == "__main__":
    unittest.main()
