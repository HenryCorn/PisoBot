import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import requests

from pisobot import cache, config, main, net, waf
from pisobot.sources import cached_search, openrent


def index_html(rows=None):
    """Sanitized structure of the site's actual inline JS, including trailing commas."""
    rows = [index_row()] if rows is None else rows
    arrays = "\n".join(f"var {key} = [{','.join(str(row[key]) for row in rows)}{',' if rows else ''}];"
                       for key in openrent.ARRAYS)
    return f"""<html><script>
        var SEARCHLAT = 51.5152; var SEARCHLNG = -0.1419;
        var SEARCHRADIUS = -1; SEARCHRADIUS = 9;
        var NUMBEROFPROPERTIES = {len(rows)};
        {arrays}
        var lockedForHours = 0; var userVtState = parseInt(0);
        if (userVtState === 2) {{ lockedForHours = 12; }}
        else if (userVtState === 0) {{ lockedForHours = 24; }}
        </script></html>"""


def index_row(identifier=700001, **kwargs):
    return {"PROPERTYIDS": identifier, "PROPERTYLISTLATITUDES": 51.52,
            "PROPERTYLISTLONGITUDES": -0.15, "prices": 1300, "bedrooms": 1,
            "isshared": 0, "isstudio": 0, "nonStudents": 1, "islivelistBool": 1,
            "dateFirstListedMs": 1700000000000 + identifier, "propertyTypes": 2, "bills": 0, **kwargs}


def card(identifier=700001, **kwargs):
    return {"i": 0, "id": identifier, "letAgreed": False, "title": "1 Bed Flat, Example Road, W1",
            "description": "Bright self-contained flat", "imageUrl": "//imagescdn.openrent.co.uk/listings/700001/photo.JPG_homepage.JPG",
            "details": ["1 Bed", "1 Bath", "Furnished"], "rentPerMonth": 1300.0, "rentPerWeek": 300,
            "lastUpdated": "around 2 days ago", "isNew": False, "isMultiRoom": False,
            "maxRoomRentPerMonth": 0, "maxRoomRentPerWeek": 0, "isShownAsFeatured": False,
            "featuredPhotoUrls": [], **kwargs}


def detail_html(identifier=700001, description="A bright flat.<br>Floor area: 42 sq m.", rent=1300,
                available="20 November, 2026"):
    return f"""<html><head><link rel="canonical"
        href="https://www.openrent.co.uk/property-to-rent/london/1-bed-flat-example-road-w1/{identifier}"></head>
        <body><a class="lightbox_item d-block" href="//imagescdn.openrent.co.uk/listings/{identifier}/full.JPG">
        <img src="//imagescdn.openrent.co.uk/listings/{identifier}/full.JPG"></a>
        <div id="descriptionText" class="description-text"><div><p>{description}</p></div>
        <button id="toggleDescriptionText"><span>Read more</span></button></div>
        <table><tr><td class="fw-medium">Deposit</td><td>&#xA3;1,450.00</td></tr>
        <tr><td class="fw-medium">Rent PCM</td><td>&#xA3;{rent:,}.00</td></tr>
        <tr><td>Bills Included</td><td><svg class="text-danger or-icon"><path d="M18 6"></path></svg></td></tr>
        <tr><td>Available From</td><td>{available}</td></tr></table></body></html>"""


class OpenRentTests(unittest.TestCase):
    def setUp(self):
        cache._data = {}
        waf.reset_state()
        env = patch.dict(os.environ, {"OPENRENT_WAF_BROWSER": "0"})
        env.start()
        self.addCleanup(env.stop)

    def test_search_reads_full_arrays_not_just_html_cards(self):
        rows = [index_row(700001), index_row(700002, bills=1)]
        with patch.object(net, "page", side_effect=[index_html(rows), json.dumps([card(700001), card(700002)])]) as page:
            homes = openrent.search()
        self.assertEqual([home.id for home in homes], ["700002", "700001"])
        self.assertEqual(page.call_args_list[0].kwargs["params"],
                         {"term": "Oxford Circus", "latn": 51.5152, "lngn": -0.1419, "area": 9,
                          "searchType": "km", "prices_max": 1600, "bedrooms_min": 1})
        self.assertEqual(page.call_args_list[1].kwargs["params"], [("ids", 700002), ("ids", 700001)])
        home = homes[0]
        self.assertEqual((home.key, home.url, home.rent, home.bedrooms, home.lat, home.lng, home.bills),
                         ("orent:700002", "https://www.openrent.co.uk/700002", 1300, 1, 51.52, -0.15, 0))
        self.assertEqual(home.address, "Example Road, W1")
        self.assertEqual(homes[1].utilities_monthly, config.RENT_BILLS_ESTIMATE)
        self.assertEqual(homes[1].bills, config.RENT_BILLS_ESTIMATE + homes[1].council_tax_monthly)
        self.assertTrue(home.image.startswith("https://imagescdn.openrent.co.uk/"))

    def test_filters_before_metadata_requests_and_includes_early_bird_unless_respect_lock_set(self):
        recent_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000) - 2 * 3600 * 1000
        variants = [{"prices": 1700}, {"prices": 900}, {"bedrooms": 0}, {"isshared": 1},
                    {"isstudio": 1}, {"nonStudents": 0}, {"islivelistBool": 0}, {"propertyTypes": 3},
                    {"PROPERTYLISTLATITUDES": 51.8}, {"dateFirstListedMs": 9999999999999}]
        rows = ([index_row(700001), index_row(700099, dateFirstListedMs=recent_ms)]
                + [index_row(700002 + i, **values) for i, values in enumerate(variants)])
        with patch.object(net, "page", side_effect=[
                index_html(rows), json.dumps([card(700099), card(700001)])]) as page:
            homes = openrent.search()
        self.assertEqual([h.id for h in homes], ["700099", "700001"])
        self.assertEqual(page.call_args.kwargs["params"], [("ids", 700099), ("ids", 700001)])
        self.assertIn("Early-Bird (<24h", homes[0].description)
        self.assertEqual(homes[0].update_reason, "added")
        self.assertIsNotNone(homes[0].first_listed_at)
        self.assertNotIn("Early-Bird", homes[1].description)

        with patch.dict(os.environ, {"OPENRENT_RESPECT_LOCK": "1"}), \
                patch.object(net, "page", side_effect=[index_html(rows), json.dumps([card(700001)])]) as page:
            homes_locked = openrent.search()
        self.assertEqual([h.id for h in homes_locked], ["700001"])
        self.assertEqual(page.call_args.kwargs["params"], [("ids", 700001)])

    def test_early_bird_locked_detail_falls_back_without_caching_until_unlocked(self):
        recent_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000) - 3600 * 1000
        row = index_row(700099, dateFirstListedMs=recent_ms)
        row["early_bird"] = True
        home = openrent._listing(card(700099), row)
        locked_html = """<html><head><link rel="canonical"
            href="https://www.openrent.co.uk/property-to-rent/london/1-bed-flat/700099"></head>
            <body><div>Early Bird exclusive access for the first 24 hours.</div>
            <table><tr><td class="fw-medium">Rent PCM</td><td>&#xA3;1,300.00</td></tr></table></body></html>"""
        with patch.object(net, "page", return_value=locked_html):
            self.assertTrue(openrent.refine(home))
        self.assertIsNone(cache.get("orent_detail", "700099"))
        with patch.object(net, "page", return_value=detail_html(identifier=700099)):
            self.assertTrue(openrent.refine(home))
        self.assertIsNotNone(cache.get("orent_detail", "700099"))

    def test_early_bird_omitted_from_metadata_batch_never_fails_search_and_refines_address(self):
        recent_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000) - 2 * 3600 * 1000
        rows = [index_row(700001), index_row(3141512, prices=1500, dateFirstListedMs=recent_ms)]
        with patch.object(net, "page", side_effect=[index_html(rows), json.dumps([card(700001)])]) as page:
            homes = openrent.search()
        self.assertEqual([h.id for h in homes], ["3141512", "700001"])
        self.assertEqual(page.call_count, 2)
        eb = homes[0]
        self.assertEqual((eb.address, eb.rent, eb.bedrooms), ("OpenRent #3141512", 1500.0, 1))
        self.assertIn("Early-Bird (<24h", eb.description)

        # All-early-bird batch returning [] also succeeds without failing the source
        only_eb = [index_row(3141512, prices=1500, dateFirstListedMs=recent_ms)]
        with patch.object(net, "page", side_effect=[index_html(only_eb), "[]"]) as page:
            self.assertEqual([h.id for h in openrent.search()], ["3141512"])
            self.assertEqual(page.call_count, 2)

        # Detail page populates street + outcode from <h1> and rejects Let Agreed cleanly
        eb_detail = detail_html(identifier=3141512, rent=1500).replace(
            "<body>", "<body><h1>1 Bed Flat, Finchley Road, NW11</h1>")
        with patch.object(net, "page", return_value=eb_detail):
            self.assertTrue(openrent.refine(eb))
        self.assertEqual((eb.address, eb.outcode), ("Finchley Road, NW11", "NW11"))

        let_eb = openrent._early_bird_listing({**index_row(3141513, prices=1500, dateFirstListedMs=recent_ms),
                                               "early_bird": True})
        let_html = detail_html(identifier=3141513, rent=1500).replace(
            "<body>", '<body><span class="badge">Let Agreed</span><h1>1 Bed Flat, Finchley Road, NW11</h1>')
        with patch.object(net, "page", return_value=let_html):
            self.assertFalse(openrent.refine(let_eb))
            self.assertFalse(let_eb.detail_unavailable)

    def test_card_exclusions_even_if_index_is_misclassified(self):
        titles = ["Studio Flat, Road, W1", "Room in a Shared Flat, Road, W1",
                  "1 Bed Flat, Road, W1 - students only", "1 Bed Retirement Flat, Road, W1"]
        for title in titles:
            with self.subTest(title=title):
                self.assertIsNone(openrent._listing(card(title=title), index_row()))
        self.assertIsNone(openrent._listing(card(isMultiRoom=True), index_row()))
        self.assertIsNone(openrent._listing(card(letAgreed=True), index_row()))

    def test_card_mentions_do_not_override_whole_flat_fields(self):
        for description in ("Near Culinary Studio", "Shared entrance hall leading to the flat",
                            "A double room, living room", "Beautifully preserved; reserved parking"):
            with self.subTest(description=description):
                home = openrent._listing(card(description=description), index_row())
                self.assertIsNotNone(home)
                self.assertFalse(home.excluded_by_keywords())

    def test_batches_are_twenty_newest_first_and_bound_is_reported(self):
        rows = [index_row(700001 + i) for i in range(23)]
        calls = []

        def page(url, params):
            calls.append(params)
            if "propertiesbyid" not in url:
                return index_html(rows)
            return json.dumps([card(identifier) for _, identifier in reversed(params)])

        with patch.object(net, "page", side_effect=page), patch.object(config, "RENT_MAX_PAGES", 2):
            homes = openrent.search()
        self.assertEqual(len(homes), 23)
        self.assertEqual([len(params) for params in calls[1:]], [20, 3])
        self.assertEqual([h.id for h in homes], [str(700001 + i) for i in reversed(range(23))])
        with patch.object(net, "page", side_effect=page), patch.object(config, "RENT_MAX_PAGES", 1), \
                patch("sys.stderr", new_callable=io.StringIO) as error:
            homes = openrent.search()
        self.assertEqual(len(homes), 20)
        self.assertIn("inventory is incomplete", error.getvalue())

    def test_missing_schema_is_not_successful_empty_but_zero_results_are(self):
        for html in ("<html>Just a moment...</html>", index_html().replace("var prices", "var changed"),
                     index_html().replace("var bedrooms = [1,]", "var bedrooms = []"),
                     index_html().replace("var bills = [0,]", 'var bills = ["unknown",]')):
            with self.subTest(html=html[:40]), patch.object(net, "page", return_value=html):
                with self.assertRaises(ValueError):
                    openrent.search()
        with patch.object(net, "page", return_value=index_html([])) as page:
            self.assertEqual(openrent.search(), [])
            self.assertEqual(page.call_count, 1)

    def test_missing_or_wrong_metadata_id_fails_explicitly(self):
        for payload in ([], [card(700002)], [card(), card()], {"error": "blocked"},
                        [card(rentPerMonth=None)], [card(title="")]):
            with self.subTest(payload=payload), patch.object(
                    net, "page", side_effect=[index_html(), json.dumps(payload)] * 2):
                with self.assertRaises(ValueError):
                    openrent.search()

    def test_metadata_mismatch_refreshes_the_snapshot_without_keeping_partial_results(self):
        rows = [index_row(700001 + i) for i in range(21)]
        fresh = index_row(800001)
        responses = [
            index_html(rows), json.dumps([card(700001 + i) for i in range(1, 21)]), "[]",
            index_html([fresh]), json.dumps([card(800001)]),
        ]
        with patch.object(net, "page", side_effect=responses) as page, \
                patch.object(config, "RENT_MAX_PAGES", 2), patch("sys.stderr", new_callable=io.StringIO) as error:
            homes = openrent.search()
        self.assertEqual([home.id for home in homes], ["800001"])
        self.assertEqual(page.call_count, 5)
        self.assertIn("missing=['700001']", error.getvalue())
        self.assertIn("partial results discarded", error.getvalue())

    def test_persistent_metadata_mismatch_fails_after_one_refresh_with_diagnostics(self):
        with patch.object(net, "page", side_effect=[index_html(), json.dumps([card(700002)])] * 2) as page, \
                patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaisesRegex(ValueError, "missing=.*700001.*unexpected=.*700002"):
                openrent.search()
        self.assertEqual(page.call_count, 4)

    def test_malformed_metadata_is_not_retried_as_a_snapshot_race(self):
        with patch.object(net, "page", side_effect=[index_html(), '{"error":"invalid"}']) as page:
            with self.assertRaisesRegex(ValueError, "invalid response"):
                openrent.search()
        self.assertEqual(page.call_count, 2)

    def test_partial_metadata_retries_only_missing_ids_and_requires_the_complete_batch(self):
        with patch.object(net, "page", side_effect=[
                index_html([index_row(), index_row(700002)]),
                json.dumps([card(700002)]), json.dumps([card()])]) as page, \
                patch("sys.stderr", new_callable=io.StringIO) as error:
            homes = openrent.search()
        self.assertEqual({home.id for home in homes}, {"700001", "700002"})
        self.assertEqual(page.call_count, 3)
        self.assertEqual(page.call_args.kwargs["params"], [("ids", 700001)])
        self.assertIn("retrying only those IDs once", error.getvalue())

    def test_missing_id_retry_cannot_accept_incomplete_wrong_duplicate_or_malformed_cards(self):
        for payload in ([], [card(700003)], [card(), card()], {"error": "invalid"}):
            responses = [index_html([index_row(), index_row(700002)]),
                         json.dumps([card(700002)]), json.dumps(payload)] * 2
            with self.subTest(payload=payload), patch.object(net, "page", side_effect=responses) as page, \
                    patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(ValueError):
                    openrent.search()
            self.assertEqual(page.call_count, 3 if isinstance(payload, dict) else 6)

    def test_single_unpublished_id_in_healthy_batch_skips_stale_id_on_second_snapshot(self):
        rows = [index_row(700001 + i) for i in range(8)]
        live_cards = [card(700001 + i) for i in range(1, 8)]  # 700001 just unpublished while CDN HTML lags
        responses = [index_html(rows), json.dumps(live_cards), "[]"] * 2
        with patch.object(net, "page", side_effect=responses) as page, \
                patch("sys.stderr", new_callable=io.StringIO) as error:
            homes = openrent.search()
        self.assertEqual(page.call_count, 6)
        self.assertEqual({h.id for h in homes}, {str(700001 + i) for i in range(1, 8)})
        self.assertIn("skipping stale/unpublished index ID(s)", error.getvalue())

    def test_integer_valued_index_ids_are_canonicalised_before_metadata_requests(self):
        with patch.object(net, "page", side_effect=[
                index_html([index_row(700001.0)]), json.dumps([card()])]):
            self.assertEqual(openrent.search()[0].key, "orent:700001")

    def test_ignored_location_parameters_fail_instead_of_claiming_complete_results(self):
        html = index_html().replace("SEARCHRADIUS = 9", "SEARCHRADIUS = 1")
        with patch.object(net, "page", return_value=html):
            with self.assertRaisesRegex(ValueError, "does not cover"):
                openrent.search()

    def test_duplicate_index_ids_only_requested_once(self):
        with patch.object(net, "page", side_effect=[index_html([index_row(), index_row()]), json.dumps([card()])]) as page:
            self.assertEqual(len(openrent.search()), 1)
        self.assertEqual(page.call_args.kwargs["params"], [("ids", 700001)])

    def test_cache_minutes_expiry_and_filter_changes_refresh(self):
        home = openrent._listing(card(), index_row())
        with patch.object(openrent, "search", return_value=[home]) as search, \
                patch.object(config, "RENT_REFRESH_MINUTES", 10, create=True):
            openrent.fetch()
            self.assertEqual(openrent.fetch()[0].key, home.key)
            self.assertEqual(search.call_count, 1)
            with patch.object(config, "MAX_RENT", 1500):
                openrent.fetch()
            self.assertEqual(search.call_count, 2)
            cache._data["rent_search"]["orent"]["at"] = (
                dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=11)).isoformat()
            with patch.object(config, "MAX_RENT", 1500):
                openrent.fetch()
            self.assertEqual(search.call_count, 3)

    def test_legacy_cache_refresh_hours_still_supported(self):
        with patch.object(config, "RENT_REFRESH_HOURS", 2):
            search = Mock(return_value=[])
            cached_search("test-orent", search)
            cached_search("test-orent", search)
            self.assertEqual(search.call_count, 1)

    def test_refine_reads_nested_description_deposit_availability_full_photos_and_cache(self):
        home = openrent._listing(card(), index_row())
        with patch.object(net, "page", return_value=detail_html()) as page:
            self.assertTrue(openrent.refine(home))
            second = openrent._listing(card(), index_row())
            self.assertTrue(openrent.refine(second))
        self.assertEqual(page.call_count, 1)
        self.assertEqual((home.min_deposit, home.available, home.floor_area_m2), (1450, "2026-11-20", 42))
        self.assertEqual(home.image, "https://imagescdn.openrent.co.uk/listings/700001/full.JPG")
        self.assertEqual(home.bills, config.RENT_BILLS_ESTIMATE + home.council_tax_monthly)
        cache._data["orent_detail"]["700001"]["at"] = "2000-01-01T00:00:00+00:00"
        with patch.object(net, "page", return_value=detail_html(rent=1400)) as page:
            self.assertTrue(openrent.refine(second))
        self.assertEqual((page.call_count, second.rent), (1, 1400))

    def test_details_reject_shared_students_retirement_small_flat_and_price_increase(self):
        for description in ("Flat with shared kitchen", "Students only", "Retirement accommodation",
                            "Floor area: 18 sq m."):
            cache._data = {}
            home = openrent._listing(card(), index_row())
            with self.subTest(description=description), patch.object(net, "page", return_value=detail_html(description=description)):
                self.assertFalse(openrent.refine(home))
        cache._data = {}
        with patch.object(net, "page", return_value=detail_html(rent=1800)):
            self.assertFalse(openrent.refine(openrent._listing(card(), index_row())))

    def test_details_are_reused_beyond_search_ttl_but_changed_price_refreshes(self):
        with patch.object(net, "page", return_value=detail_html()) as page:
            openrent.refine(openrent._listing(card(), index_row()))
            cache._data["orent_detail"]["700001"]["at"] = (
                dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat()
            openrent.refine(openrent._listing(card(), index_row()))
        self.assertEqual(page.call_count, 1)
        with patch.object(net, "page", return_value=detail_html(rent=1250)) as page:
            changed = openrent._listing(card(rentPerMonth=1250), index_row(prices=1250))
            self.assertTrue(openrent.refine(changed))
        page.assert_called_once()
        self.assertEqual(changed.rent, 1250)

    def test_zero_and_nonzero_bills_estimates_share_the_same_detail_cache(self):
        with patch.object(net, "page", return_value=detail_html()) as page:
            with patch.object(config, "RENT_BILLS_ESTIMATE", 0):
                first = openrent._listing(card(), index_row())
                self.assertTrue(openrent.refine(first))
                self.assertEqual((first.utilities_monthly, first.bills), (0, first.council_tax_monthly))
            with patch.object(config, "RENT_BILLS_ESTIMATE", 100):
                second = openrent._listing(card(), index_row())
                self.assertTrue(openrent.refine(second))
                self.assertEqual((second.utilities_monthly, second.bills), (100, 100 + second.council_tax_monthly))
        self.assertEqual(page.call_count, 1)

    def test_refine_failure_does_not_cache_success_and_bills_are_authoritative(self):
        for html in ("<html>challenge</html>", detail_html(identifier=999), detail_html().replace("descriptionText", "missing"),
                     detail_html().replace("Rent PCM", "Rent changed")):
            with self.subTest(html=html[:30]), patch.object(net, "page", return_value=html):
                self.assertFalse(openrent.refine(openrent._listing(card(), index_row())))
            self.assertIsNone(cache.get("orent_detail", "700001"))
        with patch.object(net, "page", return_value=detail_html()):
            home = openrent._listing(card(), index_row(bills=1))
            self.assertTrue(openrent.refine(home))
            self.assertEqual(home.bills, config.RENT_BILLS_ESTIMATE + home.council_tax_monthly)

    def test_refine_sets_detail_unavailable_for_blocks_and_transient_errors_not_404_410(self):
        for status, expected in [(202, True), (405, True), (503, True), (404, False), (410, False)]:
            resp = requests.Response()
            resp.status_code = status
            err = net.FetchBlocked(response=resp) if status in (202, 405, 503) else requests.HTTPError(response=resp)
            home = openrent._listing(card(), index_row())
            with self.subTest(status=status), patch.object(net, "page", side_effect=err), \
                    patch("sys.stderr", new_callable=io.StringIO):
                self.assertFalse(openrent.refine(home))
                self.assertEqual(home.detail_unavailable, expected)
        home = openrent._listing(card(), index_row())
        with patch.object(net, "page", side_effect=requests.ConnectionError("offline")), \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertFalse(openrent.refine(home))
            self.assertTrue(home.detail_unavailable)
        with patch.object(net, "page", return_value=detail_html()):
            self.assertTrue(openrent.refine(home))
            self.assertFalse(home.detail_unavailable)


def _http_response(status=200, body="", headers=None, url="https://www.openrent.co.uk/properties-to-rent/oxford-circus"):
    result = requests.Response()
    result.status_code = status
    result._content = body.encode("utf-8")
    result.url = url
    result.headers.update(headers or {})
    return result


def _ws_server_frame(opcode, payload, fin=True):
    first = (0x80 if fin else 0x00) | (opcode & 0x0F)
    n = len(payload)
    if n < 126:
        return bytes([first, n]) + payload
    if n < 65536:
        return bytes([first, 126]) + struct.pack("!H", n) + payload
    return bytes([first, 127]) + struct.pack("!Q", n) + payload


def _ws_read_client_frame(conn):
    def exact(k):
        buf = bytearray()
        while len(buf) < k:
            chunk = conn.recv(k - len(buf))
            if not chunk:
                raise EOFError("client closed")
            buf.extend(chunk)
        return bytes(buf)

    b0, b1 = exact(2)
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", exact(8))[0]
    mask = exact(4) if masked else b"\x00\x00\x00\x00"
    raw = exact(length)
    payload = bytes(b ^ mask[i & 3] for i, b in enumerate(raw)) if masked else raw
    return b0 & 0x0F, masked, payload


class OpenRentWafTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pisobot-test-orent-waf-")
        self.addCleanup(self.tmp.cleanup)
        self.cache_path = Path(self.tmp.name) / "cache.json"
        net._hosts.clear()
        waf.reset_state()
        waf._set_session_cookie(None)
        self.addCleanup(lambda: waf._set_session_cookie(None))
        self.addCleanup(waf.reset_state)
        self.addCleanup(net._hosts.clear)
        for target in (
            patch.dict(os.environ, {
                "FETCH_CHAIN": "plain",
                "FETCH_MIN_GAP_S": "0",
                "DECODO_AUTH_TOKEN": "",
                "PISOBOT_STATE_DIR": self.tmp.name,
            }),
            patch.object(cache, "PATH", str(self.cache_path)),
            patch.object(cache, "_data", {}),
        ):
            target.start()
            self.addCleanup(target.stop)

    def test_default_flag_off_raises_fetch_blocked_without_spawning_or_touching_cache(self):
        challenge = _http_response(202, "", {"x-amzn-waf-action": "challenge"})
        for value in (None, "", "0"):
            with self.subTest(flag=value):
                net._hosts.clear()
                if value is None:
                    os.environ.pop("OPENRENT_WAF_BROWSER", None)
                else:
                    os.environ["OPENRENT_WAF_BROWSER"] = value
                with patch.object(net.session, "get", return_value=challenge), \
                        patch.object(subprocess, "Popen") as popen:
                    with self.assertRaises(net.FetchBlocked):
                        openrent.fetch()
                    popen.assert_not_called()
                self.assertIsNone(cache.get("orent_waf", "token"))
                self.assertFalse(self.cache_path.exists())

    def test_reuses_fresh_cached_token_without_browser_launch_and_scopes_to_openrent(self):
        os.environ["OPENRENT_WAF_BROWSER"] = "1"
        base = 1_800_000_000.0
        cache.put("orent_waf", "token", {"token": "cached-tok-123", "minted_at": base})
        seen_cookies = []

        def fake_get(url, **kwargs):
            seen_cookies.append({c.name: (c.value, c.domain) for c in net.session.cookies})
            if "propertiesbyid" in url:
                return _http_response(200, json.dumps([card(700001)]), url=url)
            return _http_response(200, index_html([index_row(700001)]), url=url)

        with patch.object(waf.time, "time", return_value=base + 839.0), \
                patch.object(net.session, "get", side_effect=fake_get), \
                patch.object(waf, "mint_token") as mint:
            homes = openrent.fetch()
        self.assertEqual([h.id for h in homes], ["700001"])
        mint.assert_not_called()
        self.assertEqual(seen_cookies[0]["aws-waf-token"], ("cached-tok-123", "www.openrent.co.uk"))

        # Other hosts never trigger OpenRent WAF minting even when OPENRENT_WAF_BROWSER=1.
        other_202 = _http_response(202, "", {"x-amzn-waf-action": "challenge"}, url="https://other.example/x")
        with patch.object(net.session, "get", return_value=other_202), \
                patch.object(waf, "mint_token") as mint:
            with self.assertRaises(net.FetchBlocked):
                waf.page("https://other.example/x")
            mint.assert_not_called()

    def test_stale_token_after_downtime_succeeds_via_plain_http_without_spawning_browser(self):
        os.environ["OPENRENT_WAF_BROWSER"] = "1"
        base = 1_800_000_000.0
        cache.put("orent_waf", "token", {"token": "9-day-old-tok", "minted_at": base})
        cache.save()
        seen_cookies = []

        def fake_get(url, **kwargs):
            seen_cookies.append({c.name: c.value for c in net.session.cookies})
            if "propertiesbyid" in url:
                return _http_response(200, json.dumps([card(700001)]), url=url)
            return _http_response(200, index_html([index_row(700001)]), url=url)

        with patch.object(waf.time, "time", return_value=base + 9 * 86400), \
                patch.object(subprocess, "Popen") as popen, \
                patch.object(waf, "mint_token") as mint, \
                patch.object(net.session, "get", side_effect=fake_get):
            homes = openrent.fetch()
        self.assertEqual([h.id for h in homes], ["700001"])
        popen.assert_not_called()
        mint.assert_not_called()
        self.assertNotIn("aws-waf-token", seen_cookies[0])
        self.assertIsNone(cache.get("orent_waf", "token"))

    def test_stale_token_mints_once_persists_to_disk_and_reuses_for_batch(self):
        os.environ["OPENRENT_WAF_BROWSER"] = "1"
        base = 1_800_000_000.0
        cache.put("orent_waf", "token", {"token": "old-tok", "minted_at": base})
        challenge = _http_response(202, "", {"x-amzn-waf-action": "challenge"})
        responses = [
            challenge,
            _http_response(200, index_html([index_row(700001)])),
            _http_response(200, json.dumps([card(700001)]), url="https://www.openrent.co.uk/search/propertiesbyid"),
        ]
        with patch.object(waf.time, "time", return_value=base + 840.0), \
                patch.object(waf.time, "monotonic", return_value=500.0), \
                patch.object(waf, "mint_token", return_value="minted-tok-999") as mint, \
                patch.object(net.session, "get", side_effect=responses):
            homes = openrent.fetch()
        self.assertEqual([h.id for h in homes], ["700001"])
        mint.assert_called_once()
        saved = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["orent_waf"]["token"], {"token": "minted-tok-999", "minted_at": base + 840.0})

    def test_reactive_202_mints_once_clears_cooldown_retries_to_200_and_caps_cycle(self):
        os.environ["OPENRENT_WAF_BROWSER"] = "1"
        base = 1_800_000_000.0
        cache.put("orent_waf", "token", {"token": "prematurely-expired", "minted_at": base})
        challenge = _http_response(202, "", {"x-amzn-waf-action": "challenge"})
        responses = [
            challenge,
            _http_response(200, index_html([index_row(700001)])),
            _http_response(200, json.dumps([card(700001)]), url="https://www.openrent.co.uk/search/propertiesbyid"),
            challenge,
        ]
        with patch.object(waf.time, "time", return_value=base + 100.0), \
                patch.object(waf.time, "monotonic", side_effect=[100.0, 400.0]), \
                patch.object(net.time, "monotonic", return_value=100.0), \
                patch.object(waf, "mint_token", return_value="fresh-after-202") as mint, \
                patch.object(net.session, "get", side_effect=responses), \
                patch("sys.stderr", new_callable=io.StringIO):
            with waf.cycle():
                homes = openrent.fetch()
                self.assertEqual([h.id for h in homes], ["700001"])
                mint.assert_called_once()
                # Inside the same cycle (even >120s later), a 202 on refine() must NOT launch a second browser.
                self.assertFalse(openrent.refine(homes[0]))
                self.assertTrue(homes[0].detail_unavailable)
                self.assertEqual(mint.call_count, 1)
        self.assertEqual(waf.metrics_snapshot(),
                         {"mints_total": 1, "last_mint_success": True})

    def test_persistent_202_and_405_captcha_fail_fetch_loudly_and_enforce_120s_cooldown(self):
        os.environ["OPENRENT_WAF_BROWSER"] = "1"
        challenge = _http_response(202, "", {"x-amzn-waf-action": "challenge"})
        # Seed a prior valid search cache entry to verify failure never overwrites it with [].
        prior_listing = openrent._listing(card(700009), index_row(700009))
        cache.put("rent_search", "orent", {
            "at": "2000-01-01T00:00:00+00:00",
            "listings": [openrent.cached_search.__globals__["snapshot"](prior_listing)],
        })

        with patch.object(waf.time, "time", return_value=2000.0), \
                patch.object(waf.time, "monotonic", return_value=100.0), \
                patch.object(net.time, "monotonic", return_value=100.0), \
                patch.object(waf, "mint_token", return_value="rejected-tok") as mint, \
                patch.object(net.session, "get", side_effect=[challenge, challenge, challenge]) as get, \
                patch("sys.stderr", new_callable=io.StringIO), \
                patch("sys.stdout", new_callable=io.StringIO):
            got, failures = main.fetch_sources(["orent"])
            self.assertEqual((got, failures), ([], ["orent"]))
            mint.assert_called_once()
            self.assertEqual(get.call_count, 2)
            self.assertEqual(net._hosts["www.openrent.co.uk"].cooldown, 400.0)
            self.assertIsNone(cache.get("orent_waf", "token"))
            # Prior cached listings untouched on loud failure.
            self.assertEqual(cache.get("rent_search", "orent")["listings"][0]["id"], "700009")

            # Immediate retry 60s later (<120s) fails before spawning another browser.
            net._hosts.clear()
            with patch.object(waf.time, "monotonic", return_value=160.0):
                with self.assertRaises(net.FetchBlocked):
                    openrent.fetch()
            self.assertEqual(mint.call_count, 1)

        # Reactive 202 -> mint once -> post-mint retry still 202: restores 300s host cooldown and fails.
        waf.reset_state()
        net._hosts.clear()
        cache.put("orent_waf", "token", {"token": "valid-age-tok", "minted_at": 1_800_000_000.0})
        with patch.object(waf.time, "time", return_value=1_800_000_050.0), \
                patch.object(waf.time, "monotonic", return_value=200.0), \
                patch.object(net.time, "monotonic", return_value=200.0), \
                patch.object(waf, "mint_token", return_value="still-202-tok") as mint, \
                patch.object(net.session, "get", side_effect=[challenge, challenge]) as get:
            with self.assertRaises(net.FetchBlocked):
                openrent.fetch()
            mint.assert_called_once()
            self.assertEqual(get.call_count, 2)
            self.assertEqual(net._hosts["www.openrent.co.uk"].cooldown, 500.0)
            self.assertIsNone(cache.get("orent_waf", "token"))

        # 405 captcha, 503 origin error, and active host cooldown never spawn a browser.
        waf.reset_state()
        net._hosts.clear()
        cache.put("orent_waf", "token", {"token": "valid-age-tok", "minted_at": 1950.0})
        captcha = _http_response(405, "<html>captcha</html>", {"x-amzn-waf-action": "captcha"})
        with patch.object(waf.time, "time", return_value=2000.0), \
                patch.object(net.time, "monotonic", return_value=300.0), \
                patch.object(waf, "mint_token") as mint, \
                patch.object(net.session, "get", return_value=captcha) as get:
            with self.assertRaises(net.FetchBlocked):
                openrent.fetch()
            # Follow-up request while host cooldown is active also skips minting.
            with self.assertRaises(net.FetchBlocked):
                openrent.fetch()
            mint.assert_not_called()
            self.assertEqual(get.call_count, 1)
            self.assertEqual(net._hosts["www.openrent.co.uk"].cooldown, 600.0)

    def test_timeout_and_missing_binary_kill_process_group_clean_tmp_and_cooldown(self):
        os.environ["OPENRENT_WAF_BROWSER"] = "1"
        challenge = _http_response(202, "", {"x-amzn-waf-action": "challenge"})
        created_dirs = []
        real_mkdtemp = tempfile.mkdtemp

        def track_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            created_dirs.append(path)
            return path

        proc = Mock(pid=54321, returncode=None)
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="chromium", timeout=3), 0]

        clock = [100.0]

        def fake_monotonic():
            clock[0] += 5.0
            return clock[0]

        with patch.object(net.session, "get", return_value=challenge), \
                patch.object(tempfile, "mkdtemp", side_effect=track_mkdtemp), \
                patch.object(subprocess, "Popen", return_value=proc) as popen, \
                patch.object(os, "killpg") as killpg, \
                patch.object(waf.time, "monotonic", side_effect=fake_monotonic), \
                patch.object(waf.time, "sleep"):
            with self.assertRaises(net.FetchBlocked):
                openrent.fetch()
            popen.assert_called_once()
            cmd = popen.call_args.args[0]
            self.assertIn("--headless=new", cmd)
            self.assertNotIn("--no-sandbox", cmd)
            ua_arg = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--user-agent="))
            self.assertIn("X11; Linux x86_64", ua_arg)
            self.assertNotIn("HeadlessChrome", ua_arg)
            self.assertNotIn("Windows NT", ua_arg)
            sub_env = popen.call_args.kwargs["env"]
            self.assertEqual(sub_env["HOME"], created_dirs[0])
            self.assertEqual(sub_env["XDG_CONFIG_HOME"], created_dirs[0])
            self.assertEqual(sub_env["XDG_CACHE_HOME"], created_dirs[0])
            self.assertNotIn("DISPLAY", sub_env)
            self.assertEqual(killpg.call_args_list, [
                ((54321, signal.SIGTERM),),
                ((54321, signal.SIGKILL),),
            ])
            self.assertFalse(os.path.exists(created_dirs[0]))

            # Within 120s mint cooldown, a second fetch() does not launch Chromium again.
            net._hosts.clear()
            clock[0] = 150.0
            with self.assertRaises(net.FetchBlocked):
                openrent.fetch()
            self.assertEqual(popen.call_count, 1)

        # Reject /usr/bin/chromium wrapper explicitly; missing binary cleans tmp and raises FetchBlocked.
        waf.reset_state()
        net._hosts.clear()
        with patch.object(net.session, "get", return_value=challenge), \
                patch.dict(os.environ, {"OPENRENT_CHROMIUM_BIN": "/usr/bin/chromium"}):
            with self.assertRaisesRegex(net.FetchBlocked, "/usr/bin/chromium"):
                openrent.fetch()
        waf.reset_state()
        net._hosts.clear()
        created_dirs.clear()
        with patch.object(net.session, "get", return_value=challenge), \
                patch.dict(os.environ, {"OPENRENT_CHROMIUM_BIN": os.path.join(self.tmp.name, "missing-chromium")}), \
                patch.object(tempfile, "mkdtemp", side_effect=track_mkdtemp):
            with self.assertRaises(net.FetchBlocked):
                openrent.fetch()
        self.assertTrue(created_dirs)
        self.assertFalse(os.path.exists(created_dirs[0]))

    def test_cdp_websocket_loopback_framing_small_extended_continuation_ping_and_eof_timeout(self):
        long_token = "u" * 36 + ":" + "h" * 60 + ":" + "j" * 310

        def run_server(handler):
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(2)
            port = srv.getsockname()[1]

            def serve():
                try:
                    conn, _ = srv.accept()
                    with conn:
                        buf = bytearray()
                        while b"\r\n\r\n" not in buf:
                            chunk = conn.recv(4096)
                            if not chunk:
                                return
                            buf.extend(chunk)
                        head = buf.decode("latin1")
                        key = next(
                            line.split(":", 1)[1].strip()
                            for line in head.split("\r\n")
                            if line.lower().startswith("sec-websocket-key:")
                        )
                        accept = waf.base64.b64encode(
                            hashlib.sha1((key + "258EA55-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                        ).decode()
                        conn.sendall((
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode("ascii"))
                        handler(conn)
                finally:
                    srv.close()

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            return port, thread

        # 1) <126-byte response frame
        def small_handler(conn):
            opcode, masked, payload = _ws_read_client_frame(conn)
            self.assertEqual((opcode, masked), (0x1, True))
            req = json.loads(payload.decode("utf-8"))
            self.assertEqual(req["method"], "Storage.getCookies")
            body = json.dumps({"id": req["id"], "result": {"cookies": [
                {"name": "aws-waf-token", "value": "short-tok", "domain": ".www.openrent.co.uk"}
            ]}}).encode("utf-8")
            self.assertLess(len(body), 126)
            conn.sendall(_ws_server_frame(0x1, body))

        port, thread = run_server(small_handler)
        res = waf.ws_call(f"ws://127.0.0.1:{port}/devtools/browser/1", "Storage.getCookies")
        thread.join(timeout=2)
        self.assertEqual(res["result"]["cookies"][0]["value"], "short-tok")

        # 2) Ping/Pong + fragmented (>126-byte extended length) response via mint_token()
        pong_received = []

        def extended_fragmented_handler(conn):
            opcode, masked, payload = _ws_read_client_frame(conn)
            self.assertEqual((opcode, masked), (0x1, True))
            req = json.loads(payload.decode("utf-8"))
            conn.sendall(_ws_server_frame(0x9, b"hb"))
            p_op, p_masked, p_payload = _ws_read_client_frame(conn)
            pong_received.append((p_op, p_masked, p_payload))
            body = json.dumps({"id": req["id"], "result": {"cookies": [
                {"name": "other", "value": "ignore", "domain": ".www.openrent.co.uk"},
                {"name": "aws-waf-token", "value": long_token, "domain": ".www.openrent.co.uk"},
            ]}}).encode("utf-8")
            self.assertGreater(len(body), 200)
            # First fragment <126, continuation fragment >126 (126-extended 16-bit length)
            conn.sendall(_ws_server_frame(0x1, body[:20], fin=False))
            conn.sendall(_ws_server_frame(0x0, body[20:], fin=True))

        port, thread = run_server(extended_fragmented_handler)

        def fake_popen(cmd, **kwargs):
            user_dir = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--user-data-dir="))
            Path(user_dir, "DevToolsActivePort").write_text(f"{port}\n/devtools/browser/test\n", encoding="utf-8")
            proc = Mock(pid=65432, returncode=None)
            proc.poll.return_value = None
            proc.wait.return_value = 0
            return proc

        with patch.object(subprocess, "Popen", side_effect=fake_popen), \
                patch.object(os, "killpg"):
            minted = waf.mint_token(timeout=5)
        thread.join(timeout=2)
        self.assertEqual(minted, long_token)
        self.assertEqual(pong_received, [(0xA, True, b"hb")])

        # 3) Truncated frame EOF and deadline timeout
        port, thread = run_server(lambda conn: (_ws_read_client_frame(conn), conn.sendall(b"\x81\x10abc")))
        with self.assertRaises(EOFError):
            waf.ws_call(f"ws://127.0.0.1:{port}/devtools/browser/1", "Storage.getCookies")
        thread.join(timeout=2)

        def stall_handler(conn):
            _ws_read_client_frame(conn)
            threading.Event().wait(0.3)

        port, thread = run_server(stall_handler)
        with self.assertRaises(TimeoutError):
            waf.ws_call(
                f"ws://127.0.0.1:{port}/devtools/browser/1",
                "Storage.getCookies",
                deadline=waf.time.monotonic() + 0.08,
            )
        thread.join(timeout=2)

        # 4) Timeout diagnostics report sanitized page URL/title and cookie names, never cookie values or query secrets.
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        diag_port = srv.getsockname()[1]
        stop_diag = threading.Event()

        def diag_loop():
            try:
                srv.settimeout(0.2)
                while not stop_diag.is_set():
                    try:
                        conn, _ = srv.accept()
                    except OSError:
                        continue
                    with conn:
                        buf = bytearray()
                        while b"\r\n\r\n" not in buf:
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            buf.extend(chunk)
                        if b"\r\n\r\n" not in buf:
                            continue
                        key = next(
                            line.split(":", 1)[1].strip()
                            for line in buf.decode("latin1").split("\r\n")
                            if line.lower().startswith("sec-websocket-key:")
                        )
                        accept = waf.base64.b64encode(
                            hashlib.sha1((key + "258EA55-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                        ).decode()
                        conn.sendall((
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode("ascii"))
                        _, _, payload = _ws_read_client_frame(conn)
                        req = json.loads(payload.decode("utf-8"))
                        if req["method"] == "Storage.getCookies":
                            reply = {"id": req["id"], "result": {"cookies": [
                                {"name": "__RequestVerificationToken", "value": "COOKIE_SECRET_VALUE_999",
                                 "domain": ".www.openrent.co.uk"},
                            ]}}
                        else:
                            reply = {"id": req["id"], "result": {"targetInfos": [
                                {"type": "page",
                                 "url": "https://www.openrent.co.uk/properties-to-rent/oxford-circus?token=QUERY_SECRET_777",
                                 "title": "Properties To Rent in Oxford Circus | OpenRent"},
                            ]}}
                        conn.sendall(_ws_server_frame(0x1, json.dumps(reply).encode("utf-8")))
            finally:
                srv.close()

        diag_thread = threading.Thread(target=diag_loop, daemon=True)
        diag_thread.start()

        def diag_popen(cmd, **kwargs):
            user_dir = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("--user-data-dir="))
            Path(user_dir, "DevToolsActivePort").write_text(f"{diag_port}\n/devtools/browser/diag\n", encoding="utf-8")
            proc = Mock(pid=76543, returncode=None)
            proc.poll.return_value = None
            proc.wait.return_value = 0
            return proc

        try:
            with patch.object(subprocess, "Popen", side_effect=diag_popen), \
                    patch.object(os, "killpg"), \
                    self.assertLogs("pisobot.waf", level="WARNING") as logs:
                with self.assertRaises(net.FetchBlocked) as ctx:
                    waf.mint_token(timeout=0.15)
        finally:
            stop_diag.set()
            diag_thread.join(timeout=2)

        msg = str(ctx.exception)
        logged = "\n".join(logs.output)
        self.assertIn("url=https://www.openrent.co.uk/properties-to-rent/oxford-circus", msg)
        self.assertIn("Properties To Rent in Oxford Circus", msg)
        self.assertIn("cookies=__RequestVerificationToken", logged)
        self.assertNotIn("COOKIE_SECRET_VALUE_999", msg)
        self.assertNotIn("COOKIE_SECRET_VALUE_999", logged)
        self.assertNotIn("QUERY_SECRET_777", msg)
        self.assertNotIn("QUERY_SECRET_777", logged)


if __name__ == "__main__":
    unittest.main()
