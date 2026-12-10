import contextlib
import io
import json
import unittest
from types import SimpleNamespace

from pisobot import flatmetrics
from pisobot.models import Listing


class FlatMetricsTests(unittest.TestCase):
    def setUp(self):
        flatmetrics._reset_state()

    def tearDown(self):
        flatmetrics._reset_state()

    def listing(self, rent=1550):
        return Listing(
            source="rm", id="123", url="https://example.test/flat?token=SECRET_TOKEN",
            address="Flat 1, London E5 3AA", bedrooms=2, scheme="Private rent", tenure="rent",
            rent=rent, monthly_cost=1775, lat=51.51, lng=-0.14, travel_minutes=25, crime_score=18,
            description="private note CHAT_ID_SECRET",
        )

    def test_record_cycle_emits_whitelisted_json_and_safe_public_url(self):
        person = SimpleNamespace(name="Alice", chat_id="CHAT_ID_SECRET", owner=False)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            stats = flatmetrics.record_cycle(
                person, [self.listing()], [], set(), {"rm:123"}, {}, {}, now=1000,
            )

        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("FLAT {"))
        row = json.loads(lines[0][len("FLAT "):])
        self.assertEqual(row["id"], "rm:123")
        self.assertEqual(row["postcode_district"], "E5")
        self.assertEqual(row["area"], "Clapton")
        self.assertEqual(row["status"], "new")
        self.assertEqual(row["user"], "Alice")
        self.assertEqual(row["url"], "https://example.test/flat")
        self.assertEqual(row["current"], True)
        self.assertEqual(stats["districts"], {"E5": 1})
        self.assertEqual(stats["rents"], [1550.0])
        self.assertEqual(stats["new"], 1)
        self.assertNotIn("CHAT_ID_SECRET", lines[0])
        self.assertNotIn("SECRET_TOKEN", lines[0])
        self.assertNotIn("private note", lines[0])

    def test_snapshot_is_hourly_and_emits_removed_listing_tombstone(self):
        person = SimpleNamespace(name="Alice", chat_id="CHAT_ID_SECRET", owner=False)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            flatmetrics.record_cycle(person, [self.listing()], [], set(), {"rm:123"}, {}, {}, now=1000)
            flatmetrics.record_cycle(person, [self.listing(1600)], [], set(), {"rm:123"}, {}, {}, now=1500)
            flatmetrics.record_cycle(person, [self.listing(1600)], [], set(), {"rm:123"}, {}, {}, now=4600)
            flatmetrics.record_cycle(person, [], [], set(), set(), {}, {}, now=5000)
            flatmetrics.record_cycle(person, [], [], set(), set(), {}, {}, now=8200)

        rows = [json.loads(line[len("FLAT "):]) for line in output.getvalue().splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["rent_pcm"], 1600.0)
        self.assertTrue(rows[1]["current"])
        self.assertFalse(rows[2]["current"])
        self.assertEqual(rows[2]["id"], "rm:123")

    def test_record_cycle_distinguishes_saved_and_hidden_matches(self):
        person = SimpleNamespace(name="Alice", chat_id="CHAT_ID_SECRET", owner=False)
        saved = self.listing()
        saved.id = "124"
        hidden = self.listing()
        hidden.id = "125"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            flatmetrics.record_cycle(
                person, [self.listing(), saved], [hidden], {"rm:124"}, {"rm:123"},
                {"rm:124": {"first": "2026-03-01T10:00:00Z"}}, {}, now=1000,
            )

        rows = [json.loads(line[len("FLAT "):]) for line in output.getvalue().splitlines()]
        self.assertEqual({row["id"]: row["status"] for row in rows}, {
            "rm:123": "new", "rm:124": "saved", "rm:125": "hidden-excluded",
        })
