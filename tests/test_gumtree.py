import datetime as dt
import io
import json
import unittest
from urllib.parse import quote
from unittest.mock import patch

import requests

from pisobot import cache, config, net, renter
from pisobot.sources import gumtree


def client_html(payload):
    return f'<html><script>window.clientData = "{quote(json.dumps(payload))}";</script></html>'


def gumtree_ad(ad_id="1800001", **kwargs):
    recent_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000) - 1800 * 1000
    base = {
        "id": ad_id,
        "status": "LIVE",
        "title": "Bright 1 Bedroom Flat in Clerkenwell",
        "shortDescription": "Self-contained 1 bed flat with wooden floors and separate kitchen.",
        "price": "£1,450.00pm",
        "priceFrequency": "Monthly",
        "latitude": 51.5246,
        "longitude": -0.1058,
        "adPostCode": "EC1R0AT",
        "displayLocation": "Clerkenwell, London",
        "path": f"/p/property-to-rent/clerkenwell-flat/{ad_id}",
        "imageUrl": "https://img.gumtree.com/img1.jpg",
        "additionalImageUrls": ["https://img.gumtree.com/img2.jpg"],
        "date": recent_ms,
        "attributes": [
            {"key": "property_type", "value": "Flat"},
            {"key": "property_number_beds", "value": "1"},
            {"key": "seller_type", "value": "Private"},
            {"key": "available_date", "value": "15 Nov 2026"},
        ],
    }
    base.update(kwargs)
    return base


def search_html(ads=None, total=1):
    ads = [gumtree_ad()] if ads is None else ads
    return client_html({"resultsPage": {"searchAds": ads, "searchResultAbundance": total}})


def detail_html(ad_id="1800001", **kwargs):
    ad = {
        "id": ad_id,
        "status": "LIVE",
        "price": "£1,450.00pm",
        "priceFrequency": "Monthly",
        "description": [
            "Spacious top-floor flat in a quiet period conversion.",
            "Total floor area: 46 sq m. Council Tax Band C.",
        ],
        "images": ["https://img.gumtree.com/full1.jpg", "https://img.gumtree.com/full2.jpg"],
        "allAttributes": [
            {"key": "deposit", "value": "£1,600"},
            {"key": "furnished", "value": "Furnished"},
            {"key": "available_date", "value": "15 Nov 2026"},
        ],
    }
    ad.update(kwargs)
    return client_html({"adDetails": ad})


class GumtreeTests(unittest.TestCase):
    def setUp(self):
        cache._data = {}

    def test_search_parses_private_landlord_pm_and_pw_prices_and_filters_boosted_or_shared(self):
        ads = [
            gumtree_ad("1800001"),
            gumtree_ad("1800002", price="£320.00pw", priceFrequency="Weekly"),
            gumtree_ad("1800003", price="£2,400.00pm"),  # boosted featured ad above budget
            gumtree_ad("1800004", title="Double room in shared flat", shortDescription="Sharing kitchen"),
            gumtree_ad("1800005", shortDescription="Short let available per night"),
            gumtree_ad("1800006", attributes=[{"key": "property_type", "value": "Flat"},
                                              {"key": "property_number_beds", "value": "Studio"}]),
        ]
        with patch.object(net, "page", return_value=search_html(ads, total=6)):
            homes = gumtree.search()
        self.assertEqual([h.id for h in homes], ["1800001", "1800002"])
        first, second = homes
        self.assertEqual((first.rent, first.postcode_full, first.outcode), (1450.0, "EC1R 0AT", "EC1R"))
        self.assertEqual(first.agent, "Private landlord (Gumtree)")
        self.assertEqual(first.available, "2026-11-15")
        self.assertEqual(renter.tier(first, "123"), "top")
        self.assertAlmostEqual(second.rent, round(320 * 52 / 12, 2))

    def test_missing_client_data_fails_loudly_while_zero_ads_succeed(self):
        with patch.object(net, "page", return_value="<html>captcha</html>"):
            with self.assertRaises(ValueError):
                gumtree.search()
        with patch.object(net, "page", return_value=search_html([], total=0)):
            self.assertEqual(gumtree.search(), [])

    def test_refine_joins_multiline_description_extracts_deposit_and_rejects_disguised_rooms(self):
        home = gumtree._listing(gumtree_ad("1800001"))
        with patch.object(net, "page", return_value=detail_html("1800001")) as page:
            self.assertTrue(gumtree.refine(home))
            again = gumtree._listing(gumtree_ad("1800001"))
            self.assertTrue(gumtree.refine(again))
        self.assertEqual(page.call_count, 1)
        self.assertEqual((home.min_deposit, home.furnishing, home.floor_area_m2), (1600.0, "furnished", 46.0))
        self.assertEqual(home.image, "https://img.gumtree.com/full1.jpg")

        disguised = gumtree._listing(gumtree_ad("1800009"))
        with patch.object(net, "page", return_value=detail_html(
                "1800009", description=["Lovely room to rent in a friendly house share."])):
            self.assertFalse(gumtree.refine(disguised))

    def test_filters_recycled_bait_ids_implausible_central_scam_rents_slash_studios_and_room_typos(self):
        ads = [
            gumtree_ad("1404135321", price="£1,200.00pm", adPostCode="SW1V2AA"),  # recycled pre-2025 10-digit bait ID
            gumtree_ad("1805997372", price="£1,000.00pm", adPostCode="SW1W8DF",
                       displayLocation="London", latitude=51.493, longitude=-0.149),  # Westminster 1b <58% median scam
            gumtree_ad("1805997373", title="One Bedroom/Studio To Rent Gloucester Place",
                       shortDescription="Bright self-contained flat"),  # slash studio title
            gumtree_ad("1805997374", title="MEDIUM SIZE BEDROM WITH OWN KITCHEN",
                       shortDescription="Medium size bedroom to let in split level property"),  # disguised room typo
            gumtree_ad("1805511371", title="1 Bedroom Flat, Holloway Road, Islington N7 (Ref 483)",
                       price="£1,350.00pm", adPostCode="N76NJ", displayLocation="London",
                       latitude=51.556, longitude=-0.116),  # legitimate flat with bare 'London' displayLocation
        ]
        with patch.object(net, "page", return_value=search_html(ads, total=5)):
            homes = gumtree.search()
        self.assertEqual([h.id for h in homes], ["1805511371"])
        self.assertEqual(homes[0].address, "1 Bedroom Flat, Holloway Road, Islington, N7 6NJ")

