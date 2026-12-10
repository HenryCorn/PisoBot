import datetime as dt
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from pisobot import archive, cache, costs, enrich, intelligence, main, ranking, telegram
from pisobot.models import Listing
from pisobot.sources import PRIVATE_RENT, private_rent_costs


class IntelligenceTests(unittest.TestCase):
    def test_red_flag_trap_detection(self):
        self.assertIn("⚠️ Auction / Cash only",
                      intelligence.detect_red_flags("Great opportunity for cash buyers only."))
        self.assertIn("⚠️ Auction / Cash only",
                      intelligence.detect_red_flags("For sale by modern method of auction."))
        self.assertIn("⚠️ Above commercial",
                      intelligence.detect_red_flags("Situated above a takeaway on high street."))
        self.assertIn("⚠️ Needs refurbishment",
                      intelligence.detect_red_flags("In need of full modernisation throughout."))
        self.assertIn("⚠️ Needs refurbishment",
                      intelligence.detect_red_flags("Property has history of subsidence."))
        self.assertIn("⚠️ Escalating ground rent",
                      intelligence.detect_red_flags("Lease with doubling ground rent every 10 years."))
        self.assertIn("⚠️ Electric-only heating",
                      intelligence.detect_red_flags("Heated by night storage heaters; no gas supply."))
        self.assertIn("⚠️ Basement / lower ground",
                      intelligence.detect_red_flags("Cosy lower ground floor conversion."))
        self.assertNotIn("⚠️ Basement / lower ground",
                         intelligence.detect_red_flags("Raised ground floor, not a basement flat."))
        self.assertIn("⚠️ Short-let / sale risk",
                      intelligence.detect_red_flags("6-month tenancy only as property is on the market for sale."))
        self.assertIn("⚠️ No in-flat washer",
                      intelligence.detect_red_flags("Studio flat with communal laundry in building."))
        self.assertEqual(intelligence.detect_red_flags("Stunning modern apartment with balcony."), [])

    def test_semantic_vibe_detection(self):
        vibes1 = intelligence.detect_vibes("Sun-drenched living room with floor-to-ceiling windows.")
        self.assertIn("☀️ Bright & Airy", vibes1)

        vibes2 = intelligence.detect_vibes("Located on a quiet residential cul-de-sac.")
        self.assertIn("🌿 Quiet & Leafy", vibes2)

        vibes3 = intelligence.detect_vibes("High-spec modern kitchen with integrated appliances and quartz worktops.")
        self.assertIn("✨ Modern finish", vibes3)

        vibes4 = intelligence.detect_vibes("Generous double bedrooms and spacious open plan living.")
        self.assertIn("📐 Spacious", vibes4)

        vibes5 = intelligence.detect_vibes("Stunning canal-side location overlooking the dock.")
        self.assertIn("🌊 Waterside / Views", vibes5)

    def test_opportunity_cost_savings_vs_private_rent(self):
        l1 = Listing("stb", "1", "https://example.com/1", "Custom House, London, E16 2LS", 1, "Shared Ownership",
                     monthly_cost=1050)
        # E16 is Newham (1-bed median rent = £1,600)
        # Savings = 1600 - 1050 = 550
        self.assertEqual(intelligence.opportunity_cost_savings(l1), 550)

        # 2-bed in Hackney (E8 median = £2,300)
        l2 = Listing("stb", "2", "https://example.com/2", "Dalston, London, E8 1AA", 2, "Shared Ownership",
                     monthly_cost=1400)
        self.assertEqual(intelligence.opportunity_cost_savings(l2), 900)

        # When monthly cost exceeds median rent, returns None
        l3 = Listing("stb", "3", "https://example.com/3", "Custom House, London, E16 2LS", 1, "Shared Ownership",
                     monthly_cost=1800)
        self.assertIsNone(intelligence.opportunity_cost_savings(l3))

    def test_green_space_proximity(self):
        # Coordinates ~300m from Victoria Park (51.536, -0.038)
        parks = intelligence.nearby_green_spaces(51.538, -0.038)
        self.assertTrue(any("Victoria Park" in p for p in parks))

        # Far away from major parks
        parks_far = intelligence.nearby_green_spaces(51.65, 0.20)
        self.assertEqual(parks_far, [])

    def test_deal_hunter_signals(self):
        l = Listing("stb", "1", "https://example.com/1", "Stratford, E15", 1, "Shared Ownership", monthly_cost=1000)
        now = dt.datetime(2026, 10, 15, 12, 0)

        # Sitting for 60 days
        seen_60d = {"first": "2026-08-15T06:30", "cost": 1000}
        self.assertIn("Negotiation potential", intelligence.deal_hunter_signals(l, seen_60d, now=now))

        # Recent price cut
        seen_cut = {"first": "2026-10-10T06:30", "cost": 1080}
        self.assertIn("Price cut (-£80/mo)", intelligence.deal_hunter_signals(l, seen_cut, now=now))

        # Brand new listing without drop
        seen_new = {"first": "2026-10-14T06:30", "cost": 1000}
        self.assertIsNone(intelligence.deal_hunter_signals(l, seen_new, now=now))

        # Day-1 portal-reduced rental & 21+ day portal staleness
        reduced = Listing("rm", "2", "https://example.com/2", "Hackney, E8", 1, PRIVATE_RENT,
                          tenure="rent", rent=1550, update_reason="reduced")
        self.assertEqual(intelligence.deal_hunter_signals(reduced, None, now=now), "🏷️ Reduced on portal")

        stale_portal = Listing("rm", "3", "https://example.com/3", "Balham, SW12", 1, PRIVATE_RENT,
                               tenure="rent", rent=1550, first_listed="2026-09-20")
        self.assertEqual(intelligence.deal_hunter_signals(stale_portal, None, now=now),
                         "⏳ 25d on market (Negotiation potential)")

    def test_private_rent_savings_and_hyperlocal_archive_comps(self):
        # Private rental compares advertised rent (not all-in with bills) against local median rent
        hackney = private_rent_costs(Listing(
            "rm", "10", "https://example.com/10", "Dalston, London, E8 1AA", 1, PRIVATE_RENT,
            tenure="rent", rent=1550, lat=51.546, lng=-0.075,
        ))
        costs.compute(hackney)
        self.assertGreater(hackney.monthly_cost, 1800)   # all-in exceeds E8 rent median, rent itself is £250 below
        self.assertEqual(intelligence.opportunity_cost_savings(hackney), 250)

        # Newly mapped outer/south-west districts resolve their real borough benchmark (SW12 -> Wandsworth £1,800)
        balham = private_rent_costs(Listing(
            "rm", "11", "https://example.com/11", "Bedford Hill, London, SW12 9HD", 1, PRIVATE_RENT,
            tenure="rent", rent=1520,
        ))
        costs.compute(balham)
        self.assertEqual(intelligence.opportunity_cost_savings(balham), 280)

        # With >=6 active same-bedroom archive adverts within 1.2km, hyper-local street median wins
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"STORAGE": "local", "PISOBOT_STATE_DIR": tmp}):
            comps = [
                Listing("rm", f"c{i}", f"https://example.com/c{i}", "Shoreditch E8", 1, PRIVATE_RENT,
                        tenure="rent", rent=r, lat=51.546 + i * 0.0005, lng=-0.075)
                for i, r in enumerate((1950, 2000, 2020, 2080, 2100, 2150))
            ]
            # Distant cheap flat and 2-bed flat must be excluded from 1-bed 1.2km comps
            comps.append(Listing("rm", "far", "https://example.com/far", "Barking IG11", 1, PRIVATE_RENT,
                                 tenure="rent", rent=1100, lat=51.54, lng=0.08))
            comps.append(Listing("rm", "2b", "https://example.com/2b", "Shoreditch E8", 2, PRIVATE_RENT,
                                 tenure="rent", rent=2900, lat=51.546, lng=-0.075))
            archive.upsert(comps, "sweep", at="2026-10-10T10:00:00Z")
            # Hyper-local median of (1950, 2000, 2020, 2080, 2100, 2150) is 2050 -> 2050 - 1550 = 500
            self.assertEqual(intelligence.opportunity_cost_savings(hackney), 500)

            # Deep-sweep cross-cap price drop in archive observations surfaces on first match sighting
            dropped = Listing("rm", "drop1", "https://example.com/d1", "Hackney E8", 1, PRIVATE_RENT,
                              tenure="rent", rent=1695, lat=51.546, lng=-0.075)
            archive.upsert([dropped], "sweep", at="2026-10-01T10:00:00Z")
            dropped.rent = 1595
            archive.upsert([dropped], "head", at="2026-10-15T10:00:00Z")
            self.assertEqual(intelligence.deal_hunter_signals(dropped, None), "🏷️ Price cut (-£100/mo)")

            # Rent increase after an earlier dip must NOT be mislabelled as a price cut
            risen = Listing("rm", "rise1", "https://example.com/r1", "Hackney E8", 1, PRIVATE_RENT,
                            tenure="rent", rent=1650, lat=51.546, lng=-0.075)
            archive.upsert([risen], "sweep", at="2026-10-01T10:00:00Z")
            risen.rent = 1500
            archive.upsert([risen], "sweep", at="2026-10-05T10:00:00Z")
            risen.rent = 1580
            archive.upsert([risen], "head", at="2026-10-15T10:00:00Z")
            self.assertIsNone(intelligence.deal_hunter_signals(risen, None))

    def test_rental_sqm_red_flags_and_commute_fare_ranking(self):
        # Rental £/m² + red flags appear cleanly on Telegram cards
        l = private_rent_costs(Listing(
            "orent", "50", "https://example.com/50", "Mare Street, London E8", 1, PRIVATE_RENT,
            tenure="rent", rent=1500, floor_area_m2=50, travel_minutes=22, walk_minutes=6,
            station="London Fields", route="Overground", crime_score=35, crime_percentile=25,
            description="Lower ground floor flat with night storage heaters.",
        ))
        costs.compute(l)
        l.red_flags = intelligence.detect_red_flags(l.description)
        l.commute_cost_monthly = 116
        card_txt = telegram.format_listing(l)
        self.assertIn("50 m² · £30/m²", card_txt)
        self.assertIn("~£116/mo fare", card_txt)
        self.assertIn("⚠️ Electric-only heating", card_txt)
        self.assertIn("⚠️ Basement / lower ground", card_txt)

        # TfL journey extracts peak fare, Hopper bus fare, and £0 walk fare
        payload = {"journeys": [
            {"duration": 24, "fare": {"totalCost": 290}, "legs": [
                {"mode": {"id": "walking"}, "duration": 5},
                {"mode": {"id": "tube"}, "duration": 19, "routeOptions": [{"name": "Victoria"}],
                 "departurePoint": {"commonName": "Highbury & Islington Underground Station"}},
            ]},
        ]}
        bus_payload = {"journeys": [
            {"duration": 28, "legs": [
                {"mode": {"id": "walking"}, "duration": 3},
                {"mode": {"id": "bus"}, "duration": 25, "routeOptions": [{"name": "38"}],
                 "departurePoint": {"commonName": "Dalston Junction"}},
            ]},
        ]}
        walk_payload = {"journeys": [
            {"duration": 20, "legs": [{"mode": {"id": "walking"}, "duration": 20}]},
        ]}
        with patch.object(cache, "_data", {}):
            with patch.object(enrich.net, "get", return_value=Mock(json=Mock(return_value=payload))):
                j_tube = enrich.journey(51.54, -0.10)
            with patch.object(enrich.net, "get", return_value=Mock(json=Mock(return_value=bus_payload))):
                j_bus = enrich.journey(51.55, -0.07)
            with patch.object(enrich.net, "get", return_value=Mock(json=Mock(return_value=walk_payload))):
                j_walk = enrich.journey(51.52, -0.14)
        self.assertEqual(enrich.monthly_commute_cost(j_tube["fare_pence"]), 116)
        self.assertEqual(enrich.monthly_commute_cost(j_bus["fare_pence"]), 70)
        self.assertEqual(enrich.monthly_commute_cost(j_walk["fare_pence"]), 0)

        # At identical rent, travel time, and crime, a £70/mo bus commute outranks a £240/mo rail commute
        bus_flat = private_rent_costs(Listing(
            "rm", "b", "u", "E8", 1, PRIVATE_RENT, tenure="rent", rent=1550,
            travel_minutes=25, walk_minutes=5, crime_score=40, commute_cost_monthly=70,
        ))
        rail_flat = private_rent_costs(Listing(
            "rm", "r", "u", "E8", 1, PRIVATE_RENT, tenure="rent", rent=1550,
            travel_minutes=25, walk_minutes=5, crime_score=40, commute_cost_monthly=240,
        ))
        costs.compute(bus_flat)
        costs.compute(rail_flat)
        self.assertLess(ranking.score(bus_flat), ranking.score(rail_flat))


if __name__ == "__main__":
    unittest.main()
