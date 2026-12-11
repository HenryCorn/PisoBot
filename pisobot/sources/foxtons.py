"""foxtons.co.uk London lettings (__NEXT_DATA__ JSON, plain HTTP, no proxy needed).

Foxtons publishes instructions directly on foxtons.co.uk — including ``isSneakPeek`` pre-portal
exclusives — before syndicating to Rightmove/OnTheMarket. Search pages return 20 listings per
page sorted by ``recent`` with weekly ``price_to`` server-side filtering, exact ``pricePcm``,
coordinates, floor area (sq ft), feature booleans, and photos on the card; ``refine()`` reads
``propertyDetail`` for full text, council tax band, floorplan, and branch phone."""
import datetime as dt
import json
import math
import re
import sys

from requests import RequestException

from .. import cache, config, net, rental_text
from ..models import Listing
from . import (PRIVATE_RENT, apply_rent_details, cached_search, detail_fields, is_room_let,
               min_bedrooms, money, monthly_rent, phone_number, private_rent_costs,
               rental_filters, studios_wanted, text)

BASE = "https://www.foxtons.co.uk"
PAGE_SIZE = 20
NON_RESIDENTIAL = re.compile(r"\b(?:parking|garage|commercial|office|retail|land|storage)\b", re.I)


def _km(lat, lng):
    return math.hypot((lat - config.TARGET_LAT) * 111.2,
                      (lng - config.TARGET_LNG) * 111.2 * math.cos(math.radians(lat)))


def _next_data(html, label):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise ValueError(f"Foxtons {label} has no __NEXT_DATA__ (blocked or layout changed)")
    try:
        return json.loads(m.group(1))
    except ValueError as ex:
        raise ValueError(f"Foxtons {label} has invalid __NEXT_DATA__") from ex


def _sqft_to_m2(value):
    sqft = money(value)
    if not sqft:
        return None
    m2 = round(sqft * 0.09290304, 2)
    return m2 if 5 <= m2 <= 1000 else None


def _photos(blob):
    photos = (((blob or {}).get("assetInfo") or {}).get("assets") or {}).get("photos") or []
    out = []
    for item in photos:
        src = item.get("src") if isinstance(item, dict) else item
        if isinstance(src, str) and src.startswith("https://") and src not in out:
            out.append(src)
    return out


def _listing(item):
    if not isinstance(item, dict):
        return None
    ref = str(item.get("propertyReference") or "").strip()
    if (not ref or item.get("instructionType") not in (None, "letting")
            or item.get("isUnderOffer") or item.get("isRecentLet") or item.get("isRecentSold")
            or item.get("canWebAdvertise") is False):
        return None
    prop_type = " ".join(str(item.get(k) or "") for k in ("type", "typeGroup", "searchPropertyType"))
    if NON_RESIDENTIAL.search(prop_type):
        return None
    try:
        bedrooms = int(item.get("bedrooms") or 0)
    except (TypeError, ValueError):
        return None
    street = str(item.get("streetName") or "").strip()
    area = str(item.get("locationName") or "").strip()
    outcode = str(item.get("postcodeShort") or "").strip().upper()
    studio = bedrooms == 0 or "studio" in prop_type.lower() or rental_text.is_studio(f"{prop_type}. {street}")
    if (studio and not studios_wanted()) or (not studio and bedrooms < min_bedrooms()):
        return None
    rent = money(item.get("pricePcm")) or monthly_rent(money(item.get("priceFrom")), "weekly")
    if not rent or not config.RENT_MIN <= rent <= config.MAX_RENT:
        return None
    loc = item.get("location") or {}
    lat, lng = loc.get("lat"), loc.get("lon")
    if (type(lat) not in (int, float) or type(lng) not in (int, float)
            or not math.isfinite(lat) or not math.isfinite(lng)
            or not -90 <= lat <= 90 or not -180 <= lng <= 180
            or _km(lat, lng) > config.RENT_SEARCH_MILES * 1.609344):
        return None
    notes = [str(item.get("type") or "Flat").strip()]
    if item.get("developmentName"):
        notes.append(str(item["developmentName"]).strip())
    if item.get("hasBalcony"):
        notes.append("Balcony")
    if item.get("hasRoofTerrace"):
        notes.append("Roof terrace")
    if item.get("hasGarden"):
        notes.append("Garden")
    if item.get("hasPatio"):
        notes.append("Patio")
    if item.get("isSneakPeek"):
        notes.append("Foxtons Sneak Peek (pre-portal exclusive)")
    description = text(". ".join(n for n in notes if n) + ".")
    if is_room_let(description) or rental_text.classify(description, rental_text.exclude_keywords())[0]:
        return None
    blob = item.get("propertyBlob") if isinstance(item.get("propertyBlob"), dict) else {}
    images = _photos(blob)
    address = ", ".join(part for part in (street, area, outcode) if part) or outcode or "London"
    slug_outcode = f"{outcode.lower()}/" if outcode else ""
    office = str(item.get("officeName") or "").strip()
    bathrooms = item.get("bathrooms")
    listing = Listing(
        source="fx", id=ref, url=f"{BASE}/properties-to-rent/{slug_outcode}{ref}",
        address=address, bedrooms=bedrooms, studio=studio,
        scheme=PRIVATE_RENT, tenure="rent", rent=float(rent),
        lat=float(lat), lng=float(lng),
        image=images[0] if images else None, images=images,
        floor_area_m2=_sqft_to_m2(blob.get("floorArea")),
        bathrooms=int(bathrooms) if isinstance(bathrooms, int) and bathrooms > 0 else None,
        agent=f"Foxtons ({office})" if office else "Foxtons",
        description=description,
    )
    if item.get("isReduced") or item.get("hasRecentPriceReduction"):
        listing.update_reason = "reduced"
    elif item.get("isSneakPeek"):
        listing.update_reason = "added"
        listing.update_date = dt.date.today().isoformat()
    return private_rent_costs(listing)


def search():
    if config.RENT_MAX_PAGES < 1:
        raise ValueError("RENT_MAX_PAGES must be positive")
    out, seen = [], set()
    max_pw = math.ceil(config.MAX_RENT * 12 / 52)
    for page in range(1, config.RENT_MAX_PAGES + 1):
        params = {"price_to": max_pw, "bedrooms_from": min_bedrooms(), "order_by": "recent"}
        if page > 1:
            params["page"] = page
        data = _next_data(net.page(f"{BASE}/properties-to-rent/london", params=params), "search")
        page_data = (((data.get("props") or {}).get("pageProps") or {}).get("pageData") or {}).get("data")
        if not isinstance(page_data, dict) or not isinstance(page_data.get("data"), list):
            raise ValueError("Foxtons search missing pageData.data list")
        rows = page_data["data"]
        for item in rows:
            ref = str((item or {}).get("propertyReference") or "").strip()
            if not ref or ref in seen:
                continue
            seen.add(ref)
            listing = _listing(item)
            if listing:
                out.append(listing)
        total = page_data.get("total")
        if not rows or (isinstance(total, int) and page * PAGE_SIZE >= total):
            break
    return out


def fetch():
    filters = [*rental_filters(), config.RENT_MAX_PAGES]
    hit = cache.get("rent_search", "fx") or {}
    if hit.get("filters") != filters:
        cache.put("rent_search", "fx", {**hit, "at": ""})
    listings = cached_search("fx", search)
    cache.put("rent_search", "fx", {**cache.get("rent_search", "fx"), "filters": filters})
    return listings


class _PropertyGone(ValueError):
    pass


def _parse_detail(html, identifier):
    data = _next_data(html, "detail")
    page_props = (data.get("props") or {}).get("pageProps") or {}
    detail = page_props.get("propertyDetail")
    if not isinstance(detail, dict):
        raise ValueError("Foxtons detail missing propertyDetail")
    ref = str(detail.get("propertyReference") or "").strip()
    if ref.lower() != identifier.lower():
        raise ValueError("Foxtons detail propertyReference mismatch")
    if (detail.get("isUnderOffer") or detail.get("isRecentLet")
            or detail.get("isArchived") or detail.get("canWebAdvertise") is False):
        raise _PropertyGone("Foxtons property is no longer available")
    bullets = [str(b).strip() for b in (detail.get("bulletPoints") or []) if b and str(b).strip()]
    feats = [str(f).strip() for f in (detail.get("features") or []) if f and str(f).strip()]
    prose = str(detail.get("description") or detail.get("shortDescription") or "").strip()
    parts = [*bullets, *feats, prose]
    if not any(parts):
        # Brand-new Sneak Peek / pre-photography instructions may publish before copywriting.
        fallback = " ".join(str(detail.get(k) or "").strip() for k in ("type", "address", "street", "town")).strip()
        if not fallback:
            raise ValueError("Foxtons detail has empty description")
        parts.append(fallback)
    body = text(". ".join(p for p in parts if p))
    rent = money(detail.get("pricePcm")) or monthly_rent(money(detail.get("priceFrom")), "weekly")
    band = str(detail.get("councilBand") or "").strip().upper()
    band = band if len(band) == 1 and "A" <= band <= "H" else None
    furn_raw = str(detail.get("furnished") or "").strip().lower()
    furnishing = ("unfurnished" if "unfurnished" in furn_raw
                  else "part" if "part" in furn_raw
                  else "furnished" if "furnished" in furn_raw else None)
    blob = detail.get("propertyBlob") if isinstance(detail.get("propertyBlob"), dict) else {}
    assets = ((blob.get("assetInfo") or {}).get("assets") or {})
    fp = assets.get("floorplan") or detail.get("floorplan") or {}
    floorplan = fp.get("src") if isinstance(fp, dict) else (fp if isinstance(fp, str) else None)
    if not (isinstance(floorplan, str) and floorplan.startswith("https://")):
        floorplan = None
    images = _photos(blob)
    for p in detail.get("photos") or []:
        src = p.get("src") if isinstance(p, dict) else p
        if isinstance(src, str) and src.startswith("https://") and src not in images:
            images.append(src)
    area_m2 = _sqft_to_m2(detail.get("floorArea") or blob.get("floorArea")) or detail_fields(body).get("floor_area_m2")
    office_detail = page_props.get("PropertyOfficeDetail") if isinstance(page_props.get("PropertyOfficeDetail"), dict) else {}
    phone = phone_number(detail.get("officePhone") or detail.get("telephone") or office_detail.get("phone"))
    return {
        "description": body,
        "rent": rent,
        "council_tax_band": band,
        "furnishing": furnishing,
        "floor_area_m2": area_m2,
        "floorplan": floorplan,
        "images": images,
        "agent_phone": phone,
    }


def refine(listing):
    listing.detail_unavailable = False
    hit = cache.get("fx_detail", listing.id) or {}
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
            print(f"Foxtons detail unavailable for {listing.id}: {type(ex).__name__}", file=sys.stderr)
            response = getattr(ex, "response", None)
            listing.detail_unavailable = response is None or response.status_code not in (404, 410)
            return False
        cache.put("fx_detail", listing.id, {
            "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "details": details,
        })
    if details.get("rent"):
        listing.rent = float(details["rent"])
    if not config.RENT_MIN <= listing.rent <= config.MAX_RENT:
        return False
    if details.get("images"):
        listing.images, listing.image = details["images"], details["images"][0]
    return apply_rent_details(listing, details) and not listing.excluded_by_keywords()
