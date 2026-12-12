"""OpenRent's public search (plain HTTP by default; optional OPENRENT_WAF_BROWSER=1 token minter).

Schema verified against /properties-to-rent/london and /properties-to-rent/oxford-circus:
the HTML embeds parallel numeric arrays for ALL results, not just its 20 cards.
Price/bed filters are client-side. We apply them locally, sort dateFirstListedMs
newest first, then GET /search/propertiesbyid?ids=... in the site's 20-ID batches.
The anonymous site's first-24-hour Early-Bird listings are included by default
(set OPENRENT_RESPECT_LOCK=1 to restore the 24-hour delay), with first_listed_at
populated from dateFirstListedMs so fresh flats trigger immediate top-tier alerts.
RENT_MAX_PAGES bounds metadata batches, not the initial index request; truncation
is reported, never represented as a complete inventory. Details are read only
by refine(), after the caller's cheap filters, and cached for a day unless the
search card's rent or bills change. Partial card batches get one targeted retry
for omitted IDs. An inconsistent index/card snapshot is refreshed once;
malformed or persistently inconsistent responses still fail.
"""
import datetime as dt
import json
import math
import os
import re
import sys
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from requests import RequestException

from .. import cache, config, net, rental_text, waf
from ..models import Listing
from . import (PRIVATE_RENT, apply_rent_details, cached_search, detail_fields, min_bedrooms,
               money, private_rent_costs, studios_wanted, text)

BASE = "https://www.openrent.co.uk"
PAGE_SIZE = 20
ARRAYS = ("PROPERTYIDS", "PROPERTYLISTLATITUDES", "PROPERTYLISTLONGITUDES", "prices",
          "bedrooms", "isshared", "isstudio", "nonStudents", "islivelistBool",
          "dateFirstListedMs", "propertyTypes", "bills")


class _MetadataMismatch(ValueError):
    pass


def _array(html, name):
    match = re.search(r"\bvar\s+" + name + r"\s*=\s*(\[.*?\])\s*;", html, re.S)
    if not match:
        raise ValueError(f"OpenRent search missing {name} (blocked or layout changed)")
    try:
        values = json.loads(re.sub(r",\s*]", "]", match[1]))
    except ValueError as ex:
        raise ValueError(f"OpenRent invalid {name}") from ex
    if not all(type(v) in (int, float) and math.isfinite(v) for v in values):
        raise ValueError(f"OpenRent invalid numeric array {name}")
    return values


def _km(lat, lng, target_lat, target_lng):
    a = (math.sin(math.radians(lat - target_lat) / 2) ** 2
         + math.cos(math.radians(lat)) * math.cos(math.radians(target_lat))
         * math.sin(math.radians(lng - target_lng) / 2) ** 2)
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1, a)))


def _index(html):
    count = re.search(r"\bvar\s+NUMBEROFPROPERTIES\s*=\s*(\d+)\s*;", html)
    if not count:
        raise ValueError("OpenRent search has no result count (blocked or layout changed)")
    arrays = {name: _array(html, name) for name in ARRAYS}
    if any(len(values) != int(count[1]) for values in arrays.values()):
        raise ValueError("OpenRent search has incomplete property arrays")
    centre = {}
    for name in ("SEARCHLAT", "SEARCHLNG", "SEARCHRADIUS"):
        values = re.findall(r"\b" + name + r"\s*=\s*(-?\d+(?:\.\d+)?)\s*;", html)
        if not values:
            raise ValueError(f"OpenRent search missing {name}")
        centre[name] = float(values[-1])
    if (_km(centre["SEARCHLAT"], centre["SEARCHLNG"], config.TARGET_LAT, config.TARGET_LNG)
            + config.RENT_SEARCH_MILES * 1.609344 > centre["SEARCHRADIUS"] + 0.001):
        raise ValueError("OpenRent returned a search area that does not cover the requested radius")
    # These are literal assignments in the site's public anonymous bootstrap.
    # Take the most restrictive window instead of evaluating its JavaScript.
    windows = re.findall(r"\blockedForHours\s*=\s*(\d+)\s*;", html)
    if not windows:
        raise ValueError("OpenRent search missing exclusive-access window")
    locked_hours = max(map(int, windows))
    respect_lock = os.environ.get("OPENRENT_RESPECT_LOCK") == "1"
    out, seen = [], set()
    now_ms = time.time() * 1000
    for i, identifier in enumerate(arrays["PROPERTYIDS"]):
        row = {name: values[i] for name, values in arrays.items()}
        if identifier <= 0 or int(identifier) != identifier:
            raise ValueError("OpenRent invalid property ID")
        row["PROPERTYIDS"] = int(identifier)
        if not -90 <= row["PROPERTYLISTLATITUDES"] <= 90 or not -180 <= row["PROPERTYLISTLONGITUDES"] <= 180:
            raise ValueError("OpenRent invalid coordinates")
        if any(row[key] not in (0, 1) for key in ("isshared", "isstudio", "nonStudents", "islivelistBool", "bills")):
            raise ValueError("OpenRent invalid property flags")
        age_ms = now_ms - row["dateFirstListedMs"]
        if (identifier in seen or not row["islivelistBool"] or row["isshared"] or (row["isstudio"] and not studios_wanted())
                or not row["nonStudents"] or row["propertyTypes"] == 3
                or row["bedrooms"] < min_bedrooms()
                or not config.RENT_MIN <= row["prices"] <= config.MAX_RENT
                or age_ms < -3600000
                or (respect_lock and age_ms < locked_hours * 3600000)
                or _km(row["PROPERTYLISTLATITUDES"], row["PROPERTYLISTLONGITUDES"],
                       config.TARGET_LAT, config.TARGET_LNG) > config.RENT_SEARCH_MILES * 1.609344):
            continue
        row["early_bird"] = bool(locked_hours and age_ms < locked_hours * 3600000)
        seen.add(identifier)
        out.append(row)
    return sorted(out, key=lambda row: row["dateFirstListedMs"], reverse=True)


def _photo(url):
    if not isinstance(url, str) or not url:
        return None
    url = urljoin(BASE, url)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.hostname != "imagescdn.openrent.co.uk":
        return None
    return "https://" + parts.netloc + parts.path


def _listed_times(ms):
    if type(ms) not in (int, float) or not math.isfinite(ms) or ms <= 0:
        return None, None
    try:
        when = dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None, None
    return when.astimezone(ZoneInfo("Europe/London")).date().isoformat(), when.isoformat(timespec="seconds")


def _listing(card, row):
    title = card.get("title")
    rent = card.get("rentPerMonth")
    if (not isinstance(title, str) or not title.strip()
            or type(rent) not in (int, float) or not math.isfinite(rent) or rent <= 0
            or not isinstance(card.get("description"), str)
            or not isinstance(card.get("letAgreed"), bool)
            or not isinstance(card.get("isMultiRoom"), bool)):
        raise ValueError("OpenRent card missing required listing data")
    beds = re.match(r"(\d+)\s+Bed\b", title, re.I)
    description = text(f"{title}. {card['description']}")
    if (card["letAgreed"] or card["isMultiRoom"]
            or rental_text.classify(description, rental_text.exclude_keywords())[0]
            or not config.RENT_MIN <= rent <= config.MAX_RENT):
        return None
    studio = bool(row.get("isstudio"))
    if not beds and not studio:
        raise ValueError("OpenRent card has no bedroom count")
    bedrooms = int(beds[1]) if beds else 0       # a studio card may carry no "N Bed"
    if bedrooms < min_bedrooms():
        return None
    photos = [card.get("imageUrl")] + (card.get("featuredPhotoUrls") or [])
    images = list(dict.fromkeys(url for value in photos if (url := _photo(value))))
    if row["bills"]:
        description += " Bills included."
    first_listed, first_listed_at = _listed_times(row.get("dateFirstListedMs"))
    early_bird = bool(row.get("early_bird"))
    if early_bird:
        description += " Early-Bird (<24h on OpenRent)."
    listing = Listing(
        source="orent", id=str(card["id"]), url=f"{BASE}/{card['id']}",
        address=title.split(",", 1)[-1].strip(), bedrooms=bedrooms, studio=studio,
        scheme=PRIVATE_RENT, tenure="rent", rent=float(rent),
        lat=row["PROPERTYLISTLATITUDES"], lng=row["PROPERTYLISTLONGITUDES"],
        image=images[0] if images else None, images=images, description=description,
        first_listed=first_listed, first_listed_at=first_listed_at,
        update_reason="added" if early_bird else None,
        update_date=first_listed if early_bird else None,
    )
    return private_rent_costs(listing)


def _early_bird_listing(row):
    """Fallback index-only listing when /search/propertiesbyid omits a <24h Early-Bird ID."""
    studio = bool(row.get("isstudio"))
    bedrooms = int(row["bedrooms"])
    if bedrooms < min_bedrooms() or not config.RENT_MIN <= row["prices"] <= config.MAX_RENT:
        return None
    identifier = str(row["PROPERTYIDS"])
    first_listed, first_listed_at = _listed_times(row.get("dateFirstListedMs"))
    kind = "Studio Flat" if studio else f"{bedrooms} Bed Flat"
    description = f"{kind}. Early-Bird (<24h on OpenRent)."
    if row["bills"]:
        description += " Bills included."
    listing = Listing(
        source="orent", id=identifier, url=f"{BASE}/{identifier}",
        address=f"OpenRent #{identifier}", bedrooms=bedrooms, studio=studio,
        scheme=PRIVATE_RENT, tenure="rent", rent=float(row["prices"]),
        lat=row["PROPERTYLISTLATITUDES"], lng=row["PROPERTYLISTLONGITUDES"],
        image=None, images=[], description=description,
        first_listed=first_listed, first_listed_at=first_listed_at,
        update_reason="added", update_date=first_listed,
    )
    return private_rent_costs(listing)


def _cards(identifiers):
    cards = json.loads(waf.page(f"{BASE}/search/propertiesbyid",
                                params=[("ids", identifier) for identifier in identifiers]))
    if not isinstance(cards, list) or not all(isinstance(card, dict) for card in cards):
        raise ValueError("OpenRent card endpoint returned an invalid response")
    return cards


def _search_snapshot(allow_stale_omissions=False):
    if config.RENT_MAX_PAGES < 1:
        raise ValueError("RENT_MAX_PAGES must be positive")
    params = {"term": "Oxford Circus", "latn": config.TARGET_LAT, "lngn": config.TARGET_LNG,
              "area": math.ceil(config.RENT_SEARCH_MILES * 1.609344), "searchType": "km",
              "prices_max": int(config.MAX_RENT), "bedrooms_min": min_bedrooms()}
    html = waf.page(f"{BASE}/properties-to-rent/oxford-circus", params=params)
    rows = _index(html)
    limit = config.RENT_MAX_PAGES * PAGE_SIZE
    if len(rows) > limit:
        print(f"OpenRent search truncated: newest {limit} of {len(rows)} eligible properties; "
              "inventory is incomplete (RENT_MAX_PAGES)", file=sys.stderr)
    out = []
    for start in range(0, min(len(rows), limit), PAGE_SIZE):
        batch = rows[start:start + PAGE_SIZE]
        cards = _cards([row["PROPERTYIDS"] for row in batch])
        by_id = {str(card.get("id")): card for card in cards}
        wanted = {str(row["PROPERTYIDS"]) for row in batch}
        required = {str(row["PROPERTYIDS"]) for row in batch if not row.get("early_bird")}
        if by_id and set(by_id) <= wanted and not (required <= set(by_id)) and len(by_id) == len(cards):
            missing = [row["PROPERTYIDS"] for row in batch
                       if not row.get("early_bird") and str(row["PROPERTYIDS"]) not in by_id]
            print(f"OpenRent card endpoint omitted {missing}; retrying only those IDs once", file=sys.stderr)
            cards += _cards(missing)
            by_id = {str(card.get("id")): card for card in cards}
        missing_required = required - set(by_id)
        stale_omissions = (allow_stale_omissions and len(set(by_id) & required) >= 5
                           and set(by_id) <= wanted and len(by_id) == len(cards)
                           and 1 <= len(missing_required) <= 2)
        if stale_omissions:
            print(f"OpenRent card endpoint persistently omitted {sorted(missing_required)}; "
                  "skipping stale/unpublished index ID(s)", file=sys.stderr)
        elif not (required <= set(by_id) <= wanted) or len(by_id) != len(cards):
            raise _MetadataMismatch(
                f"OpenRent card IDs inconsistent in batch {start // PAGE_SIZE + 1}: "
                f"missing={sorted(missing_required)}, unexpected={sorted(set(by_id) - wanted)}, "
                f"duplicates={len(cards) - len(by_id)}")
        for row in batch:
            identifier = str(row["PROPERTYIDS"])
            card = by_id.get(identifier)
            if card is None and not row.get("early_bird"):
                continue
            listing = _listing(card, row) if card is not None else _early_bird_listing(row)
            if listing:
                out.append(listing)
    return out


def search():
    with waf.cycle():
        for attempt in range(2):
            try:
                return _search_snapshot(allow_stale_omissions=attempt > 0)
            except _MetadataMismatch as error:
                if attempt:
                    raise
                print(f"{net.sanitize_error(error)}; refreshing the search snapshot once (partial results discarded)",
                      file=sys.stderr)


def fetch():
    # Reusing a search after expanding its radius/budget would hide new matches.
    filters = [config.TARGET_LAT, config.TARGET_LNG, config.RENT_SEARCH_MILES,
               config.RENT_MIN, config.MAX_RENT, config.MIN_BEDROOMS, config.RENT_MAX_PAGES, studios_wanted()]
    hit = cache.get("rent_search", "orent") or {}
    if hit.get("filters") != filters:
        cache.put("rent_search", "orent", {**hit, "at": ""})
    listings = cached_search("orent", search)
    cache.put("rent_search", "orent", {**cache.get("rent_search", "orent"), "filters": filters})
    return listings


class _Node:
    def __init__(self, tag="", attrs=()):
        self.tag, self.attrs, self.children = tag, dict(attrs), []

    def nodes(self):
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.nodes()

    def plain(self):
        if self.tag in ("script", "style", "svg", "button"):
            return ""
        return " ".join(child.plain() if isinstance(child, _Node) else child for child in self.children)


class _Document(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = _Node()
        self.stack = [self.root]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"):
            self.stack.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _available(value):
    if not value:
        return None
    if value.lower() == "today":
        return dt.datetime.now(ZoneInfo("Europe/London")).date().isoformat()
    for fmt in ("%d %B, %Y", "%d %B %Y", "%d %b %Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError("OpenRent unrecognised availability date")


def _details(html, identifier, early_bird=False, fallback_rent=None):
    nodes = list(_Document(html).root.nodes())
    canonical = next((node.attrs.get("href", "") for node in nodes
                      if node.tag == "link" and node.attrs.get("rel") == "canonical"), "")
    if urlsplit(canonical).hostname != "www.openrent.co.uk" or urlsplit(canonical).path.rstrip("/").split("/")[-1] != identifier:
        raise ValueError("OpenRent detail has no matching property ID")
    heading = next((text(node.plain()) for node in nodes if node.tag == "h1"), "")
    address = heading.split(",", 1)[-1].strip() if "," in heading else ""
    let_agreed = bool(re.search(r"\bthis property has already been let\b", html, re.I)
                      or any(text(node.plain()).lower() == "let agreed"
                             for node in nodes if node.tag in ("span", "div", "strong")))
    cells = {}
    for node in nodes:
        if node.tag == "tr":
            row = [child for child in node.children if isinstance(child, _Node) and child.tag == "td"]
            if len(row) == 2:
                cells[text(row[0].plain())] = row[1]
    images = list(dict.fromkeys(url for node in nodes
                               if node.tag == "a" and "lightbox_item" in node.attrs.get("class", "").split()
                               and (url := _photo(node.attrs.get("href")))))
    description = next((text(node.plain()) for node in nodes if node.attrs.get("id") == "descriptionText"), "")
    if not description:
        if early_bird and re.search(r"\bearly[\s-]*bird\b|\bfirst\s+\d+\s+hours\b|\bexclusive\s+access\b", html, re.I):
            rent = (money(cells["Rent PCM"].plain()) if "Rent PCM" in cells else None) or fallback_rent
            if rent:
                return {"description": heading, "address": address, "let_agreed": let_agreed, "rent": rent,
                        "deposit": money(cells["Deposit"].plain()) if "Deposit" in cells else None,
                        "available": _available(text(cells["Available From"].plain())) if "Available From" in cells else None,
                        "floor_area_m2": None, "images": images, "locked": True}
        raise ValueError("OpenRent detail has no description (unavailable, locked or layout changed)")
    rent = money(cells["Rent PCM"].plain()) if "Rent PCM" in cells else None
    if not rent:
        raise ValueError("OpenRent detail has no monthly rent")
    if heading:
        description = f"{heading}. {description}"
    bills = cells.get("Bills Included")
    if bills:
        classes = " ".join(node.attrs.get("class", "") for node in bills.nodes())
        if "text-danger" in classes:
            description += " Bills not included."
        elif "text-success" in classes:
            description += " Bills included."
    return {"description": description, "address": address, "let_agreed": let_agreed, "rent": rent,
            "deposit": money(cells["Deposit"].plain()) if "Deposit" in cells else None,
            "available": _available(text(cells["Available From"].plain())) if "Available From" in cells else None,
            "floor_area_m2": detail_fields(description).get("floor_area_m2"), "images": images}


def _bills_kind(listing):
    """Whether the card says bills are included; not the amount, which is a per-person estimate."""
    return ("extra" if "bills" in listing.estimated
            else "council tax" if "council tax" in listing.estimated else "included")


def refine(listing):
    listing.detail_unavailable = False  # ephemeral retry signal, never a market fact
    hit = cache.get("orent_detail", listing.id) or {}
    if "search_bills_kind" not in hit and "search_bills" in hit:   # entries cached before per-person bills
        hit["search_bills_kind"] = ("included" if hit["search_bills"] == 0
                                    else "council tax" if hit["search_bills"] == config.RENT_COUNCIL_TAX_ESTIMATE
                                    else "extra")
    try:
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(hit.get("at", ""))
    except ValueError:
        age = None
    details = (hit.get("details") if age is not None and age < dt.timedelta(days=1)
               and hit.get("search_rent") == listing.rent and hit.get("search_bills_kind") == _bills_kind(listing)
               else None)
    early_bird = "Early-Bird (<24h" in (listing.description or "")
    if details is None:
        try:
            with waf.cycle():
                details = _details(waf.page(listing.url), listing.id,
                                   early_bird=early_bird, fallback_rent=listing.rent)
        except (RequestException, ValueError) as ex:
            print(f"OpenRent detail unavailable for {listing.id}: {type(ex).__name__}", file=sys.stderr)
            response = getattr(ex, "response", None)
            listing.detail_unavailable = response is None or response.status_code not in (404, 410)
            return False
        if not details.get("locked"):
            cache.put("orent_detail", listing.id, {
                "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "details": details,
                "search_rent": listing.rent, "search_bills_kind": _bills_kind(listing)})
    if details.get("let_agreed"):
        return False
    if details.get("address") and listing.address.startswith("OpenRent #"):
        listing.address = details["address"]
    listing.rent = details["rent"]
    if not config.RENT_MIN <= listing.rent <= config.MAX_RENT:
        return False
    if details["images"]:
        listing.images, listing.image = details["images"], details["images"][0]
    return apply_rent_details(listing, details) and not listing.excluded_by_keywords()
