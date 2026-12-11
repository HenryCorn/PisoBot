import io
import json
import unittest
from unittest.mock import patch

import requests

from pisobot import cache, config, net, renter
from pisobot.sources import foxtons


def search_html(rows=None, total=None):
    rows = [foxtons_item()] if rows is None else rows
    payload = {"props": {"pageProps": {"pageData": {"data": {
        "total": len(rows) if total is None else total,
        "data": rows,
    }}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'


def foxtons_item(ref="chpk1234567", **kwargs):
    base = {
        "instructionId": 10001,
        "propertyReference": ref,
        "instructionType": "letting",
        "canWebAdvertise": True,
        "isUnderOffer": False,
        "isRecentLet": False,
        "isRecentSold": False,
        "isSneakPeek": False,
        "isReduced": False,
        "hasRecentPriceReduction": False,
        "type": "Flat",
        "typeGroup": "Flat",
        "searchPropertyType": "flats",
        "bedrooms": 1,
        "bathrooms": 1,
        "pricePcm": 1500,
        "priceFrom": 346,
        "streetName": "Maple Street",
        "locationName": "Fitzrovia",
        "postcodeShort": "W1T",
        "officeName": "Marylebone",
        "hasBalcony": True,
        "hasGarden": False,
        "hasPatio": False,
        "hasRoofTerrace": False,
        "location": {"lat": 51.5225, "lon": -0.1385},
        "propertyBlob": {
            "floorArea": 485,
            "assetInfo": {"assets": {"photos": [
                {"src": "https://web-prod-page-assets.foxtons.co.uk/img1.jpg"},
                {"src": "https://web-prod-page-assets.foxtons.co.uk/img2.jpg"},
            ]}},
        },
    }
    base.update(kwargs)
    return base


def detail_html(ref="chpk1234567", **kwargs):
    detail = {
        "propertyReference": ref,
        "canWebAdvertise": True,
        "isUnderOffer": False,
        "isRecentLet": False,
        "pricePcm": 1500,
        "councilBand": "C",
        "floorArea": 500,
        "officePhone": "020 7973 2020",
        "bulletPoints": ["Bright top floor flat", "Private balcony"],
        "description": "Well-proportioned one bedroom apartment close to Goodge Street.",
        "propertyBlob": {
            "floorArea": 500,
            "assetInfo": {"assets": {
                "floorplan": {"src": "https://web-prod-page-assets.foxtons.co.uk/fp.gif"},
                "photos": [{"src": "https://web-prod-page-assets.foxtons.co.uk/full1.jpg"}],
            }},
        },
    }
    detail.update(kwargs)
    payload = {"props": {"pageProps": {"propertyDetail": detail}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'


class FoxtonsTests(unittest.TestCase):
    def setUp(self):
        cache._data = {}

    def test_search_parses_cards_sneak_peek_area_and_filters_unavailable_or_out_of_range(self):
        rows = [
            foxtons_item("fx001", isSneakPeek=True),
            foxtons_item("fx002", isUnderOffer=True),
            foxtons_item("fx003", isRecentLet=True),
            foxtons_item("fx004", pricePcm=2100),
            foxtons_item("fx005", bedrooms=0),
            foxtons_item("fx006", type="Parking", searchPropertyType="parking"),
            foxtons_item("fx007", location={"lat": 51.9, "lon": -0.14}),
        ]
        with patch.object(net, "page", return_value=search_html(rows, total=7)) as page:
            homes = foxtons.search()
        self.assertEqual([h.id for h in homes], ["fx001"])
        self.assertEqual(page.call_count, 1)
        home = homes[0]
        self.assertEqual((home.key, home.rent, home.bedrooms, home.outcode), ("fx:fx001", 1500.0, 1, "W1T"))
        self.assertAlmostEqual(home.floor_area_m2, 45.06, places=1)
        self.assertEqual(home.agent, "Foxtons (Marylebone)")
        self.assertEqual(home.update_reason, "added")
        self.assertIn("Sneak Peek", home.description)
        self.assertIn("🌿 Balcony", home.feature_tags)

    def test_missing_next_data_fails_loudly_while_empty_results_succeed(self):
        with patch.object(net, "page", return_value="<html>blocked</html>"):
            with self.assertRaises(ValueError):
                foxtons.search()
        with patch.object(net, "page", return_value=search_html([], total=0)):
            self.assertEqual(foxtons.search(), [])

    def test_refine_enriches_council_tax_floorplan_phone_and_rejects_rooms_or_under_offer(self):
        home = foxtons._listing(foxtons_item("fx001"))
        with patch.object(net, "page", return_value=detail_html("fx001")) as page:
            self.assertTrue(foxtons.refine(home))
            second = foxtons._listing(foxtons_item("fx001"))
            self.assertTrue(foxtons.refine(second))
        self.assertEqual(page.call_count, 1)
        self.assertEqual(home.council_tax_band, "C")
        self.assertEqual(home.floorplan, "https://web-prod-page-assets.foxtons.co.uk/fp.gif")
        self.assertEqual(home.agent_phone, "020 7973 2020")
        self.assertAlmostEqual(home.floor_area_m2, 46.45, places=1)

        room = foxtons._listing(foxtons_item("fx009"))
        with patch.object(net, "page", return_value=detail_html("fx009", description="Double room in a shared house")):
            self.assertFalse(foxtons.refine(room))

        gone = foxtons._listing(foxtons_item("fx010"))
        with patch.object(net, "page", return_value=detail_html("fx010", isUnderOffer=True)), \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertFalse(foxtons.refine(gone))
            self.assertFalse(gone.detail_unavailable)

        sneak = foxtons._listing(foxtons_item("fx011", isSneakPeek=True))
        with patch.object(net, "page", return_value=detail_html("fx011", shortDescription=None, bulletPoints=[None])):
            self.assertTrue(foxtons.refine(sneak))
        self.assertIn("Sneak Peek", sneak.description)

        transient = foxtons._listing(foxtons_item("fx012"))
        with patch.object(net, "page", side_effect=requests.ConnectionError("net down")), \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertFalse(foxtons.refine(transient))
            self.assertTrue(transient.detail_unavailable)

    def test_new_providers_are_registered_for_watch_metrics_and_cards(self):
        from pisobot import main, metrics, renter
        for code in ("fx", "gt", "dx"):
            self.assertIn(code, main.SOURCES)
            self.assertIn(code, main.LOCAL_RENTAL_SOURCES)
            self.assertIn(code, metrics._SOURCES)
            self.assertIn(code, renter.PORTALS)
