"""gumtree.com London whole-flat rentals (window.clientData JSON, plain HTTP, no proxy needed).

Gumtree carries strong direct private-landlord inventory alongside small local agencies.
Search pages embed URL-encoded JSON in ``window.clientData`` with exact coordinates, full
postcodes, seller type (Private vs Agency), bedroom counts, availability dates, and epoch-ms
listing timestamps (unlocking immediate top-tier urgency for newly posted flats). Featured ads
outside budget are filtered locally, and ``refine()`` inspects ``adDetails`` to merge full
descriptions and reject disguised room shares or short lets."""
import datetime as dt
import json
import math
import re
import sys
from urllib.parse import unquote, urljoin
from zoneinfo import ZoneInfo

from requests import RequestException

from .. import cache, config, intelligence, net, rental_text
from ..models import Listing
from . import (PRIVATE_RENT, apply_rent_details, cached_search, detail_fields, is_room_let,
               min_bedrooms, money, monthly_rent, private_rent_costs, rental_filters,
               studios_wanted, text)

BASE = "https://www.gumtree.com"
SHORT_LET = re.compile(r"\b(?:per\s+night|nightly|short[\s-]+let|holiday[\s-]+let|serviced\s+accommodation)\b", re.I)
NON_FLAT = re.compile(r"\b(?:room|shared|flatshare|houseshare|parking|garage|commercial|storage)\b", re.I)
POSTCODE_RE = re.compile(r"^([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})?$")
MIN_RECENT_10DIGIT_ID = 1_750_000_000  # 2026 ads are 180xxxxxxx+; 134x-169x are recycled multi-year bait ads
MIN_PLAUSIBLE_BENCHMARK_RATIO = 0.58   # blocks advance-fee scams & weekly-entered-as-monthly bait (e.g. £1k SW1W)


def _km(lat, lng):
    return math.hypot((lat - config.TARGET_LAT) * 111.2,
                      (lng - config.TARGET_LNG) * 111.2 * math.cos(math.radians(lat)))


def _client_data(html, label):
    m = re.search(r'window\.clientData\s*=\s*"([^"]+)"', html)
    if not m:
        raise ValueError(f"Gumtree {label} has no window.clientData (blocked or layout changed)")
    try:
        return json.loads(unquote(m.group(1)))
    except ValueError as ex:
        raise ValueError(f"Gumtree {label} has invalid clientData JSON") from ex


def _gumtree_rent(price_text, frequency=None):
    raw = str(price_text or "")
    freq = str(frequency or "").lower()
    pcm = re.search(r"£\s*([\d,]+(?:\.\d+)?)\s*(?:pcm|pm|per\s+(?:calendar\s+)?month)\b", raw, re.I)
    if pcm:
        return money(pcm.group(1))
    pw = re.search(r"£\s*([\d,]+(?:\.\d+)?)\s*(?:pw|per\s+week)\b", raw, re.I)
    if pw:
        return monthly_rent(money(pw.group(1)), "weekly")
    amount = money(raw)
    if not amount:
        return None
    if "week" in freq or freq == "pw":
        return monthly_rent(amount, "weekly")
    return amount


def _format_postcode(value):
    clean = re.sub(r"\s+", "", str(value or "").upper())
    m = POSTCODE_RE.match(clean)
    if not m:
        return ""
    return f"{m.group(1)} {m.group(2)}" if m.group(2) else m.group(1)


def _available(value):
    raw = " ".join(str(value or "").split())
    if not raw or raw.lower() in ("now", "immediately", "available now"):
        return None
    for fmt in ("%d %b %Y", "%d %B %Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _listed_times(ms):
    if type(ms) not in (int, float) or not math.isfinite(ms) or ms <= 0:
        return None, None
    try:
        when = dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None, None
    return when.astimezone(ZoneInfo("Europe/London")).date().isoformat(), when.isoformat(timespec="seconds")


def _attrs_map(items):
    out = {}
    for entry in items or []:
        if isinstance(entry, dict) and entry.get("key"):
            out[str(entry["key"])] = entry.get("value")
    return out


def _title_label(title, postcode):
    label = re.sub(r"[★☆•|]+", " ", title or "")
    label = " ".join(label.split()).strip(" -–—,:;.")
    label = re.sub(r"\s*\((?:ref|id)\b[^)]*\)\s*$", "", label, flags=re.I).strip(" -–—,:;.")
    if postcode:
        outcode = postcode.split()[0]
        label = re.sub(rf",?\s*\b{re.escape(postcode)}\b\s*$", "", label, flags=re.I)
        label = re.sub(rf",?\s*\b{re.escape(outcode)}\b\s*$", "", label, flags=re.I)
    return label[:55].rstrip(" -–—,:;.")


def _plausible_rent(listing):
    benchmark = intelligence.local_benchmark_rent(listing, use_archive=False)
    return not benchmark or listing.rent >= benchmark * MIN_PLAUSIBLE_BENCHMARK_RATIO


def _listing(ad):
    if not isinstance(ad, dict):
        return None
    ad_id = str(ad.get("id") or "").strip()
    if not ad_id or ad.get("status") not in (None, "LIVE"):
        return None
    if len(ad_id) == 10 and ad_id.isdigit() and int(ad_id) < MIN_RECENT_10DIGIT_ID:
        return None
    attrs = _attrs_map(ad.get("attributes"))
    prop_type = str(attrs.get("property_type") or "")
    if NON_FLAT.search(prop_type):
        return None
    title = str(ad.get("title") or "").strip()
    snippet = str(ad.get("shortDescription") or "").strip()
    if not title:
        return None
    beds_raw = str(attrs.get("property_number_beds") or "").strip()
    studio = (beds_raw.lower() == "studio"
              or "studio" in prop_type.lower()
              or rental_text.is_studio(f"{title}. {snippet}"))
    bed_match = re.search(r"(\d+)", beds_raw) or re.search(r"\b(\d+)\s*bed", title, re.I)
    bedrooms = 0 if beds_raw.lower() == "studio" else (int(bed_match.group(1)) if bed_match else (0 if studio else -1))
    if bedrooms < 0 or (studio and not studios_wanted()) or (not studio and bedrooms < min_bedrooms()):
        return None
    rent = _gumtree_rent(ad.get("price"), ad.get("priceFrequency"))
    if not rent or not config.RENT_MIN <= rent <= config.MAX_RENT:
        return None
    lat, lng = ad.get("latitude"), ad.get("longitude")
    if (type(lat) not in (int, float) or type(lng) not in (int, float)
            or not math.isfinite(lat) or not math.isfinite(lng)
            or not -90 <= lat <= 90 or not -180 <= lng <= 180
            or _km(lat, lng) > config.RENT_SEARCH_MILES * 1.609344):
        return None
    description = text(f"{title}. {snippet}")
    if (SHORT_LET.search(description)
            or is_room_let(description)
            or rental_text.explicit_room_let(description)
            or rental_text.classify(description, rental_text.exclude_keywords())[0]):
        return None
    postcode = _format_postcode(ad.get("adPostCode"))
    loc_name = re.sub(r",?\s*London\s*$", "", str(ad.get("displayLocation") or "").strip(), flags=re.I).strip(", ")
    if not loc_name:
        loc_name = _title_label(title, postcode)
    address = ", ".join(p for p in (loc_name, postcode or "London") if p)
    photos = [ad.get("imageUrl"), *(ad.get("additionalImageUrls") or [])]
    images = list(dict.fromkeys(u for u in photos if isinstance(u, str) and u.startswith("https://")))
    seller = str(attrs.get("seller_type") or "").strip().lower()
    agent = ("Private landlord (Gumtree)" if seller == "private"
             else "Agency (Gumtree)" if seller else None)
    first_listed, first_listed_at = _listed_times(ad.get("date"))
    path = str(ad.get("path") or f"/p/property-to-rent/{ad_id}")
    listing = Listing(
        source="gt", id=ad_id, url=urljoin(BASE, path),
        address=address, bedrooms=bedrooms, studio=studio,
        scheme=PRIVATE_RENT, tenure="rent", rent=float(rent),
        lat=float(lat), lng=float(lng),
        image=images[0] if images else None, images=images,
        available=_available(attrs.get("available_date")),
        agent=agent,
        first_listed=first_listed, first_listed_at=first_listed_at,
        description=description,
    )
    if not _plausible_rent(listing):
        return None
    return private_rent_costs(listing)


def search():
    if config.RENT_MAX_PAGES < 1:
        raise ValueError("RENT_MAX_PAGES must be positive")
    out, seen = [], set()
    params = {
        "max_price": math.ceil(config.MAX_RENT * 12 / 52),
        "min_price": math.floor(config.RENT_MIN * 12 / 52),
        "property_type": "flat",
        "sort": "date",
    }
    if not studios_wanted() and min_bedrooms() >= 1:
        params["min_property_number_beds"] = min_bedrooms()
    for page in range(1, config.RENT_MAX_PAGES + 1):
        url = (f"{BASE}/flats-houses/property-to-rent/uk/london" if page == 1
               else f"{BASE}/flats-houses/property-to-rent/uk/london/page{page}")
        data = _client_data(net.page(url, params=params), "search")
        results = data.get("resultsPage")
        if not isinstance(results, dict) or not isinstance(results.get("searchAds"), list):
            raise ValueError("Gumtree search missing resultsPage.searchAds")
        ads = results["searchAds"]
        for ad in ads:
            ad_id = str((ad or {}).get("id") or "").strip()
            if not ad_id or ad_id in seen:
                continue
            seen.add(ad_id)
            listing = _listing(ad)
            if listing:
                out.append(listing)
        total = results.get("searchResultAbundance")
        if not ads or (isinstance(total, int) and page * 25 >= total):
            break
    return out


def fetch():
    filters = [*rental_filters(), config.RENT_MAX_PAGES]
    hit = cache.get("rent_search", "gt") or {}
    if hit.get("filters") != filters:
        cache.put("rent_search", "gt", {**hit, "at": ""})
    listings = cached_search("gt", search)
    cache.put("rent_search", "gt", {**cache.get("rent_search", "gt"), "filters": filters})
    return listings


class _PropertyGone(ValueError):
    pass


def _parse_detail(html, identifier):
    data = _client_data(html, "detail")
    ad = data.get("adDetails")
    if not isinstance(ad, dict):
        raise ValueError("Gumtree detail missing adDetails")
    if str(ad.get("id") or "").strip() != identifier:
        raise ValueError("Gumtree detail ID mismatch")
    if ad.get("status") not in (None, "LIVE"):
        raise _PropertyGone("Gumtree advert is no longer live")
    raw_desc = ad.get("description")
    if isinstance(raw_desc, list):
        raw_desc = " ".join(str(line) for line in raw_desc if line)
    body = text(str(raw_desc or ""))
    if not body:
        raise ValueError("Gumtree detail has empty description")
    attrs = _attrs_map(ad.get("allAttributes") or ad.get("attributes"))
    rent = _gumtree_rent(ad.get("price"), ad.get("priceFrequency"))
    deposit = money(attrs.get("deposit"))
    furnishing_raw = str(attrs.get("furnished") or attrs.get("furnishing") or "").lower()
    furnishing = ("furnished" if "furnished" in furnishing_raw and "unfurnished" not in furnishing_raw
                  else "unfurnished" if "unfurnished" in furnishing_raw else None)
    images = []
    for img in ad.get("images") or []:
        url = img.get("url") if isinstance(img, dict) else img
        if isinstance(url, str) and url.startswith("https://") and url not in images:
            images.append(url)
    return {
        "description": body,
        "rent": rent,
        "deposit": deposit if deposit and 0 < deposit <= 20000 else None,
        "available": _available(attrs.get("available_date")),
        "furnishing": furnishing,
        "floor_area_m2": detail_fields(body).get("floor_area_m2"),
        "images": images,
    }


def refine(listing):
    listing.detail_unavailable = False
    hit = cache.get("gt_detail", listing.id) or {}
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
            print(f"Gumtree detail unavailable for {listing.id}: {type(ex).__name__}", file=sys.stderr)
            response = getattr(ex, "response", None)
            listing.detail_unavailable = response is None or response.status_code not in (404, 410)
            return False
        cache.put("gt_detail", listing.id, {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "details": details,
        })
    if details.get("rent"):
        listing.rent = float(details["rent"])
    if not config.RENT_MIN <= listing.rent <= config.MAX_RENT or not _plausible_rent(listing):
        return False
    if SHORT_LET.search(details.get("description") or ""):
        return False
    if details.get("images"):
        listing.images, listing.image = details["images"], details["images"][0]
    return apply_rent_details(listing, details) and not listing.excluded_by_keywords()
