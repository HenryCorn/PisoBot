"""Rental edge, offline, including the interleaved scan and post-receipt work."""
import datetime as dt
import io
import os
from pathlib import Path
import queue
import threading
import time
from unittest.mock import Mock, patch

from PIL import Image

from pisobot import (archive, bot, cache, config, costs, facts, factsdb, floorplan, hunt, leads, main,
                     opportunity, photos, ranking, renter, sweep, telegram, tracker, users, watch)
from pisobot.sources import rental_in_scope, rightmove
from test_archive import ArchiveBase, advert
from test_sweep import JudgingBase
from test_users import Base, FRIEND, OWNER, home, message
from test_wp3 import NOW, publish


class ValueTests(ArchiveBase):
    def test_added_today_does_not_reset_an_older_listing_but_a_reduction_can(self):
        flat = home(1, 1200)
        flat.first_listed = "2026-01-15"
        flat.update_reason, flat.update_date = "added", NOW.date().isoformat()
        self.assertEqual(telegram.age_text(flat, NOW.date()), "Updated today · first listed 15 Jan 2026")
        self.assertFalse(opportunity.assess(flat, today=NOW.date()).priority)
        flat.update_reason = "reduced"
        self.assertEqual(telegram.age_text(flat, NOW.date()), "Reduced today")
        self.assertTrue(opportunity.assess(flat, today=NOW.date()).priority)

    def test_roomier_cheaper_flat_wins_even_with_five_more_minutes(self):
        big = advert(1, 1500, floor_area_m2=50, travel_minutes=35, crime_score=45)
        small = advert(2, 1600, floor_area_m2=31, travel_minutes=30, crime_score=45)
        for flat in (big, small):
            costs.compute(flat)
            flat.opportunity = opportunity.assess(flat)
        self.assertLess(ranking.score(big), ranking.score(small))
        small.first_listed_at = NOW.isoformat()
        self.assertIsNone(renter.tier(small, OWNER, NOW))
        big.red_flags = ["Check condition"]
        big.first_listed_at = NOW.isoformat()
        big.opportunity = opportunity.assess(big)
        self.assertIsNone(renter.tier(big, OWNER, NOW))

    def test_comparison_uses_recent_distinct_similar_flats_and_cached_sizes(self):
        target = advert(1, 1350, floor_area_m2=47, furnishing="furnished")
        sample = [advert(i, 1490 + i * 10) for i in range(2, 8)]
        for flat in sample:
            cache.put("rm_detail", flat.id, {"floor_area_m2": 45, "description": "Private flat"})
        archive.upsert(sample[:-1] + [advert(50, 1510, address=sample[0].address, source="otmr"),
                                      advert(51, 1900, floor_area_m2=75), advert(52, 1950, lat=51.65),
                                      advert(53, 2000, furnishing="unfurnished"),
                                      advert(54, 999, description="Shared kitchen"),
                                      advert(55, 1200, scheme="London Living Rent")], "head")
        archive.upsert([advert(56, 1250)], "head", at=(tracker.now() - dt.timedelta(days=45)).isoformat())
        self.assertIsNone(opportunity.comparisons([target])[target.key])
        archive.upsert(sample[-1:], "head")
        comp = opportunity.comparisons([target])[target.key]
        self.assertEqual((comp.count, comp.median, comp.similar_size), (6, 1535, True))
        costs.compute(target)
        target.opportunity = opportunity.assess(target, comp)
        card = telegram.format_listing(target)
        self.assertIn("12% below", card)
        self.assertIn("capped sample", card)
        self.assertNotIn("below local median", card)

    def test_minimum_exception_is_specific_to_verified_providers_and_the_default_floor(self):
        for source in ("lq", "stb"):
            scheme = advert(1, 895, source, scheme="London Living Rent")
            self.assertTrue(rental_in_scope(scheme))
            self.assertIsNone(main.passes_basic(scheme, stage="cheap"))
            with patch.object(config, "RENT_MIN", 1100):
                self.assertFalse(rental_in_scope(scheme))
            with patch.dict(os.environ, {"RENTAL_EDGE": "0"}):
                self.assertFalse(rental_in_scope(scheme))
        self.assertEqual(main.passes_basic(advert(2, 895, scheme="London Living Rent"), stage="cheap"), "min_rent")
        self.assertFalse(rental_in_scope(advert(3, 0, "lq", scheme="Rent to Buy")))


class RadarTests(JudgingBase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"EXTRACT_DISABLE": "1"}))

    def test_syndication_is_quiet_only_after_a_matching_card_is_delivered(self):
        pair = [advert(n, 1250, source, address="12 Sample Road, London E5", agent=office)
                for n, source, office in ((1, "rm", "Example North"), (2, "otmr", "Example North Lettings"))]
        archive.upsert(pair, "head")
        with patch.object(main.SOURCES["otmr"], "refine", return_value=True), \
                patch.object(telegram, "send_listing", return_value={}) as send:
            main._run(["rm", "otmr"], False, False, rentals=True, watch=True, prefetched=(pair, []))
        first, second = [call.args[0] for call in send.call_args_list]
        self.assertFalse(first.quiet_match)
        self.assertTrue(second.quiet_match)
        self.assertFalse(opportunity.priority(second))
        self.assertIsNone(renter.tier(second, OWNER))
        self.assertIn("Possible repeat", telegram.format_listing(second))
        self.assertEqual(self.seen(), {"rm:1", "otmr:2"})
        seen = main.load_seen()
        pair[1].agent = "Another firm"
        self.assertIsNone(opportunity.other_portal(pair[1], seen, main._now()[:10]))
        pair[1].agent = pair[0].agent
        self.assertIsNone(opportunity.other_portal(pair[1], seen, "2020-01-01"))
        seen["rm:1"].pop("lead")
        self.assertIsNone(opportunity.other_portal(pair[1], seen, main._now()[:10]))

    def test_service_spends_the_spare_page_halfway_through_the_start_to_start_interval(self):
        watcher = watch.Watcher(["rm", "sr"])
        stop, events, clock = threading.Event(), [], Mock()
        clock.monotonic.return_value = 0

        def wait(timeout):
            if events:
                clock.monotonic.return_value = 300
            raise queue.Empty

        def cycle(*args, **kw):
            events.append("full")
            clock.monotonic.return_value = 45
            return {"matches": 0}

        def radar(event, deadline):
            events.append((watcher._radar_sources, deadline))
            stop.set()

        with patch.object(watch, "time", clock), patch.object(watcher.pending, "get", side_effect=wait), \
                patch.object(watch, "interval_minutes", return_value=10), patch.object(watch.random, "uniform", return_value=1), \
                patch.object(watcher, "cycle", side_effect=cycle), patch.object(watcher, "radar", side_effect=radar), \
                patch.object(watcher, "start_facts_step"):
            watcher.serve(stop, lambda *a: stop.wait(timeout=3))
        self.assertEqual(events, ["full", (["rm"], 585)])

    def test_midcycle_page_finds_outer_match_once_and_keeps_both_caps_and_the_page_budget(self):
        users.save_params(self.owner, {"rent": 1600, "budget": 1800})
        outer = advert(10, 1450, lat=51.64, agent="Branch & Co")
        rejected = [advert(11, 1599, lat=51.64), advert(12, 1610, lat=51.64, description="Bills included")]
        calls = []

        def pages(page_limit):
            calls.append((page_limit, config.RENT_SEARCH_MILES))
            return [] if page_limit == 2 else [outer, *rejected]

        watcher = watch.Watcher(["rm"])
        watcher._radar_sources = ["rm"]
        stop = threading.Event()
        with patch.object(config, "RENT_MAX_PAGES", 3), patch.object(sweep, "step"), \
                patch.object(rightmove, "fetch", side_effect=pages):
            watcher.cycle()
            watch._put_meta("sweep_base:rm", main.settings_key(self.owner))
            self.assertEqual(watcher.radar(stop, time.monotonic() + 30), 1)
            self.assertEqual(calls, [(2, 5), (1, 10)])
            self.assertEqual(watcher.radar(stop, time.monotonic() + 30), 0)
        self.assertEqual(self.alerts, [(outer.key, "new")])
        self.assertEqual(main.load_seen()[outer.key]["lead"]["via"], "radar")
        self.assertEqual(config.RENT_SEARCH_MILES, 5)
        outcomes = {r["key"]: r["outcome"] for r in archive.verdicts_since(OWNER, 1)}
        self.assertEqual(outcomes, {"rm:10": "matched", "rm:11": "all_in_cap", "rm:12": "rent_cap"})

    def test_no_radar_alert_before_baseline_or_outside_criteria(self):
        watcher = watch.Watcher(["rm"])
        watcher._radar_sources = ["rm"]
        watcher._budgets[OWNER] = main.new_alert_budget()
        with patch.object(rightmove, "fetch", return_value=[advert(22, 1200)]):
            watcher.radar(threading.Event(), time.monotonic() + 30)
        self.assertEqual(self.alerts, [])
        self.assertFalse(self.seen())

    def test_focus_quiets_ordinary_matches_but_still_records_delivery(self):
        first = advert(3, 1500, floor_area_m2=31)
        archive.upsert([first], "head")
        renter.ready(["focus", "yes"], 1600)
        with patch.object(telegram, "send_listing", return_value={}) as send:
            main._run(["rm"], False, False, rentals=True, watch=True, prefetched=([first], []))
        item = send.call_args.args[0]
        self.assertTrue(item.quiet_match)
        self.assertIsNone(item.urgency)
        self.assertIn(item.key, self.seen())

    def test_priority_orders_the_queue_and_profile_days_affect_fare_not_eligibility(self):
        items = [advert(1, 1450, floor_area_m2=31), advert(2, 1350, floor_area_m2=55)]
        archive.upsert(items, "head")
        renter.ready(["days", "8"], 1600)
        with patch.object(main.enrich, "journey", return_value={
                "minutes": 25, "route": "Tube", "station": "Test", "walk": 5, "fare_pence": 300}), \
                patch.object(telegram, "send_listing", return_value={}) as send:
            main._run(["rm"], False, False, rentals=True, watch=True, prefetched=(items, []),
                      alert_budget={"remaining": 1, "attempts": 1})
        first = send.call_args.args[0]
        self.assertEqual((first.key, first.urgency, first.commute_cost_monthly), ("rm:2", "top", 48))
        self.assertEqual(self.seen(), {"rm:2"})
        self.assertIn("Priority: 0 booked from 1", hunt.report("/edge", self.owner))


class ApplicationTests(Base):
    def test_two_uk_slots_expire_and_only_selected_facts_go_into_the_draft(self):
        renter.ready(["slots", "tomorrow", "17:30;", "Sat", "11:00"], 1600, NOW)
        for name in ("video", "docs", "funds", "guarantor"):
            renter.ready([name, "yes"], 1600, NOW)
        with patch.object(tracker, "now", return_value=NOW):
            draft, _ = renter.draft({"address": "One Street"}, NOW.date())
        self.assertIn("Wed 11 Nov 17:30 or Sat 14 Nov 11:00", draft)
        self.assertIn("video viewing", draft)
        self.assertIn("documents ready", draft)
        self.assertNotIn("guarantor", draft.lower())
        self.assertNotIn("funds", draft.lower())
        with patch.object(tracker, "now", return_value=NOW + dt.timedelta(days=8)):
            self.assertNotIn("11:00", renter.draft({})[0])
        with users.use(self.admit()):
            self.assertNotIn("video viewing", renter.draft({})[0])
        with self.assertRaises(ValueError):
            renter.ready(["days", "32"], 1600)

    def test_follow_up_is_once_during_office_hours_and_opt_out_is_respected(self):
        listing = publish(home())
        tracker.move(listing, "enquired", at=NOW)
        later = NOW + dt.timedelta(hours=25)
        self.assertFalse(tracker.due_reminders(NOW + dt.timedelta(hours=22)))
        renter.ready(["chase", "no"], 1500)
        self.assertFalse(tracker.due_reminders(later))
        renter.ready(["chase", "yes"], 1500)
        [(key, flag, text, _)] = tracker.due_reminders(later)
        self.assertIn("cancellation", text)
        tracker.reminded(key, flag)
        self.assertFalse(tracker.due_reminders(later))

    def test_commands_use_the_right_profile_and_never_start_a_crawl(self):
        guest = self.admit()
        client, trigger = Mock(), Mock()
        handler = bot.Handler(OWNER, trigger, client)
        listings = [advert(i, 1400, agent="Agent & Co") for i in (1, 2)]
        archive.upsert(listings, "head")
        archive.record_verdicts(OWNER, [(l.key, "matched", 1400, 1680, 30, 40) for l in listings],
                                main.settings_key(users.owner()))
        for cmd, expected in (("/edge", "E5"), ("/agents", "Agent &amp; Co"), ("/ready 1500", "£45,000"),
                              ("/leads", "Westminster"), ("/lead 1 bed E17 £1450 pcm", "Unverified")):
            handler.handle(message(cmd, OWNER))
            self.assertIn(expected, client.call.call_args.kwargs["text"])
        self.assertNotIn("Agent", hunt.report("/agents", guest))
        trigger.assert_not_called()

    def test_actual_bookings_not_unconfirmed_stage_prompts_drive_conversion(self):
        flat = home(2)
        record = main._record(flat, "2026-11-10", True)
        record.update(first="2026-11-10T10:00", lead={"priority": True, "via": "radar"})
        main.save_seen({flat.key: record})
        owner = users.owner()
        tracker.move(publish(flat), "viewing", at=NOW)
        self.assertIn("0.0 per 10 alerts", hunt.report("/edge", owner, NOW))
        tracker.set_viewing(flat.key, NOW + dt.timedelta(days=2), at=NOW)
        self.assertIn("10.0 per 10 alerts", hunt.report("/edge", owner, NOW))
        self.assertNotIn("per 10 alerts", hunt.report("/edge", self.admit(), NOW))

    def test_maildir_is_owner_only_deduplicated_and_never_relays_message_content(self):
        folder = self.state / "new"
        folder.mkdir()
        body = "From: Alerts <x@foxtons.co.uk>\nSubject: 1 bed E17\n\n£1450 pcm. Private contact 12345."
        (folder / "one").write_text(body)
        (folder / "copy").write_text(body)
        (folder / "fake").write_text(body.replace("foxtons", "notfoxtons").replace("1450", "1350"))
        owner, friend, sent = users.owner(), self.admit(), []
        with patch.dict(os.environ, {"LEAD_MAILDIR": str(self.state)}):
            with users.use(friend):
                leads.check(friend, sent.append)
                self.assertEqual(sent, [])
            with users.use(owner):
                leads.check(owner, sent.append)
                leads.check(owner, sent.append)
        self.assertEqual(len(sent), 1)
        self.assertIn("£1,450", sent[0])
        self.assertNotIn("12345", sent[0])
        self.assertIsNone(leads.screen("1 bed N7 £375 pw", owner))
        self.assertIsNone(leads.screen("Room only. 1 bed E17 £1,200 pcm", owner))


class PreviewTests(Base):
    def test_focus_text_keeps_the_action_keyboard(self):
        flat = home(10)
        flat.quiet_match = True
        with patch.object(telegram, "_call", return_value={}) as post, patch.object(telegram.collage, "build") as header:
            telegram.send_listing(flat)
        header.assert_not_called()
        self.assertEqual(post.call_args.kwargs["disable_notification"], "true")
        self.assertIn("reply_markup", post.call_args.kwargs)

    def test_priority_text_precedes_isolated_preview_even_without_paid_apis(self):
        flat = home(4, 1250)
        flat.images = ["https://image.example/4.jpg"]
        flat.opportunity = opportunity.assess(flat)
        self.assertTrue(flat.opportunity.priority)
        card = {"result": {"message_id": 812}}
        data = io.BytesIO()
        Image.new("RGB", (300, 200), "black").save(data, "JPEG")
        with patch.dict(os.environ, {"EPC_TOKEN": "", "EPC_API_TOKEN": "", "FLOORPLAN_AREA": "0",
                                     "LOCAL_VISION_MODEL": ""}), \
                patch.object(telegram.collage, "build", side_effect=AssertionError("blocking collage")), \
                patch.object(telegram, "_call", return_value=card) as post, \
                patch.object(floorplan, "download", return_value=data.getvalue()) as download:
            self.assertEqual(telegram.send_listing(flat), card)
            self.assertEqual(post.call_args.args[0], "sendMessage")
            self.assertIn("reply_markup", post.call_args.kwargs)
            facts.defer([(flat, card)], OWNER)
            self.assertFalse(factsdb.exists())
            self.assertEqual(facts.flush(), 1)
            download.assert_not_called()
            self.assertTrue(facts.worker_enabled())
            result = facts.run_step(active=lambda _: True, hidden=lambda *a: False)
            self.assertEqual(result["sent"], 1)
            self.assertEqual(post.call_args.args[0], "sendPhoto")
            self.assertIn("Dark photos", post.call_args.kwargs["caption"])
            self.assertEqual(post.call_args.kwargs["reply_to_message_id"], 812)
            self.assertEqual(post.call_args.kwargs["disable_notification"], "true")
            self.assertFalse(facts.pending())

    def test_vision_is_local_only_and_uses_closed_vocabulary(self):
        with patch.object(photos.budget, "time_left", return_value=5), \
                patch.dict(os.environ, {"LOCAL_VISION_MODEL": "local:small"}), \
                patch.object(photos.requests.Session, "post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"response": '{"storage": true, "raw": "contact someone"}'}
            self.assertEqual(photos._vision(b"example"), ["built-in storage"])
            self.assertTrue(post.call_args.args[0].startswith("http://127.0.0.1:"))
            self.assertFalse(post.call_args.kwargs["allow_redirects"])
