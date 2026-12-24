"""Personal rental ordering, separate from the hard gates and from listing age."""
import datetime as dt
import json
import logging
import math
import re
import statistics
import time
from dataclasses import dataclass

from . import cache, config, factsdb, intelligence, localdb, ranking, rental_text
from .sources import PRIVATE_RENT, affordable_scheme

log = logging.getLogger(__name__)
MIN_PEERS = 6
RADIUS_KM = 1.2
TOP_FIT = 76
SAMPLE_SECONDS = 0.35


@dataclass(frozen=True)
class Comparison:
    median: float
    count: int
    similar_size: bool


@dataclass(frozen=True)
class Assessment:
    fit: int
    priority: bool
    comparison: Comparison | None
    reasons: tuple


def area(value):
    try:
        size = float(value)
    except (ValueError, TypeError):
        return None
    return size if 12 <= size <= 250 else None


def identities(address, lat, lng, rent, image):
    # Conservative for statistics only. Never merge two delivery identities on price or a map pin.
    street = re.sub(r"[^a-z0-9]", "", (address or "").split(",")[0].lower())
    if street:
        yield street, round(lat, 3), round(lng, 3), round(rent)
    if image:
        yield image.split("?")[0]


def _branch_words(name):
    return set(re.findall(r"[a-z]{3,}", (name or "").lower())) - {
        "the", "and", "ltd", "estate", "agents", "lettings", "london", "properties", "property"}


def other_portal(home, seen, today):
    """Only quiet a likely syndication after the other portal's card was actually delivered."""
    peer = {"rm": "otmr", "otmr": "rm"}.get(home.source)
    office = _branch_words(home.agent)
    if not peer or not office or not home.outcode or None in (home.lat, home.lng, home.rent):
        return None
    address = re.sub(r"[^a-z0-9]", "", home.address.split(",")[0].lower())
    if len(address) < 8:
        return None
    for key, row in seen.items():
        lead = row.get("lead")
        if (not lead or not key.startswith(peer + ":") or not row.get("alerted")
                or str(row.get("first", ""))[:10] != today or row.get("beds") != home.bedrooms
                or row.get("rent") != home.rent or None in (row.get("lat"), row.get("lng"))):
            continue
        if (round(row["lat"], 4), round(row["lng"], 4)) != (round(home.lat, 4), round(home.lng, 4)):
            continue
        old = (row.get("address") or "").lower()
        if address != re.sub(r"[^a-z0-9]", "", old.split(",")[0]) or home.outcode.lower() not in old:
            continue
        other = _branch_words(lead.get("agent"))
        if office == other or len(office & other) >= 2:
            return "Rightmove" if peer == "rm" else "OnTheMarket"
    return None


def listing_date(home):
    # A portal may bump an old ad with an "added today" update. Only a real reduction gets a new clock.
    first = home.first_listed or (home.first_listed_at or "")[:10]
    if home.update_reason == "reduced" and home.update_date:
        return home.update_date
    return first or home.update_date


def _peer(row, home, furniture, flags):
    data = json.loads(row["data"])
    if (data.get("scheme") != PRIVATE_RENT or bool(data.get("studio")) != home.studio
            or "location" in (data.get("estimated") or [])):
        return None
    # The archive is captured before refine(). Use already-cached detail facts, never fetch a peer.
    details = {}
    if row["source"] in ("rm", "otmr"):
        details = cache.get(row["source"] + "_detail", data["id"]) or {}
    text = (details.get("description") or data.get("description") or "")[:1200]
    other = details.get("furnishing") or data.get("furnishing") or rental_text.furnishing(text)
    if {furniture, other} == {"furnished", "unfurnished"}:
        return None
    if (rental_text.is_room_let(text) or rental_text.is_studio(text) and not home.studio
            or re.search(r"\b(?:room (?:in|only|to let)|flat ?share|short[- ]let|students? only)\b", text, re.I)):
        return None
    if set(intelligence.detect_red_flags(text)) != flags:
        return None
    if home.walk_minutes is not None:
        journey = cache.get("journey", f"{row['lat']:.3f},{row['lng']:.3f}->{config.TARGET_LAT},{config.TARGET_LNG}")
        if journey and journey.get("walk") is not None and abs(journey["walk"] - home.walk_minutes) > 8:
            return None
    size = area(details.get("floor_area_m2") or data.get("floor_area_m2"))
    if size and not home.studio and size < 30:
        return None
    return size, data.get("image")


def _compare(db, home, now, deadline):
    if (home.scheme != PRIVATE_RENT or home.lat is None or home.lng is None
            or not home.rent or "location" in home.estimated):
        return None
    km_lon = 111.2 * math.cos(math.radians(home.lat))
    dlat, dlon = RADIUS_KM / 111.2, RADIUS_KM / km_lon
    rows = db.execute(
        "SELECT source,lat,lng,address,rent,data FROM adverts "
        "WHERE status='active' AND bedrooms=? AND lat BETWEEN ? AND ? AND lng BETWEEN ? AND ? "
        "AND key<>? AND rent>0 AND last_seen>=? AND first_seen>=? ORDER BY first_seen DESC LIMIT 150",
        (home.bedrooms, home.lat - dlat, home.lat + dlat, home.lng - dlon, home.lng + dlon, home.key,
         (now - dt.timedelta(days=7)).isoformat(), (now - dt.timedelta(days=30)).isoformat()))
    used = set(identities(home.address, home.lat, home.lng, home.rent, home.image))
    furniture = home.furnishing or rental_text.furnishing(home.description)
    flags = set(intelligence.detect_red_flags(home.description))
    target = area(home.floor_area_m2)
    same_size, rents = [], []
    for row in rows:
        if time.monotonic() >= deadline:
            return None  # don't report a median from a partially processed sample
        if math.hypot((row["lat"] - home.lat) * 111.2, (row["lng"] - home.lng) * km_lon) > RADIUS_KM:
            continue
        result = _peer(row, home, furniture, flags)
        if result is None:
            continue
        size, image = result
        if size and target and abs(size - target) > 0.2 * target:
            continue
        tokens = set(identities(row["address"], row["lat"], row["lng"], row["rent"], image))
        if not tokens or used.intersection(tokens):
            continue
        used.update(tokens)
        rents.append(row["rent"])
        if size and target:
            same_size.append(row["rent"])
    sized = len(same_size) >= MIN_PEERS
    sample = same_size if sized else rents
    if len(sample) < MIN_PEERS or len(set(sample)) < 3:
        return None
    return Comparison(statistics.median(sample), len(sample), sized)


def comparisons(listings, now=None):
    if not listings:
        return {}
    now = now or dt.datetime.now(dt.timezone.utc)
    deadline = time.monotonic() + SAMPLE_SECONDS
    out = {}
    try:
        with factsdb.read_only(localdb.state_dir() / "pisobot.db") as db:
            for home in listings:
                if time.monotonic() >= deadline:
                    break
                out[home.key] = _compare(db, home, now, deadline)
    except Exception as ex:
        log.warning("Local comparisons unavailable (%s)", type(ex).__name__)
    return out


def assess(home, comparison=None, move_mismatch=False, today=None):
    """A fit score, not a probability of securing the flat. Missing space is neutral."""
    today = today or dt.date.today()
    total = home.monthly_cost + (home.commute_cost_monthly or 0)
    # £100/month, 10 m² or 12½ minutes are each worth five points, within the hard limits.
    score = 62 + max(-12, min(15, (ranking.cost_scale(home) - total) / 20))
    if home.commute_friction is not None:
        score += (config.MAX_TRAVEL_MINUTES - home.commute_friction) * 0.4
    if home.crime_score is not None:
        score += 6 * (1 - home.crime_score / max(1, config.MAX_CRIME_SCORE))
    score += 4 * min(2, max(0, home.bedrooms - config.MIN_BEDROOMS))
    if home.match_score is not None:
        score += (home.match_score - 50) / 10
    size = area(home.floor_area_m2)
    reference = 32 if home.studio else 40 + 12 * max(0, home.bedrooms - 1)
    reasons = []
    if size:
        score += max(-8, min(10, (size - reference) / 2))
        if size >= reference + 5:
            reasons.append("extra space")
    if home.travel_minutes is not None and home.changes == 0 and home.travel_minutes <= 30:
        reasons.append("direct in 30 min or less")
    if any("Balcony" in t or "Terrace" in t for t in home.feature_tags):
        score += 2
        reasons.append("outdoor space")
    if affordable_scheme(home):
        reasons.append("check scheme eligibility")
    suspicious = bool(home.rent and home.rent < 300)
    if comparison:
        discount = 1 - home.rent / comparison.median
        suspicious = suspicious or discount >= 0.35
        if suspicious:
            reasons.insert(0, "unusually cheap: verify details")
        else:
            score += max(-6, min(8, discount * (60 if comparison.similar_size else 30)))
    score -= 8 * len(home.red_flags) + 8 * int(move_mismatch)
    score -= 2 * int(home.commute_cost_monthly is None)
    fit = max(0, min(100, round(score)))
    updated = listing_date(home)
    stale = bool(updated and str(updated)[:10] < (today - dt.timedelta(days=2)).isoformat())
    doubtful = (not home.rent or home.travel_minutes is None or home.crime_score is None or "location" in home.estimated
                or home.red_flags or home.check_notes or suspicious or move_mismatch
                or home.address.startswith("OpenRent #"))
    priority = fit >= TOP_FIT and not doubtful and not stale
    return Assessment(fit, priority, comparison, tuple(reasons[:2]))


def priority(home):
    result = getattr(home, "opportunity", None)
    return bool(result and result.priority and not home.other_portal)


def line(home):
    result = home.opportunity
    parts = [f"Fit {result.fit}/100", *result.reasons]
    comp = result.comparison
    if comp:
        diff = round(100 * (home.rent / comp.median - 1))
        relative = f"{abs(diff)}% {'below' if diff < 0 else 'above'}" if diff else "near"
        size = ", similar size" if comp.similar_size else ", size not matched"
        parts.append(f"{relative} £{comp.median:,.0f} median · {comp.count} nearby asks (capped sample{size})")
    return " · ".join(parts)
