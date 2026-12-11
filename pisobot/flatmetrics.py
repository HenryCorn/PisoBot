"""Low-volume per-flat events for the watcher's Loki stream."""
import datetime as dt
import json
import math
import re
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from . import metrics, models

REFRESH_SECONDS = 3600
_EVENTS = {}
_LOCK = threading.Lock()


def _number(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _url(value):
    try:
        parts = urlsplit(str(value or ""))
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            return None
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        return None


def _first_seen(value, fallback):
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T[0-9:.+-]+Z?)?", value):
        return value
    return fallback


def _record(listing, user, status, first_seen):
    district = str(getattr(listing, "outcode", "") or "").upper()
    if not re.fullmatch(r"[A-Z]{1,2}\d[A-Z\d]?", district):
        district = ""
    source = str(getattr(listing, "source", "") or "")
    if source not in {"rm", "otmr", "orent", "stbr", "lqr", "sr", "fx", "gt", "dx",
                      "stb", "lq", "nhg", "otm", "zp"}:
        source = "other"
    key = str(getattr(listing, "key", "") or "")
    if not key or len(key) > 128:
        return None
    return {
        "id": key,
        "source": source,
        "lat": _number(getattr(listing, "lat", None)),
        "lon": _number(getattr(listing, "lng", None)),
        "rent_pcm": _number(getattr(listing, "rent", None)),
        "all_in_pcm": _number(getattr(listing, "monthly_cost", None)),
        "beds": getattr(listing, "bedrooms", None),
        "postcode_district": district,
        "area": (getattr(listing, "area_name", "") or "")[:48],
        "travel_min": getattr(listing, "travel_minutes", None),
        "crime": getattr(listing, "crime_score", None),
        "first_seen": first_seen,
        "status": status,
        "user": user,
        "url": _url(getattr(listing, "url", None)),
        "current": True,
    }


def emit(user, records, now=None):
    """Emit one complete current snapshot per user at most once an hour."""
    now = time.time() if now is None else float(now)
    current = {row["id"]: row for row in records if row and row.get("id")}
    with _LOCK:
        state = _EVENTS.get(user, {"snapshot": {}, "last_emit": None})
        previous = state["snapshot"]
        due = state["last_emit"] is None or now - state["last_emit"] >= REFRESH_SECONDS
        if not due or (not current and not previous):
            return
        rows = list(current.values())
        rows.extend({**previous[key], "current": False} for key in previous.keys() - current.keys())
        for row in sorted(rows, key=lambda item: item["id"]):
            print("FLAT " + json.dumps(row, ensure_ascii=True, sort_keys=True,
                                       separators=(",", ":"), allow_nan=False), flush=True)
        _EVENTS[user] = {"snapshot": current, "last_emit": now}


def record_cycle(person, matches, hidden, saved_keys, new_keys, seen, funnel, emit_events=True, now=None):
    """Build per-person aggregates and emit safe listing records for the current cycle."""
    user = metrics.user_label(person)
    now_epoch = time.time() if now is None else float(now)
    now_iso = dt.datetime.fromtimestamp(now_epoch, dt.timezone.utc).isoformat(timespec="seconds")
    hidden_keys = {listing.key for listing in hidden}
    records = []
    for listing in sorted([*matches, *hidden], key=lambda item: item.key):
        if listing.key in hidden_keys:
            status = "hidden-excluded"
        elif listing.key in saved_keys:
            status = "saved"
        elif listing.key in new_keys:
            status = "new"
        else:
            status = "seen"
        first = (seen.get(listing.key) or {}).get("first") or now_iso
        row = _record(listing, user, status, _first_seen(first, now_iso))
        if row:
            records.append(row)
    if emit_events:
        emit(user, records, now_epoch)

    districts = {}
    rents = []
    for listing in matches:
        district = str(getattr(listing, "outcode", "") or "").upper()
        if district not in models.LONDON_AREAS:
            district = "other"
        districts[district] = districts.get(district, 0) + 1
        rent = _number(getattr(listing, "rent", None))
        if rent is not None and rent >= 0:
            rents.append(rent)
    funnel_counts = {}
    for source, values in funnel.items():
        rejected = values.get("rejected", {})
        if rejected:
            funnel_counts[source] = dict(rejected)
    return {
        "districts": districts,
        "rents": rents,
        "new": sum(listing.key in new_keys for listing in matches),
        "funnel": funnel_counts,
    }


def _reset_state():
    """Reset the process-local throttle for isolated tests."""
    with _LOCK:
        _EVENTS.clear()
