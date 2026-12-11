import io
import unittest
from unittest.mock import Mock, patch

import requests

from pisobot import cache, net
from pisobot.sources import dexters


def card_html(prop_id="282751", street="Staplefield Close", area="Streatham Hill, SW2",
              postcode="SW2 4AE", price=1550, beds="1 Bedroom", status_html="",
              summary="Finished to a high standard with a private balcony."):
    return f"""<li class="result item to-let infinite-item" data-property-id="{prop_id}">
      <div class="result-image">
        <a href="/property-for-rent/flat-to-rent-in-london/{prop_id}">
          <img alt="Properties to let in {street} - {postcode} view1"
               src="https://example.rackcdn.com/property_image.378cm276.v1/{prop_id}_1.jpg" />
        </a>
      </div>
      <div class="result-content">
        <h2><a href="/property-for-rent/flat-to-rent-in-london/{prop_id}">{street}<span class="address-area-post">{area}</span></a></h2>
        <span class="price">&pound;358 Pw / <span class="price-qualifier" data-price="{price}">&pound;{price:,}</span> Pcm {status_html}</span>
        <ul class="list-info"><li class="Bedroom">{beds}</li><li class="Bathroom">1 Bathroom</li></ul>
        <div class="result-entry"><p>{summary}</p></div>
      </div>
    </li>"""


def search_page(cards_str="", next_page=None):
    nav = f'<a href="/property-lettings/flats/page-{next_page}">Next</a>' if next_page else ""
    return f"<html><head><title>Dexters Flats to Rent</title></head><body><ul>{cards_str}</ul>{nav}</body></html>"


def detail_page(prop_id="282751", price="1,550", body="Spacious first floor flat. Floor area: 48 sq m.",
                let=False):
    let_banner = "<p>We've successfully let this property</p>" if let else ""
    return f"""<html><body>
      <h1>/{prop_id}</h1>
      <span>&pound;{price} Pcm</span>
      {let_banner}
      <script>var mapPos = {{ lat: 51.4951, lng: -0.1122 }};</script>
      <div class="section-body"><p>{body}</p></div>
      <img src="https://example.rackcdn.com/property_image.858cm626.v1/{prop_id}_hd.jpg" />
      <img src="https://example.rackcdn.com/floorplan/{prop_id}_fp.jpg" />
      <a href="tel:02075909590">Call office</a>
    </body></html>"""


class DextersTests(unittest.TestCase):
    def setUp(self):
        cache._data = {}

    def test_search_extracts_full_postcode_bulk_geocodes_and_skips_let_or_far_cards(self):
        cards = "".join([
            card_html("282751", street="Kennington Road", area="Kennington, SE11", postcode="SE11 6SP", price=1550),
            card_html("282752", status_html='<span class="text-pink">Let</span>'),
            card_html("282753", price=1900),
            card_html("282754", postcode="CR0 1AA", area="Croydon, CR0", price=1400),
        ])
        post_resp = Mock(status_code=200)
        post_resp.json.return_value = {"result": [
            {"query": "SE11 6SP", "result": {"latitude": 51.492, "longitude": -0.111}},
            {"query": "CR0 1AA", "result": {"latitude": 51.372, "longitude": -0.098}},
        ]}
        with patch.object(net, "page", return_value=search_page(cards)), \
                patch.object(net.session, "post", return_value=post_resp) as bulk_post:
            homes = dexters.search()
        self.assertEqual([h.id for h in homes], ["282751"])
        bulk_post.assert_called_once()
        home = homes[0]
        self.assertEqual((home.key, home.rent, home.postcode_full, home.agent),
                         ("dx:282751", 1550.0, "SE11 6SP", "Dexters"))
        self.assertIn("🌿 Balcony", home.feature_tags)

    def test_unexpected_html_fails_loudly_while_empty_dexters_page_succeeds(self):
        with patch.object(net, "page", return_value="<html>Just a moment...</html>"):
            with self.assertRaises(ValueError):
                dexters.search()
        with patch.object(net, "page", return_value=search_page("")):
            self.assertEqual(dexters.search(), [])

    def test_refine_updates_exact_coords_floorplan_phone_and_rejects_already_let(self):
        cache.put("postcode", "SE11 6SP", [51.49, -0.11])
        with patch.object(net, "page", return_value=search_page(
                card_html("282751", street="Kennington Road", area="Kennington, SE11", postcode="SE11 6SP"))):
            home = dexters.search()[0]
        with patch.object(net, "page", return_value=detail_page("282751")) as page:
            self.assertTrue(dexters.refine(home))
            again = dexters._parse_card("282751", card_html("282751"))
            second = home
            self.assertTrue(dexters.refine(second))
        self.assertEqual(page.call_count, 1)
        self.assertEqual((home.lat, home.lng, home.floor_area_m2, home.agent_phone),
                         (51.4951, -0.1122, 48.0, "02075909590"))
        self.assertIn("floorplan", home.floorplan)

        cache._data = {}
        cache.put("postcode", "SE11 6SP", [51.49, -0.11])
        with patch.object(net, "page", return_value=search_page(
                card_html("282799", street="Kennington Road", area="Kennington, SE11", postcode="SE11 6SP"))):
            gone = dexters.search()[0]
        with patch.object(net, "page", return_value=detail_page("282799", let=True)), \
                patch("sys.stderr", new_callable=io.StringIO):
            self.assertFalse(dexters.refine(gone))
            self.assertFalse(gone.detail_unavailable)
