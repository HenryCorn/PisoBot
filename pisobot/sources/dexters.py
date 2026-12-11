"""dexters.co.uk London lettings (server-rendered available-only search, plain HTTP, no proxy).

Dexters is one of London's largest letting agencies and publishes instructions on dexters.co.uk
ahead of portal feeds. Its stateless path ``/property-lettings/flats-available-to-rent-in-london-between-{min}-and-{max}``
returns available-only flats (18 per page, ``/page-N``) with exact monthly ``data-price``, bedroom
count, summary, and full 7-character UK postcode inside each card's image ``alt`` text. Uncached
postcodes are bulk-resolved in a single ``postcodes.io`` call per page, and ``refine()`` reads
exact map coordinates, full property text, high-res gallery images, and branch phone."""
import datetime as dt
import math
import re
import sys
from html import unescape
from urllib.parse import urljoin

from requests import RequestException

from .. import cache, config, net, rental_text
from ..models import Listing
from . import (PRIVATE_RENT, apply_rent_details, cached_search, detail_fields, is_room_let,
               min_bedrooms, money, phone_number, private_rent_costs, rental_filters,
               studios_wanted, text)

BASE = "https://www.dexters.co.uk"
FULL_POSTCODE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})\b")
OUTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?)\b")


def _km(lat, lng):
    return math.hypot((lat - config.TARGET_LAT) * 111.2,
                      (lng - config.TARGET_LNG) * 111.2 * math.cos(math.radians(lat)))


def _bulk_postcodes(codes):
    """Populate cache['postcode'] for up to 100 full postcodes in one postcodes.io POST."""
    missing = [code for code in dict.fromkeys(codes) if code and cache.get("postcode", code) is None]
    for start in range(0, len(missing), 100):
        batch = missing[start:start + 100]
        r = net.session.post("https://api.postcodes.io/postcodes",
                             json={"postcodes": batch}, timeout=20, verify=net.VERIFY)
        r.raise_for_status()
        rows = r.json().get("result")
        if not isinstance(rows, list):
            raise ValueError("postcodes.io bulk lookup returned invalid payload")
        for entry in rows:
            query = entry.get("query") if isinstance(entry, dict) else None
            res = entry.get("result") if isinstance(entry, dict) else None
            if not query:
                continue
            if isinstance(res, dict) and type(res.get("latitude")) in (int, float) and type(res.get("longitude")) in (int, float):
                cache.put("postcode", query, [float(res["latitude"]), float(res["longitude"])])
            else:
                cache.put("postcode", query, [])


def _outcode_coords(outcode):
    hit = cache.get("outcode", outcode)
    if hit is None:
        r = net.session.get(f"https://api.postcodes.io/outcodes/{outcode}", timeout=20, verify=net.VERIFY)
        if r.status_code == 404:
            hit = []
        else:
            r.raise_for_status()
            res = r.json().get("result") or {}
            lat, lng = res.get("latitude"), res.get("longitude")
            hit = [float(lat), float(lng)] if type(lat) in (int, float) and type(lng) in (int, float) else []
        cache.put("outcode", outcode, hit)
    return tuple(hit) if hit else (None, None)


def _search_slug():
    low = max(0, int(config.RENT_MIN))
    high = int(config.MAX_RENT)
    if low > 0:
        return f"flats-available-to-rent-in-london-between-{low}-and-{high}"
    return f"flats-available-to-rent-in-london-under-{high}"


def _raw_cards(html):
    if "dexters" not in html.lower():
        raise ValueError("Dexters search returned unexpected HTML (blocked or layout changed)")
    cards = []
    chunks = re.split(r'<li\s+class="result\s+item\b', html)
    for chunk in chunks[1:]:
        pid = re.search(r'data-property-id="(\d+)"', chunk[:250])
        if not pid:
            continue
        end = re.search(r'class="(?:pagination|pagenav|footer)|</section>', chunk)
        cards.append((pid.group(1), chunk[:end.start()] if end else chunk))
    return cards


def _parse_card(prop_id, block):
    if re.search(r'class="text-pink">\s*(?:Let|Under\s+Offer)\b', block, re.I):
        return None
    price_m = re.search(r'data-price="(\d+(?:\.\d+)?)"', block)
    rent = float(price_m.group(1)) if price_m else money(block)
    if not rent or not config.RENT_MIN <= rent <= config.MAX_RENT:
        return None
    href_m = re.search(r'href="(/property-for-rent/[^"]+)"', block)
    url = urljoin(BASE, unescape(href_m.group(1))) if href_m else f"{BASE}/property-for-rent/{prop_id}"
    h2_m = re.search(r"<h2>\s*<a[^>]*>(.*?)</a>\s*</h2>", block, re.S)
    area_m = re.search(r'<span\s+class="address-area-post">(.*?)</span>', block, re.S)
    street = text(re.sub(r'<span\s+class="address-area-post">.*?</span>', "", h2_m.group(1), flags=re.S)) if h2_m else ""
    area_post = text(area_m.group(1)) if area_m else ""
    alt_m = re.search(r'<img[^>]*alt="([^"]*)"', block)
    pc_m = FULL_POSTCODE.search((alt_m.group(1) if alt_m else "").upper())
    postcode = f"{pc_m.group(1)} {pc_m.group(2)}" if pc_m else ""
    outcode_m = OUTCODE_RE.search(area_post.upper())
    outcode = pc_m.group(1) if pc_m else (outcode_m.group(1) if outcode_m else "")
    bed_m = re.search(r'<li\s+class="Bedroom">\s*(\d+)\s*Bedroom', block, re.I)
    studio = bool(re.search(r"\bstudio\b", block, re.I) and not bed_m)
    bedrooms = int(bed_m.group(1)) if bed_m else (0 if studio else -1)
    if bedrooms < 0 or (studio and not studios_wanted()) or (not studio and bedrooms < min_bedrooms()):
        return None
    bath_m = re.search(r'<li\s+class="Bathroom">\s*(\d+)\s*Bathroom', block, re.I)
    entry_m = re.search(r'<div\s+class="result-entry">(.*?)</div>', block, re.S)
    summary = text(entry_m.group(1)) if entry_m else ""
    description = text(f"{street}, {area_post}. {summary}")
    if is_room_let(description) or rental_text.classify(description, rental_text.exclude_keywords())[0]:
        return None
    img_m = re.search(r'<img[^>]*src="(https://[^"]+)"', block)
    image = unescape(img_m.group(1)) if img_m else None
    area_clean = re.sub(rf",?\s*\b{re.escape(outcode)}\b\s*$", "", area_post).strip(", ") if outcode else area_post
    address = ", ".join(p for p in (street, area_clean, postcode or outcode) if p) or "London"
    return {
        "id": prop_id, "url": url, "address": address, "postcode": postcode, "outcode": outcode,
        "bedrooms": bedrooms, "studio": studio, "rent": rent,
        "bathrooms": int(bath_m.group(1)) if bath_m else None,
        "images": [image] if image else [], "description": description,
    }


def search():
    if config.RENT_MAX_PAGES < 1:
        raise ValueError("RENT_MAX_PAGES must be positive")
    slug = _search_slug()
    out, seen = [], set()
    for page in range(1, config.RENT_MAX_PAGES + 1):
        url = (f"{BASE}/property-lettings/{slug}" if page == 1
               else f"{BASE}/property-lettings/{slug}/page-{page}")
        html = net.page(url)
        raw = _raw_cards(html)
        parsed = []
        for prop_id, block in raw:
            if prop_id in seen:
                continue
            seen.add(prop_id)
            card = _parse_card(prop_id, block)
            if card:
                parsed.append(card)
        _bulk_postcodes([c["postcode"] for c in parsed if c["postcode"]])
        for c in parsed:
            coords = tuple(cache.get("postcode", c["postcode"]) or ()) if c["postcode"] else ()
            exact = len(coords) == 2
            if not exact and c["outcode"]:
                coords = _outcode_coords(c["outcode"])
            if len(coords) != 2 or coords[0] is None or _km(coords[0], coords[1]) > config.RENT_SEARCH_MILES * 1.609344:
                continue
            listing = Listing(
                source="dx", id=c["id"], url=c["url"], address=c["address"],
                bedrooms=c["bedrooms"], studio=c["studio"],
                scheme=PRIVATE_RENT, tenure="rent", rent=c["rent"],
                lat=coords[0], lng=coords[1],
                image=c["images"][0] if c["images"] else None, images=c["images"],
                bathrooms=c["bathrooms"], agent="Dexters",
                estimated=[] if exact else ["location"],
                description=c["description"],
            )
            out.append(private_rent_costs(listing))
        if f"/page-{page + 1}" not in html or not raw:
            break
    return out


def fetch():
    filters = [*rental_filters(), config.RENT_MAX_PAGES]
    hit = cache.get("rent_search", "dx") or {}
    if hit.get("filters") != filters:
        cache.put("rent_search", "dx", {**hit, "at": ""})
    listings = cached_search("dx", search)
    cache.put("rent_search", "dx", {**cache.get("rent_search", "dx"), "filters": filters})
    return listings


class _PropertyGone(ValueError):
    pass


def _parse_detail(html, identifier):
    if f"/{identifier}" not in html and f'"{identifier}"' not in html:
        raise ValueError("Dexters detail missing property ID")
    if re.search(r"successfully\s+let\s+this\s+property|class=\"text-pink\">\s*Let\s*<", html, re.I):
        raise _PropertyGone("Dexters property is already let")
    body_parts = [text(m.group(1)) for m in re.finditer(r'<div\s+class="section-entry[^"]*"[^>]*>(.*?)</div>', html, re.S)]
    if not body_parts:
        body_parts = [text(m.group(1)) for m in re.finditer(r'<div\s+class="section-body"[^>]*>(.*?)(?=</section>|$)', html, re.S)]
    cleaned = [re.split(r"\bTravel\s+information\b", p, maxsplit=1)[0].strip() for p in body_parts]
    body = " ".join(p for p in cleaned if p)
    if not body:
        raise ValueError("Dexters detail has empty description")
    lat_m = re.search(r"\blat\s*:\s*(-?\d+\.\d+)", html)
    lng_m = re.search(r"\blng\s*:\s*(-?\d+\.\d+)", html)
    lat = float(lat_m.group(1)) if lat_m else None
    lng = float(lng_m.group(1)) if lng_m else None
    images = list(dict.fromkeys(
        re.findall(r"https://[^\"'\s]*rackcdn\.com/property_image\.858cm626[^\"'\s]+", html)))
    fp_m = re.search(r"(https://[^\"'\s]*rackcdn\.com/[^\"'\s]*floorplan[^\"'\s]+)", html, re.I)
    tel_m = re.search(r'href="tel:([^"]+)"', html)
    rent_m = re.search(r"£\s*([\d,]+)\s*Pcm", unescape(html), re.I)
    return {
        "description": body,
        "rent": money(rent_m.group(1)) if rent_m else None,
        "lat": lat, "lng": lng,
        "images": images,
        "floorplan": fp_m.group(1) if fp_m else None,
        "floor_area_m2": detail_fields(body).get("floor_area_m2"),
        "agent_phone": phone_number(tel_m.group(1)) if tel_m else None,
    }


def refine(listing):
    listing.detail_unavailable = False
    hit = cache.get("dx_detail", listing.id) or {}
    try:
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(hit.get("at", ""))
    except ValueError:
        age = None
    details = hit.get("details") if age is not None and age < dt.timedelta(days=1) else None
    if details is None:
        try:
            details = _parse_detail(net.page(listing.url), listing.id)
        except _PropertyGone:
            return False
        except (RequestException, ValueError) as ex:
            print(f"Dexters detail unavailable for {listing.id}: {type(ex).__name__}", file=sys.stderr)
            response = getattr(ex, "response", None)
            listing.detail_unavailable = response is None or response.status_code not in (404, 410)
            return False
        cache.put("dx_detail", listing.id, {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "details": details,
        })
    if details.get("rent"):
        listing.rent = float(details["rent"])
    if not config.RENT_MIN <= listing.rent <= config.MAX_RENT:
        return False
    if type(details.get("lat")) in (int, float) and type(details.get("lng")) in (int, float):
        listing.lat, listing.lng = details["lat"], details["lng"]
        listing.estimated = [e for e in listing.estimated if e != "location"]
    if details.get("images"):
        listing.images, listing.image = details["images"], details["images"][0]
    return apply_rent_details(listing, details) and not listing.excluded_by_keywords()
