import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from requests import ConnectionError, HTTPError

from pisobot import archive, cache, config, d1, main, net, sweep, telegram, users, waf, watch
from pisobot.models import Listing
from pisobot.sources import openrent
from tests.test_openrent import _http_response, card, detail_html, index_html, index_row


def home(i=1, cost=1500):
    return Listing("rm", str(i), f"https://example.com/{i}", f"Home {i}", 1, "Private rent",
                   tenure="rent", rent=cost - 280, monthly_cost=cost, deposit=1500,
                   lat=51.50 + i * 0.02, lng=-0.18, travel_minutes=25, crime_score=30)


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        for target in (
            patch.dict(os.environ, {"STORAGE": "local", "PISOBOT_STATE_DIR": self.tmp.name,
                                    "HEALTHCHECK_URL": ""}),
            patch.object(main, "STATE_DIR", self.tmp.name),
            patch.object(main, "SEEN_PATH", str(self.state / "seen.json")),
            patch.object(cache, "PATH", str(self.state / "cache.json")),
            patch.object(cache, "_data", {}),
            patch.object(config, "DEEP_SWEEP_HOURS", 0),     # these tests never sweep (it would fetch)
            patch.object(main.enrich, "geocode"),
            patch.object(main.enrich, "assign_crime_percentiles"),
            patch.object(main, "passes_basic", return_value=None),
            patch.object(main, "passes_area", return_value=None),
            patch.object(main, "_ensure_photos"),
            patch.object(telegram, "throttle"),
            patch("sys.stdout"),
            patch("sys.stderr"),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.fetch = self.enterContext(patch.object(main.SOURCES["rm"], "fetch", return_value=[home()]))
        self.send = self.enterContext(patch.object(telegram, "send_listing"))
        self.text = self.enterContext(patch.object(telegram, "send_text"))
        self.watcher = watch.Watcher(["rm"])

    def test_failed_cycle_writes_metrics_without_chat_ids_or_listing_data(self):
        chat_id = "CHAT_ID_METRIC_SENTINEL"
        listing_text = "LISTING_TEXT_METRIC_SENTINEL"
        listing_url = "https://listing-metric-sentinel.example/private"
        self.fetch.side_effect = RuntimeError(f"{listing_text} {listing_url}")
        with tempfile.TemporaryDirectory() as metrics_dir, \
                patch.dict(os.environ, {"PISOBOT_METRICS_DIR": metrics_dir}), \
                patch.object(users, "everyone", return_value=[
                    users.User(chat_id, "configured-label", True, {})
                ]):
            with self.assertRaises(RuntimeError):
                self.watcher.cycle()

            text = (Path(metrics_dir) / "pisobot.prom").read_text(encoding="utf-8")
            self.assertIn("pisobot_cycle_success 0", text)
            self.assertIn("pisobot_cycle_last_run_timestamp_seconds ", text)
            self.assertIn('pisobot_source_failed{source="rm"} 1', text)
            self.assertIn('pisobot_matches{user="configured-label"} 0', text)
            for secret in (chat_id, listing_text, listing_url):
                self.assertNotIn(secret, text)

    def test_telegram_listener_metric_tracks_serve_lifecycle(self):
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as metrics_dir, \
                patch.dict(os.environ, {"PISOBOT_METRICS_DIR": metrics_dir}), \
                patch("pisobot.metrics.build_sha", return_value=None):
            path = Path(metrics_dir) / "pisobot.prom"

            def finish_cycle(*args, **kwargs):
                self.assertIn("pisobot_telegram_listener_up 1",
                              path.read_text(encoding="utf-8"))
                stop.set()
                return {"matches": 0}

            with patch.object(self.watcher, "cycle", side_effect=finish_cycle):
                self.watcher.serve(stop, lambda request_run, event: event.wait(timeout=5))

            self.assertIn("pisobot_telegram_listener_up 0", path.read_text(encoding="utf-8"))

    def test_baseline_then_new_and_drop_survive_restart_without_duplicates(self):
        self.watcher.cycle()
        self.send.assert_not_called()
        self.text.assert_called_once()
        self.assertIn("1 current matches", self.text.call_args.args[0])
        self.assertEqual(watch._meta("watch_initialized"), "1")
        self.fetch.return_value = [home(cost=1450), home(2)]
        watch.Watcher(["rm"]).cycle()
        self.assertEqual({(call.args[0].key, call.args[1]) for call in self.send.call_args_list},
                         {("rm:1", "drop"), ("rm:2", "new")})
        self.send.reset_mock()
        watch.Watcher(["rm"]).cycle()
        self.send.assert_not_called()
        self.text.assert_called_once()
        self.assertEqual(main.load_seen()["rm:1"]["cost"], 1450)

    def test_nearby_equal_price_rentals_keep_distinct_ids_but_not_repeated_ids(self):
        first, second, other_portal = home(), home(2), home(3)
        second.lat = other_portal.lat = first.lat
        other_portal.source = "otmr"
        self.fetch.return_value = [first, second, second]
        with patch.object(main.SOURCES["otmr"], "fetch", return_value=[other_portal]):
            watcher = watch.Watcher(["rm", "otmr"])
            self.assertEqual(watcher.cycle()["matches"], 3)
            self.assertEqual(set(main.load_seen()), {"rm:1", "rm:2", "otmr:3"})
            watcher.cycle()
        self.send.assert_not_called()
        self.text.assert_called_once()

    def test_old_similar_history_does_not_suppress_a_new_rental_id(self):
        self.watcher.cycle()
        seen = main.load_seen()
        seen["rm:1"]["last"] = "2020-01-01"
        main.save_seen(seen)
        new = home(2)
        new.lat = home().lat
        self.fetch.return_value = [new]
        self.watcher.cycle()
        self.assertEqual(self.send.call_args.args[0].key, "rm:2")
        self.send.reset_mock()
        watch.Watcher(["rm"]).cycle()
        self.send.assert_not_called()

    def test_funnel_counts_survive_reopening_and_include_hidden_and_duplicate_ids(self):
        first = home()
        self.fetch.return_value = [first, home(2), home(3), first]
        d1.query("INSERT INTO hidden (key) VALUES (?)", first.key)
        scheme = home(4)
        scheme.source = "lq"
        with patch.object(main, "passes_basic", side_effect=lambda l, **kw: {"2": "keywords", "3": "cost"}.get(l.id)), \
                patch.object(main.SOURCES["lqr"], "fetch", return_value=[scheme]):
            watch.Watcher(["rm", "lqr"]).cycle()
        rows = d1.query("SELECT stats FROM rental_funnel")
        self.assertEqual(len(rows), 1)
        funnel = json.loads(rows[0]["stats"])
        self.assertTrue(funnel["filtering_finished"])
        self.assertEqual(funnel["sources"]["rm"], {
            "fetched": 4, "matched": 0, "hidden": 1,
            "rejected": {"hidden": 1, "keywords": 1, "cost": 1, "duplicate_id": 1}})
        self.assertEqual(funnel["sources"]["lqr"]["fetched"], 1)
        self.assertEqual(funnel["sources"]["lqr"]["matched"], 1)
        self.assertNotIn("lq", funnel["sources"])
        watch.Watcher(["rm"]).cycle()
        self.assertEqual(len(d1.query("SELECT stats FROM rental_funnel")), 2)

    def test_funnel_records_failed_sources_without_initializing_the_baseline(self):
        self.fetch.side_effect = RuntimeError("portal unavailable")
        with self.assertRaisesRegex(RuntimeError, "Every source failed"):
            self.watcher.cycle()
        funnel = json.loads(d1.query("SELECT stats FROM rental_funnel")[0]["stats"])
        self.assertEqual(funnel["source_failures"], ["rm"])
        self.assertEqual(funnel["sources"]["rm"]["fetched"], 0)
        self.assertFalse(funnel["filtering_finished"])
        self.assertIsNone(watch._meta("watch_initialized"))

    def test_failed_initial_advert_is_silent_without_blocking_the_head_baseline(self):
        with patch.object(main, "passes_area", side_effect=RuntimeError("unavailable")):
            result = self.watcher.cycle()
        self.assertEqual(result["degraded"], 1)
        self.assertEqual(watch._meta("watch_initialized"), "1")
        self.assertEqual(main.load_seen(), {})
        self.send.assert_not_called()
        self.text.assert_called_once()
        funnel = json.loads(d1.query("SELECT stats FROM rental_funnel")[0]["stats"])
        self.assertEqual(funnel["sources"]["rm"]["rejected"], {"enrichment": 1})
        self.watcher.cycle()
        self.text.assert_called_once()

    def test_empty_successful_baseline_is_not_repeated(self):
        self.fetch.return_value = []
        self.watcher.cycle()
        self.watcher.cycle()
        self.text.assert_called_once()
        self.assertEqual(main.load_seen(), {})

    def test_dry_run_does_not_seed_or_send_and_does_not_touch_webhook(self):
        self.watcher.cycle(dry_run=True)
        self.send.assert_not_called()
        self.text.assert_not_called()
        self.assertIsNone(watch._meta("watch_initialized"))
        self.assertFalse((self.state / "seen.json").exists())
        self.assertEqual(d1.query("SELECT stats FROM rental_funnel"), [])

    def test_cloud_rental_scan_does_not_write_local_funnel(self):
        with patch.dict(os.environ, {"STORAGE": ""}), patch.object(d1, "configured", return_value=False), \
                patch.object(d1, "query") as query, patch.object(main.mapgen, "write"), \
                patch.object(main.prefs, "save"):
            main._run(["rm"], False, False, rentals=True, watch=True, baseline=True,
                      prefetched=([home()], []))
        query.assert_not_called()

    def test_funnel_retains_partial_counts_when_filtering_is_interrupted(self):
        self.fetch.return_value = [home(), home(2)]
        # the first home passes both the cheap and the details gate, the second is interrupted
        with patch.object(main, "passes_basic", side_effect=[None, None, InterruptedError("stopping")]):
            with self.assertRaises(InterruptedError):
                self.watcher.cycle()
        funnel = json.loads(d1.query("SELECT stats FROM rental_funnel")[0]["stats"])
        self.assertFalse(funnel["filtering_finished"])
        self.assertEqual(funnel["sources"]["rm"]["matched"], 1)
        self.assertEqual(funnel["sources"]["rm"]["fetched"], 2)
        self.assertFalse((self.state / "seen.json").exists())

    def test_saved_price_increase_does_not_alert_but_drop_does(self):
        self.watcher.cycle()
        d1.query("INSERT INTO saved (key, info) VALUES (?, ?)", "rm:1",
                 json.dumps({"cost": 1500, "missing": 0}))
        self.fetch.return_value = [home(cost=1550)]
        self.watcher.cycle()
        self.send.assert_not_called()
        self.fetch.return_value = [home(cost=1450)]
        self.watcher.cycle()
        self.assertEqual(self.send.call_args.args[1], "drop")

    def test_capped_scan_does_not_remove_saved_home(self):
        self.watcher.cycle()
        d1.query("INSERT INTO saved (key, info) VALUES (?, ?)", "rm:missing",
                 json.dumps({"cost": 1300, "missing": 1}))
        self.watcher.cycle()
        self.watcher.cycle()
        self.assertTrue(d1.query("SELECT key FROM saved WHERE key = ?", "rm:missing"))
        self.text.assert_called_once()

    def test_unsent_matches_remain_pending_after_alert_cap(self):
        self.watcher.cycle()
        self.fetch.return_value = [home(), home(2), home(3)]
        with patch.object(config, "MAX_ALERTS_PER_RUN", 1):
            self.watcher.cycle()
            self.watcher.cycle()
        self.assertEqual([call.args[0].key for call in self.send.call_args_list], ["rm:2", "rm:3"])

    def test_each_delivered_alert_is_checkpointed_before_next_send(self):
        self.watcher.cycle()
        self.fetch.return_value = [home(), home(2), home(3)]
        self.send.side_effect = [None, RuntimeError("delivery failed")]
        with self.assertRaisesRegex(RuntimeError, "delivery failed"):
            self.watcher.cycle()
        self.assertIn("rm:2", main.load_seen())
        self.assertNotIn("rm:3", main.load_seen())
        self.send.reset_mock(side_effect=True)
        self.watcher.cycle()
        self.assertEqual([call.args[0].key for call in self.send.call_args_list], ["rm:3"])

    def test_one_failed_card_does_not_starve_later_healthy_cards(self):
        self.watcher.cycle()
        self.fetch.return_value = [home(), home(2), home(3), home(4)]
        def fail_one(listing, reason):
            if listing.key == "rm:2":
                raise RuntimeError("Telegram sendPhoto failed (400): Bad Request: invalid photo")
        self.send.side_effect = fail_one
        with self.assertRaises(RuntimeError):
            self.watcher.cycle()
        self.assertEqual([c.args[0].key for c in self.send.call_args_list], ["rm:2", "rm:3", "rm:4"])
        self.assertEqual(set(main.load_seen()), {"rm:1", "rm:3", "rm:4"})
        self.send.reset_mock(side_effect=True)
        self.watcher.cycle()
        self.assertEqual([c.args[0].key for c in self.send.call_args_list], ["rm:2"])
        self.assertEqual(set(main.load_seen()), {"rm:1", "rm:2", "rm:3", "rm:4"})

    def test_total_delivery_outage_keeps_all_new_adverts_retryable(self):
        self.watcher.cycle()
        self.fetch.return_value = [home(), home(2), home(3)]
        self.send.side_effect = RuntimeError("Telegram sendMessage request failed (Timeout)")
        with self.assertRaises(RuntimeError):
            self.watcher.cycle()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(set(main.load_seen()), {"rm:1"})
        self.send.reset_mock(side_effect=True)
        self.watcher.cycle()
        self.assertEqual([c.args[0].key for c in self.send.call_args_list], ["rm:2", "rm:3"])

    def test_failed_card_attempts_still_respect_the_existing_cycle_cap(self):
        self.watcher.cycle()
        self.fetch.return_value = [home(), home(2), home(3)]
        self.send.side_effect = RuntimeError("card unavailable")
        with patch.object(config, "MAX_ALERTS_PER_RUN", 1), self.assertRaises(RuntimeError):
            self.watcher.cycle()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(set(main.load_seen()), {"rm:1"})

    def test_delivery_diagnostics_never_echo_raw_exception_details(self):
        secret = "123456:SECRET_NOT_FOR_LOGGING"
        samples = [
            (f"Telegram sendPhoto failed (400): can't parse entities {secret}", "sendPhoto HTTP 400 invalid_html"),
            (f"Telegram sendMessage failed (429): Too Many Requests {secret}", "sendMessage HTTP 429 rate_limited"),
            (f"Telegram sendPhoto request failed (Timeout) https://api.telegram.org/bot{secret}/sendPhoto",
             "Telegram transport failure"),
            (secret, "listing sender RuntimeError"),
        ]
        for raw, expected in samples:
            with self.subTest(expected=expected):
                label = telegram.delivery_failure_label(RuntimeError(raw))
                self.assertEqual(label, expected)
                self.assertNotIn(secret, label)
                self.assertNotIn("api.telegram.org", label)

    def test_run_requests_are_coalesced_and_invalid_commands_rejected(self):
        self.assertTrue(self.watcher.request_run("rentals"))
        self.assertFalse(self.watcher.request_run("report"))
        self.assertEqual(self.watcher.pending.get_nowait(), ("rentals", None))
        self.watcher.running = True
        self.assertFalse(self.watcher.request_run("rentals"))
        with self.assertRaises(ValueError):
            self.watcher.request_run("shell")

    def test_warning_sent_once_across_restarts_at_failure_threshold(self):
        with patch.object(config, "WATCH_FAILURE_LIMIT", 2):
            self.watcher._failed()
            self.text.assert_not_called()
            self.watcher._failed()
            watch.Watcher(["rm"])._failed()
        self.text.assert_called_once()
        self.assertEqual(watch._meta("watch_failures"), "3")

    def test_process_lock_rejects_second_runner(self):
        with main.run_lock():
            with self.assertRaisesRegex(RuntimeError, "already running"):
                main.run(["rm"], True, False, watch=True)

    def test_stop_before_cycle_has_no_side_effects(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            self.watcher.cycle(stop_event=stop)
        self.fetch.assert_not_called()
        self.text.assert_not_called()

    def test_atomic_seen_failure_preserves_previous_state(self):
        main.save_seen({"old": {"cost": 1500}})
        with patch.object(main.os, "replace", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                main.save_seen({"new": {}})
        self.assertEqual(main.load_seen(), {"old": {"cost": 1500}})
        self.assertEqual([p.name for p in self.state.iterdir()], ["seen.json"])

    def test_corrupt_local_seen_is_not_silently_discarded(self):
        (self.state / "seen.json").write_text("{broken")
        with self.assertRaises(json.JSONDecodeError):
            main.load_seen()

    def test_local_report_omits_stale_cloud_map_link(self):
        with patch.object(config, "MAP_URL", ""):
            messages = telegram.report_messages([home()], [], [], "Rentals", lambda _: "")
        self.assertNotIn("Browse photos", messages[0][0])

    def test_sender_errors_do_not_expose_bot_token(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "private-token", "TELEGRAM_CHAT_ID": "1"}), \
                patch.object(telegram.net.session, "post",
                             side_effect=ConnectionError("https://api.telegram.org/botprivate-token/sendMessage")):
            with self.assertRaises(RuntimeError) as error:
                telegram._call("sendMessage", text="test")
        self.assertNotIn("private-token", str(error.exception))
        self.assertIn("ConnectionError", str(error.exception))

    def test_rentals_cli_honors_explicit_sources(self):
        with patch("sys.argv", ["pisobot", "--rentals", "--sources", "rm,otmr", "--dry-run"]), \
                patch.object(main, "run") as run:
            main.main()
        self.assertEqual(run.call_args.args[0], ["rm", "otmr"])
        self.assertTrue(run.call_args.args[1])

    def test_local_rentals_cli_uses_configured_watch_sources(self):
        with patch.object(config, "WATCH_SOURCES", "rm,otmr,orent"), \
                patch("sys.argv", ["pisobot", "--rentals", "--dry-run"]), \
                patch.object(main, "run") as run:
            main.main()
        self.assertEqual(run.call_args.args[0], ["rm", "otmr", "orent"])

    def test_rentals_cli_rejects_non_rental_sources(self):
        with patch("sys.argv", ["pisobot", "--rentals", "--sources", "stb"]), \
                self.assertRaises(SystemExit) as error:
            main.main()
        self.assertEqual(error.exception.code, 2)

    def test_dec9_downtime_repro_stale_openrent_token_and_sweep_deadline(self):
        """Reproduces the 2026-12-09 15:39:38 RuntimeError after 9 days of downtime:
        1) When [orent] fails during fetch_sources, Watcher.cycle() still runs healthy rm/otmr
           alerts and sweep.step() (including a slice deadline deferring 'matches to alert: 1'),
           then raises RuntimeError naming fetch_sources[orent] instead of an opaque error.
        2) With reactive WAF minting, a 9-day-old cached orent_waf token when OpenRent serves
           plain HTTP 200 succeeds with zero Chromium launches and completes the cycle cleanly."""
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "100", "FETCH_CHAIN": "plain",
                                     "FETCH_MIN_GAP_S": "0", "OPENRENT_WAF_BROWSER": "1"}):
            # Seed baseline so subsequent cycles run in live watch mode (like raspicuatro on Dec 9).
            with patch.object(main.SOURCES["otmr"], "fetch", return_value=[home(10)]), \
                    patch.object(main.SOURCES["orent"], "fetch", return_value=[]):
                watch.Watcher(["rm", "otmr", "orent"]).cycle()
            self.send.reset_mock()

            # Seed sweep baseline so sweep.judge alerts live (not baseline-quiet), matching raspicuatro on Dec 9.
            owner = users.owner()
            with users.use(owner), users.criteria(owner.params):
                settings = main.settings_key(owner)
                sweep._put_meta("sweep_base:rm", settings)
                sweep._put_meta("sweep_base_generation:rm", 1)

            expired = [False]

            def fake_passes_basic(listing, *args, **kwargs):
                if listing.monthly_cost is None:
                    listing.monthly_cost = listing.rent or 1420
                if listing.id == "99" and kwargs.get("stage") == "details":
                    expired[0] = True  # details stage finishes just past source_deadline, right before to_send!
                return None

            def fake_passes_area(listing, *args, **kwargs):
                if listing.travel_minutes is None:
                    listing.travel_minutes = 20
                if listing.crime_score is None:
                    listing.crime_score = 30
                return None

            def fake_crawl(source, people, *args, **kwargs):
                if source == "rm":
                    sid = archive.start_sweep("rm", sweep.scope_for(people), {})
                    archive.upsert([home(99, cost=1420)], "sweep", sid)
                    archive.finish_sweep(sid, True, "")

            # Part A: Prove why Dec 9 raised RuntimeError after healthy rm/otmr sweep funnels + 'matches to alert: 1'.
            out = io.StringIO()
            with patch.object(config, "DEEP_SWEEP_HOURS", 12), \
                    patch.object(main, "passes_basic", side_effect=fake_passes_basic), \
                    patch.object(main, "passes_area", side_effect=fake_passes_area), \
                    patch.object(main.SOURCES["rm"], "fetch", return_value=[home(1), home(2)]), \
                    patch.object(main.SOURCES["otmr"], "fetch", return_value=[home(10)]), \
                    patch.object(main.SOURCES["orent"], "fetch",
                                 side_effect=net.FetchBlocked("OpenRent WAF token mint timed out after 35.0s")), \
                    patch.object(sweep, "crawl", side_effect=fake_crawl), \
                    patch.object(sweep, "notify_unseen", return_value={"complete": True, "errors": [], "stages": []}), \
                    patch("sys.stdout", out):
                watcher = watch.Watcher(["rm", "otmr", "orent"])
                orig_judge = sweep.judge
                with patch.object(sweep, "judge",
                                  side_effect=lambda person, sources, seconds, stop_event=None, verbose=False, _clock=None, **kw:
                                  orig_judge(person, ["rm"], 5.0, stop_event, verbose,
                                             lambda: 10.0 if expired[0] else 0.0, **kw)):
                    with self.assertRaises(RuntimeError) as ctx:
                        watcher.cycle()

            # Head poll sent rm:2, sweep deferred rm:99 cleanly at slice deadline, and RuntimeError names orent!
            self.assertEqual([c.args[0].key for c in self.send.call_args_list], ["rm:2"])
            self.assertIn("matches to alert: 1", out.getvalue())
            self.assertIn("slice deadline reached; deferred 1 alert(s) to next cycle", out.getvalue())
            self.assertIn("fetch_sources[orent]", str(ctx.exception))
            self.assertIn("OpenRent WAF token mint timed out after 35.0s", str(ctx.exception))

            # Part B: Prove the fix — 9-day-old orent_waf token + plain HTTP 200 OpenRent completes with 0 browser launches.
            self.send.reset_mock()
            waf.reset_state()
            net._hosts.clear()
            base = 1_800_000_000.0
            cache.put("orent_waf", "token", {"token": "9-day-old-token", "minted_at": base})

            def fake_orent_http(url, **kwargs):
                if "propertiesbyid" in url:
                    return _http_response(200, json.dumps([card(700001)]), url=url)
                if url.rstrip("/").endswith("/700001"):
                    return _http_response(200, detail_html(700001), url=url)
                return _http_response(200, index_html([index_row(700001)]), url=url)

            with patch.object(config, "DEEP_SWEEP_HOURS", 12), \
                    patch.object(main, "passes_basic", side_effect=fake_passes_basic), \
                    patch.object(main, "passes_area", side_effect=fake_passes_area), \
                    patch.object(waf.time, "time", return_value=base + 9 * 86400), \
                    patch.object(subprocess, "Popen") as popen, \
                    patch.object(net.session, "get", side_effect=fake_orent_http), \
                    patch.object(main.SOURCES["rm"], "fetch", return_value=[home(1), home(2)]), \
                    patch.object(main.SOURCES["otmr"], "fetch", return_value=[home(10)]), \
                    patch.object(sweep, "crawl"), \
                    patch.object(sweep, "notify_unseen", return_value={"complete": True, "errors": [], "stages": []}), \
                    patch.object(main.SOURCES["rm"], "refine", return_value=True):
                totals = watch.Watcher(["rm", "otmr", "orent"]).cycle()

            popen.assert_not_called()
            self.assertTrue(totals["complete"])
            # Both the new OpenRent match and the previously deadline-deferred rm:99 sweep match are delivered!
            self.assertEqual({c.args[0].key for c in self.send.call_args_list}, {"orent:700001", "rm:99"})

    def test_serve_and_sanitizer_report_all_failing_stages_without_leaking_secrets(self):
        bot_secret = "987654:SUPER_SECRET_BOT_TOKEN"
        tfl_secret = "TFL_SECRET_KEY_VALUE"
        hc_url = "https://hc-ping.com/8f4e2b91-secret-webhook-slug"
        decodo_secret = "DECODO_BEARER_SECRET"
        ant_secret = "sk-ant-api03-TOPSECRET999"

        with patch.dict(os.environ, {
            "TELEGRAM_CHAT_ID": "100",
            "TELEGRAM_BOT_TOKEN": bot_secret,
            "TFL_APP_KEY": tfl_secret,
            "HEALTHCHECK_URL": hc_url,
            "DECODO_AUTH_TOKEN": decodo_secret,
            "ANTHROPIC_API_KEY": ant_secret,
        }):
            # Direct sanitizer checks across every secret vector.
            samples = [
                RuntimeError(f"Telegram sendPhoto failed (400): Bad Request: invalid photo {bot_secret}"),
                ConnectionError(f"HTTPSConnectionPool(host='api.telegram.org'): /bot{bot_secret}/sendMessage"),
                HTTPError(f"500 for https://api.tfl.gov.uk/Journey/JourneyResults/A/to/B?app_key={tfl_secret}"),
                HTTPError(f"502 for {hc_url}"),
                RuntimeError(f"Authorization: Bearer {decodo_secret} key={ant_secret}"),
            ]
            for err in samples:
                cleaned = net.sanitize_error(err)
                for secret in (bot_secret, tfl_secret, "8f4e2b91-secret-webhook-slug", decodo_secret, ant_secret):
                    self.assertNotIn(secret, cleaned)

            # Multi-stage failure in Watcher.serve(): source failure + delivery failure + sweep failure all logged,
            # one failing stage does not hide the others, and zero secrets appear in logs.
            self.watcher.cycle()
            stop = threading.Event()

            def run_one_cycle_poll(request_run, stop_evt):
                stop_evt.wait(timeout=5)

            def fail_send(listing, reason):
                raise RuntimeError(f"Telegram sendPhoto failed (400): can't parse entities {bot_secret}")

            with patch.object(config, "DEEP_SWEEP_HOURS", 12), \
                    patch.object(main.SOURCES["rm"], "fetch", return_value=[home(1), home(2)]), \
                    patch.object(main.SOURCES["orent"], "fetch",
                                 side_effect=HTTPError(f"503 for https://www.openrent.co.uk/properties-to-rent/oxford-circus?token={tfl_secret}")), \
                    patch.object(telegram, "send_listing", side_effect=fail_send), \
                    patch.object(sweep, "crawl", side_effect=HTTPError(f"502 for {hc_url}")), \
                    patch.object(sweep, "notify_unseen", return_value={"complete": True, "errors": [], "stages": []}), \
                    patch.object(sweep, "judge", return_value={}), \
                    self.assertLogs("pisobot", level="ERROR") as logs:
                watcher = watch.Watcher(["rm", "orent"])
                orig_failed = watcher._failed

                def stop_after_failure():
                    orig_failed()
                    stop.set()

                with patch.object(watcher, "_failed", side_effect=stop_after_failure):
                    watcher.serve(stop, run_one_cycle_poll)

            joined = "\n".join(logs.output)
            self.assertIn("fetch_sources[orent]", joined)
            self.assertIn("alert_delivery[100]", joined)
            self.assertIn("sweep_crawl[rm]", joined)
            self.assertIn("invalid_html", joined)
            for secret in (bot_secret, tfl_secret, "8f4e2b91-secret-webhook-slug", decodo_secret, ant_secret):
                self.assertNotIn(secret, joined)

    def test_fetch_sources_and_map_failure_stderr_never_emit_raw_tracebacks_or_secrets(self):
        err_buf = io.StringIO()
        with patch.object(
            main.SOURCES["orent"], "fetch",
            side_effect=RuntimeError(
                "Authorization: Bearer RAW_TRACE_SECRET "
                "headers={'Cookie': 'sid=TRACE_COOKIE_SECRET'} "
                "https://api.tfl.gov.uk/Journey?app_key=TRACE_QUERY_SECRET"
            ),
        ), patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", err_buf):
            details = {}
            got, failures = main.fetch_sources(["orent"], failure_details=details)

        self.assertEqual((got, failures), ([], ["orent"]))
        stderr_text = err_buf.getvalue()
        self.assertIn("[orent] FAILED (RuntimeError:", stderr_text)
        self.assertNotIn("Traceback", stderr_text)
        for secret in ("RAW_TRACE_SECRET", "TRACE_COOKIE_SECRET", "TRACE_QUERY_SECRET"):
            self.assertNotIn(secret, stderr_text)
            self.assertNotIn(secret, details["orent"])

        map_err = io.StringIO()
        with patch.dict(os.environ, {"STORAGE": "cloud", "TELEGRAM_CHAT_ID": "100"}), \
                patch.object(main.d1, "configured", return_value=False), \
                patch.object(main, "load_seen", return_value={}), \
                patch.object(main, "save_seen"), \
                patch.object(main.SOURCES["rm"], "fetch", return_value=[home(1)]), \
                patch.object(main.mapgen, "write", side_effect=RuntimeError(
                    "Authorization: Bearer MAP_TRACE_SECRET https://hc-ping.com/MAP_WEBHOOK_SLUG"
                )), \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch("sys.stderr", map_err):
            main._run(["rm"], dry_run=True, verbose=False, rentals=True)

        map_stderr = map_err.getvalue()
        self.assertIn("map page failed (RuntimeError:", map_stderr)
        self.assertNotIn("Traceback", map_stderr)
        self.assertNotIn("MAP_TRACE_SECRET", map_stderr)
        self.assertNotIn("MAP_WEBHOOK_SLUG", map_stderr)

    def test_sanitize_error_redacts_quoted_and_unquoted_header_mappings_and_cookies(self):
        cases = [
            (
                RuntimeError("headers={'Authorization': 'Basic BASIC_SECRET', 'Cookie': 'sid=HEADER_COOKIE_SECRET'}"),
                ("BASIC_SECRET", "HEADER_COOKIE_SECRET"),
            ),
            (
                RuntimeError(
                    'headers={"Proxy-Authorization": "Basic PROXY_SECRET", '
                    '"Set-Cookie": "aws-waf-token=WAF_COOKIE_SECRET; Path=/", '
                    '"X-API-Key": "HEADER_API_KEY_SECRET", '
                    '"cf-access-client-secret": "CF_HEADER_SECRET", '
                    '"x-amz-security-token": "AMZ_SESSION_SECRET"}'
                ),
                ("PROXY_SECRET", "WAF_COOKIE_SECRET", "HEADER_API_KEY_SECRET",
                 "CF_HEADER_SECRET", "AMZ_SESSION_SECRET"),
            ),
            (
                RuntimeError("headers={'Authorization': b'Bearer BYTE_TOKEN_SECRET', "
                             "'Set-Cookie': ['sid=LIST_COOKIE_1', 'csrf=LIST_COOKIE_2']}"),
                ("BYTE_TOKEN_SECRET", "LIST_COOKIE_1", "LIST_COOKIE_2"),
            ),
            (
                RuntimeError("raw_headers=[('Authorization', 'Basic TUPLE_BASIC_SECRET'), "
                             "('Cookie', 'sid=TUPLE_COOKIE_SECRET')]"),
                ("TUPLE_BASIC_SECRET", "TUPLE_COOKIE_SECRET"),
            ),
            (
                RuntimeError("Authorization: Basic UNQUOTED_BASIC_SECRET | "
                             "Cookie: sid=UNQUOTED_COOKIE_1; aws-waf-token=UNQUOTED_COOKIE_2"),
                ("UNQUOTED_BASIC_SECRET", "UNQUOTED_COOKIE_1", "UNQUOTED_COOKIE_2"),
            ),
            (
                RuntimeError("https://user:USERINFO_PASS_SECRET@www.openrent.co.uk/properties-to-rent/oxford-circus"),
                ("USERINFO_PASS_SECRET",),
            ),
        ]
        for err, secrets in cases:
            cleaned = net.sanitize_error(err)
            for secret in secrets:
                self.assertNotIn(secret, cleaned, f"{secret!r} leaked in {cleaned!r}")

    def test_sanitize_error_is_total_on_malformed_ipv6_invalid_port_and_broken_str(self):
        class BrokenError(Exception):
            def __str__(self):
                raise ValueError("broken __str__")

        malformed_cases = [
            (RuntimeError("bad url https://[::1"), ()),
            (RuntimeError("fetch (https://[::1/secret?token=IPV6_SECRET)"), ("IPV6_SECRET",)),
            (RuntimeError("bad ipv6 port https://[::1]:badport/secret?k=IPV6_PORT_SECRET"), ("IPV6_PORT_SECRET",)),
            (RuntimeError("bad port https://www.openrent.co.uk:badport/path?key=BADPORT_SECRET"), ("BADPORT_SECRET",)),
            (RuntimeError("port out of range https://example.com:99999/SECRET_WEBHOOK_PATH"), ("SECRET_WEBHOOK_PATH",)),
        ]
        for err, secrets in malformed_cases:
            cleaned = net.sanitize_error(err)
            self.assertIn("<redacted-url>", cleaned)
            for secret in secrets:
                self.assertNotIn(secret, cleaned)

        valid_ipv6 = net.sanitize_error(RuntimeError("local https://[::1]:8443/SECRET_LOCAL_PATH?k=IPV6_QUERY_SECRET"))
        self.assertIn("https://[::1]/<redacted>", valid_ipv6)
        self.assertNotIn("SECRET_LOCAL_PATH", valid_ipv6)
        self.assertNotIn("IPV6_QUERY_SECRET", valid_ipv6)

        self.assertEqual(net.sanitize_error(BrokenError()), "BrokenError")

        with patch.object(main.SOURCES["orent"], "fetch", side_effect=RuntimeError("bad url https://[::1")), \
                patch("sys.stderr", new_callable=io.StringIO):
            details = {}
            got, failures = main.fetch_sources(["orent"], failure_details=details)
        self.assertEqual((got, failures), ([], ["orent"]))
        self.assertIn("<redacted-url>", details["orent"])

    def test_concurrent_source_and_enrichment_failures_both_appear_in_stage_attribution(self):
        watcher = watch.Watcher(["rm", "orent"])
        with patch.object(main.SOURCES["orent"], "fetch", return_value=[]):
            watcher.cycle()

        def fail_area_on_home2(listing, *args, **kwargs):
            if listing.id == "2":
                raise HTTPError("503 Server Error for https://api.tfl.gov.uk/Journey?app_key=TFL_CONCURRENT_SECRET")
            return None

        with patch.object(main.SOURCES["rm"], "fetch", return_value=[home(1), home(2)]), \
                patch.object(main.SOURCES["orent"], "fetch",
                             side_effect=net.FetchBlocked("OpenRent 503 block")), \
                patch.object(main, "passes_area", side_effect=fail_area_on_home2):
            with self.assertRaises(RuntimeError) as ctx:
                watcher.cycle()

        msg = str(ctx.exception)
        stages = getattr(ctx.exception, "pisobot_cycle_stages", [])
        self.assertIn("fetch_sources[orent]: FetchBlocked: OpenRent 503 block", msg)
        self.assertIn("enrichment[owner]: 1 failed", msg)
        self.assertNotIn("TFL_CONCURRENT_SECRET", msg)
        self.assertTrue(any(s.startswith("fetch_sources[orent]:") for s in stages))
        self.assertIn("enrichment[owner]: 1 failed", stages)

    def test_adaptive_watch_interval_follows_london_peak_and_offpeak_hours(self):
        import datetime as dt

        tz = watch.LONDON
        # Wednesday 10:30 UK -> peak fast cadence (10m from 15m base)
        self.assertEqual(watch.interval_minutes(dt.datetime(2026, 12, 9, 10, 30, tzinfo=tz)), 10.0)
        # Saturday 14:00 UK -> letting agents open Saturday, still peak (10m)
        self.assertEqual(watch.interval_minutes(dt.datetime(2026, 12, 12, 14, 0, tzinfo=tz)), 10.0)
        # Sunday 14:00 UK -> standard base cadence (15m)
        self.assertEqual(watch.interval_minutes(dt.datetime(2026, 12, 13, 14, 0, tzinfo=tz)), 15.0)
        # Wednesday 20:30 UK -> evening shoulder (15m)
        self.assertEqual(watch.interval_minutes(dt.datetime(2026, 12, 9, 20, 30, tzinfo=tz)), 15.0)
        # Overnight 02:15 UK -> gentler cadence (24m from 15m base)
        self.assertEqual(watch.interval_minutes(dt.datetime(2026, 12, 9, 2, 15, tzinfo=tz)), 24.0)

        # Explicit env overrides take precedence
        with patch.object(config, "WATCH_PEAK_INTERVAL_MIN", 6), \
                patch.object(config, "WATCH_OFFPEAK_INTERVAL_MIN", 30):
            self.assertEqual(watch.interval_minutes(dt.datetime(2026, 12, 9, 9, 0, tzinfo=tz)), 6.0)
            self.assertEqual(watch.interval_minutes(dt.datetime(2026, 12, 9, 23, 30, tzinfo=tz)), 30.0)


if __name__ == "__main__":
    unittest.main()
