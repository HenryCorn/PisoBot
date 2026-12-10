import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pisobot import metrics


class MetricsTests(unittest.TestCase):
    def test_writer_formats_gauges_counters_and_safe_labels(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {metrics.METRICS_ENV: directory}), \
                patch.object(metrics, "build_sha", return_value="abc123def456"):
            writer = metrics.Writer()
            person = SimpleNamespace(name='Configured "label"\nnext', chat_id="CHAT_ID_SECRET", owner=False)
            label = metrics.user_label(person)
            writer.set_listener_up(True)
            writer.record_cycle(
                1000.0, 2.5, True,
                {"rm": {"listings": 3, "failed": False, "duration": 0.125}},
                {label: {"matches": 2, "alerts": 1}},
                {"mints_total": 4, "last_mint_success": True},
            )

            text = (Path(directory) / "pisobot.prom").read_text(encoding="utf-8")
            self.assertIn("# TYPE pisobot_cycle_success gauge", text)
            self.assertIn("pisobot_cycle_last_success_timestamp_seconds 1002.5", text)
            self.assertIn('pisobot_source_listings{source="rm"} 3', text)
            self.assertIn('pisobot_source_failed{source="rm"} 0', text)
            self.assertIn('pisobot_matches{user="Configured \\"label\\"\\nnext"} 2', text)
            self.assertIn('pisobot_alerts_sent_last_cycle{user="Configured \\"label\\"\\nnext"} 1', text)
            self.assertIn("pisobot_waf_mints_total 4", text)
            self.assertIn("pisobot_waf_last_mint_success 1", text)
            self.assertIn("pisobot_telegram_listener_up 1", text)
            self.assertIn('pisobot_build_info{sha="abc123def456"} 1', text)
            self.assertNotIn("CHAT_ID_SECRET", text)
            self.assertEqual((Path(directory) / "pisobot.prom").stat().st_mode & 0o777, 0o644)

    def test_writer_is_disabled_when_metrics_directory_is_unset(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(metrics, "atomic_write") as write:
            writer = metrics.Writer()
            writer.record_cycle(1000.0, 1.0, False, {}, {}, {})
            write.assert_not_called()

    def test_writer_emits_bounded_flat_aggregates(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {metrics.METRICS_ENV: directory}):
            writer = metrics.Writer()
            writer.record_cycle(
                1000.0, 1.0, True, {}, {
                    "Alice": {
                        "matches": 2,
                        "alerts": 0,
                        "districts": {"E5": 2, "ZZ999": 1},
                        "rents": [1000, 2000, 3000, 4000],
                        "new": 1,
                        "funnel": {"rm": {"rejected": {"crime": 2, "unbounded-input": 9}}},
                    },
                }, {},
            )
            text = (Path(directory) / "pisobot.prom").read_text(encoding="utf-8")

        self.assertIn('pisobot_matches_by_district{district="E5",user="Alice"} 2', text)
        self.assertIn('pisobot_matches_by_district{district="other",user="Alice"} 1', text)
        self.assertIn('pisobot_match_rent_pcm{quantile="0.25",user="Alice"} 1750', text)
        self.assertIn('pisobot_match_rent_pcm{quantile="0.5",user="Alice"} 2500', text)
        self.assertIn('pisobot_match_rent_pcm{quantile="0.75",user="Alice"} 3250', text)
        self.assertIn('pisobot_new_matches_last_cycle{user="Alice"} 1', text)
        self.assertIn('pisobot_funnel_rejected{source="rm",reason="crime"} 2', text)
        self.assertIn('pisobot_funnel_rejected{source="rm",reason="other"} 9', text)

    def test_atomic_write_replaces_only_after_complete_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "pisobot.prom"
            target.write_text("old\n", encoding="utf-8")
            replace = os.replace

            def checked_replace(source, destination):
                self.assertEqual(Path(source).read_text(encoding="utf-8"), "new\n")
                self.assertEqual(Path(destination).read_text(encoding="utf-8"), "old\n")
                replace(source, destination)

            with patch.object(metrics.os, "replace", side_effect=checked_replace):
                metrics.atomic_write(directory, "new\n")

            self.assertEqual(target.read_text(encoding="utf-8"), "new\n")
            self.assertEqual([path.name for path in Path(directory).iterdir()], ["pisobot.prom"])
            self.assertEqual(target.stat().st_mode & 0o777, 0o644)

    def test_user_metric_label_never_falls_back_to_chat_id(self):
        self.assertEqual(metrics.user_label(SimpleNamespace(name="", chat_id="CHAT_ID_SECRET", owner=True)), "owner")
        self.assertEqual(metrics.user_label(SimpleNamespace(name="", chat_id="CHAT_ID_SECRET", owner=False)),
                         "unlabelled")
        self.assertEqual(metrics.user_label(SimpleNamespace(name="safe-name", chat_id="CHAT_ID_SECRET")), "safe-name")

    def test_watcher_unit_creates_alloy_readable_runtime_directory(self):
        unit = Path(__file__).parents[1] / "deploy" / "vps" / "pisobot-watch.service"
        text = unit.read_text(encoding="utf-8")
        self.assertIn("Environment=PISOBOT_METRICS_DIR=/run/pisobot-metrics", text)
        self.assertIn("RuntimeDirectory=pisobot-metrics", text)
        self.assertIn("RuntimeDirectoryMode=0755", text)
