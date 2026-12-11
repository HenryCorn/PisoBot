"""Prometheus textfile metrics for the rental watcher."""
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading

from .models import LONDON_AREAS


METRICS_ENV = "PISOBOT_METRICS_DIR"
_SOURCES = frozenset({"rm", "otmr", "orent", "stbr", "lqr", "sr", "fx", "gt", "dx"})
_REASONS = frozenset({
    "all_in_cap", "area_excluded", "area_outside", "beds", "changes", "cost", "crime",
    "deferred", "details", "duplicate", "duplicate_id", "enrichment", "furnishing", "hidden",
    "keywords", "min_rent", "no location", "rent_cap", "studio", "studio_area", "too far",
    "travel", "walk",
})


def user_label(person):
    """Use only the configured label, never a Telegram chat ID."""
    label = str(getattr(person, "name", "") or "").strip()[:64]
    return label or ("owner" if getattr(person, "owner", False) else "unlabelled")


def _escape_label(value):
    return (str(value).replace("\r", " ").replace("\\", "\\\\")
            .replace("\n", "\\n").replace('"', '\\"'))


def _number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("metric values must be finite")
    return format(number, ".9g")


def _quantile(values, q):
    values = sorted(float(value) for value in values)
    if not values:
        return None
    pos = (len(values) - 1) * q
    low = math.floor(pos)
    high = math.ceil(pos)
    return values[low] + (values[high] - values[low]) * (pos - low)


def _district(value):
    value = str(value).upper()
    return value if re.fullmatch(r"[A-Z]{1,2}\d[A-Z\d]?", value) and value in LONDON_AREAS else "other"


def _source(value):
    value = str(value)
    return value if value in _SOURCES else "other"


def _reason(value):
    value = str(value)
    return value if value in _REASONS else "other"


def build_sha():
    root = Path(__file__).resolve().parents[1]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"], cwd=root,
            check=True, capture_output=True, text=True, timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = result.stdout.strip()
    return sha if re.fullmatch(r"[0-9a-f]{7,40}", sha) else None


def render(snapshot, sha=None):
    lines = [
        "# HELP pisobot_cycle_last_success_timestamp_seconds Unix timestamp of the last successful rental cycle.",
        "# TYPE pisobot_cycle_last_success_timestamp_seconds gauge",
        f"pisobot_cycle_last_success_timestamp_seconds {_number(snapshot['last_success'])}",
        "# HELP pisobot_cycle_last_run_timestamp_seconds Unix timestamp when the last rental cycle started.",
        "# TYPE pisobot_cycle_last_run_timestamp_seconds gauge",
        f"pisobot_cycle_last_run_timestamp_seconds {_number(snapshot['last_run'])}",
        "# HELP pisobot_cycle_duration_seconds Duration of the last rental cycle.",
        "# TYPE pisobot_cycle_duration_seconds gauge",
        f"pisobot_cycle_duration_seconds {_number(snapshot['duration'])}",
        "# HELP pisobot_cycle_success Whether the last rental cycle completed successfully.",
        "# TYPE pisobot_cycle_success gauge",
        f"pisobot_cycle_success {int(snapshot['success'])}",
        "# HELP pisobot_source_listings Listings returned by each source in the last rental cycle.",
        "# TYPE pisobot_source_listings gauge",
    ]
    for source, values in sorted(snapshot["sources"].items()):
        label = _escape_label(source)
        lines.append(f'pisobot_source_listings{{source="{label}"}} {int(values["listings"])}')
    lines.extend([
        "# HELP pisobot_source_failed Whether a source failed in the last rental cycle.",
        "# TYPE pisobot_source_failed gauge",
    ])
    for source, values in sorted(snapshot["sources"].items()):
        label = _escape_label(source)
        lines.append(f'pisobot_source_failed{{source="{label}"}} {int(values["failed"])}')
    lines.extend([
        "# HELP pisobot_source_duration_seconds Time spent fetching each source in the last rental cycle.",
        "# TYPE pisobot_source_duration_seconds gauge",
    ])
    for source, values in sorted(snapshot["sources"].items()):
        label = _escape_label(source)
        lines.append(f'pisobot_source_duration_seconds{{source="{label}"}} {_number(values["duration"])}')
    lines.extend([
        "# HELP pisobot_matches Matching listings for each configured person in the last rental cycle.",
        "# TYPE pisobot_matches gauge",
        "# HELP pisobot_alerts_sent_last_cycle Successful listing alerts in the last rental cycle.",
        "# TYPE pisobot_alerts_sent_last_cycle gauge",
    ])
    for label, values in sorted(snapshot["users"].items()):
        escaped = _escape_label(label)
        lines.append(f'pisobot_matches{{user="{escaped}"}} {int(values["matches"])}')
        lines.append(f'pisobot_alerts_sent_last_cycle{{user="{escaped}"}} {int(values["alerts"])}')
    lines.extend([
        "# HELP pisobot_matches_by_district Current visible matches grouped by postcode district.",
        "# TYPE pisobot_matches_by_district gauge",
    ])
    for label, values in sorted(snapshot["users"].items()):
        escaped = _escape_label(label)
        for district, count in sorted(values["districts"].items()):
            lines.append(f'pisobot_matches_by_district{{district="{district}",user="{escaped}"}} {count}')
    lines.extend([
        "# HELP pisobot_match_rent_pcm Current visible advertised rent quantiles in pounds per month.",
        "# TYPE pisobot_match_rent_pcm gauge",
    ])
    for label, values in sorted(snapshot["users"].items()):
        escaped = _escape_label(label)
        for quantile in (0.25, 0.5, 0.75):
            value = _quantile(values["rents"], quantile)
            if value is not None:
                lines.append(f'pisobot_match_rent_pcm{{quantile="{quantile:g}",user="{escaped}"}} {_number(value)}')
    lines.extend([
        "# HELP pisobot_new_matches_last_cycle Newly discovered visible matches in the last rental cycle.",
        "# TYPE pisobot_new_matches_last_cycle gauge",
    ])
    for label, values in sorted(snapshot["users"].items()):
        lines.append(f'pisobot_new_matches_last_cycle{{user="{_escape_label(label)}"}} {values["new"]}')
    lines.extend([
        "# HELP pisobot_funnel_rejected Rejected listings by source and filter reason across the last cycle.",
        "# TYPE pisobot_funnel_rejected gauge",
    ])
    for (source, reason), count in sorted(snapshot["funnel"].items()):
        lines.append(f'pisobot_funnel_rejected{{source="{source}",reason="{reason}"}} {count}')
    lines.extend([
        "# HELP pisobot_waf_mints_total WAF token mint attempts since watcher start.",
        "# TYPE pisobot_waf_mints_total counter",
        f"pisobot_waf_mints_total {int(snapshot['waf_mints_total'])}",
    ])
    if snapshot["waf_last_mint_success"] is not None:
        lines.extend([
            "# HELP pisobot_waf_last_mint_success Whether the last WAF token mint succeeded.",
            "# TYPE pisobot_waf_last_mint_success gauge",
            f"pisobot_waf_last_mint_success {int(snapshot['waf_last_mint_success'])}",
        ])
    lines.extend([
        "# HELP pisobot_telegram_listener_up Whether the Telegram polling listener is running.",
        "# TYPE pisobot_telegram_listener_up gauge",
        f"pisobot_telegram_listener_up {int(snapshot['listener_up'])}",
    ])
    if sha:
        lines.extend([
            "# HELP pisobot_build_info Build revision of the running checkout.",
            "# TYPE pisobot_build_info gauge",
            f'pisobot_build_info{{sha="{_escape_label(sha)}"}} 1',
        ])
    return "\n".join(lines) + "\n"


def atomic_write(directory, text):
    """Replace the textfile atomically, leaving it readable by the Alloy user."""
    fd, temporary = tempfile.mkstemp(prefix=".pisobot.prom.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, os.path.join(directory, "pisobot.prom"))
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


class Writer:
    def __init__(self):
        self._lock = threading.RLock()
        self._snapshot = {
            "last_success": 0.0,
            "last_run": 0.0,
            "duration": 0.0,
            "success": 0,
            "sources": {},
            "users": {},
            "funnel": {},
            "waf_mints_total": 0,
            "waf_last_mint_success": None,
            "listener_up": 0,
        }

    def record_cycle(self, started_at, duration, success, sources, users, waf_state):
        with self._lock:
            snapshot = self._snapshot
            snapshot["last_run"] = started_at
            snapshot["duration"] = duration
            snapshot["success"] = int(success)
            if success:
                snapshot["last_success"] = started_at + duration
            snapshot["sources"] = {
                name: {
                    "listings": int(values.get("listings", 0)),
                    "failed": int(bool(values.get("failed", False))),
                    "duration": float(values.get("duration", 0.0)),
                }
                for name, values in sources.items()
            }
            snapshot["users"] = {
                label: {
                    "matches": int(values.get("matches", 0)),
                    "alerts": int(values.get("alerts", 0)),
                    "districts": {
                        _district(district): int(count)
                        for district, count in values.get("districts", {}).items()
                    },
                    "rents": [
                        float(value) for value in values.get("rents", ())
                        if math.isfinite(float(value)) and float(value) >= 0
                    ],
                    "new": int(values.get("new", 0)),
                }
                for label, values in users.items()
            }
            funnel = {}
            for values in users.values():
                for source, source_values in values.get("funnel", {}).items():
                    source = _source(source)
                    reasons = source_values.get("rejected", {})
                    for reason, count in reasons.items():
                        key = (source, _reason(reason))
                        funnel[key] = funnel.get(key, 0) + max(0, int(count))
            snapshot["funnel"] = funnel
            snapshot["waf_mints_total"] = int(waf_state.get("mints_total", 0))
            snapshot["waf_last_mint_success"] = waf_state.get("last_mint_success")
            self._write_locked()

    def set_listener_up(self, up):
        with self._lock:
            self._snapshot["listener_up"] = int(bool(up))
            self._write_locked()

    def _write_locked(self):
        directory = os.environ.get(METRICS_ENV, "").strip()
        if not directory:
            return
        atomic_write(directory, render(self._snapshot, build_sha()))
