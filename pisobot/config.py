"""Search criteria. Every value can be overridden with an environment variable of the same name."""
import os


def _load_dotenv(path=os.path.join(os.path.dirname(__file__), "..", ".env")):
    """Local secrets (e.g. DECODO_AUTH_TOKEN) from a git-ignored .env; real env vars win."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return
    for line in lines:
        name, sep, value = line.strip().partition("=")
        if sep and name and not name.startswith("#"):
            os.environ.setdefault(name.strip(), value.strip().strip("'\""))


_load_dotenv()


def rental_edge():
    return os.environ.get("STORAGE") == "local" and os.environ.get("RENTAL_EDGE", "1") == "1"


def _env(name, default, cast=float):
    raw = os.environ.get(name)
    return cast(raw) if raw not in (None, "") else default


# Target: Oxford Circus station
TARGET_NAME = "Oxford Circus"
TARGET_LAT = 51.5152
TARGET_LNG = -0.1419

# Hard filters
MAX_MONTHLY_COST = _env("MAX_MONTHLY_COST", 1600)   # shared ownership: mortgage + rent + service charge
# Private rentals: the hard limit is the ADVERTISED monthly rent. Bills are estimated and shown;
# they only limit a search when a person sets an all-in cap (users.py "budget"), off by default.
MAX_RENT = _env("MAX_RENT", 1600)
MAX_ALL_IN = _env("MAX_ALL_IN", None)
MAX_DEPOSIT = _env("MAX_DEPOSIT", 20000)
PREFERRED_DEPOSIT = _env("PREFERRED_DEPOSIT", 10000)
MIN_BEDROOMS = _env("MIN_BEDROOMS", 1, int)
MAX_TRAVEL_MINUTES = _env("MAX_TRAVEL_MINUTES", 40, int)
SEARCH_RADIUS_KM = _env("SEARCH_RADIUS_KM", 12)     # cheap pre-filter before calling TfL

# "Safety" crimes (violence, robbery, burglary, theft from person, weapons, arson/damage,
# drugs, public order) per month within CRIME_RADIUS_M. London town centres are 150-250,
# quiet residential pockets 30-90.
MAX_CRIME_SCORE = _env("MAX_CRIME_SCORE", 120, int)
CRIME_RADIUS_M = _env("CRIME_RADIUS_M", 500, int)

# Mortgage assumptions used to recompute monthly costs consistently across sources
MORTGAGE_RATE = _env("MORTGAGE_RATE", 5.0)          # % per year
MORTGAGE_YEARS = _env("MORTGAGE_YEARS", 30, int)
# Used only when a source does not publish rent / service charge
SO_RENT_RATE = _env("SO_RENT_RATE", 2.75)           # % per year on the unowned share
DEFAULT_SERVICE_CHARGE = _env("DEFAULT_SERVICE_CHARGE", 250)
# Conservative full-value floor when a listing doesn't state its share %
MIN_FULL_VALUE_BY_BEDS = {1: 350000, 2: 450000, 3: 550000}

# Private rentals (Rightmove / OnTheMarket / Zoopla lettings) run only on demand: /rentals in
# Telegram (main.py --rentals). Portals block cloud runners, so they go through Decodo when
# DECODO_AUTH_TOKEN is set (~25 pages per search plus details pages for new candidates; the free
# plan is 2,000 requests). A repeat /rentals within RENT_REFRESH_HOURS reuses the last search.
# Utilities (energy + water + broadband) when the advert does not include bills. Council tax is
# estimated separately from the advert's band (council_tax.py); band C in the London-wide average
# (about £153) plus this stays near the old flat £280 total.
RENT_BILLS_ESTIMATE = _env("RENT_BILLS_ESTIMATE", 130)
# Legacy flat council tax figure, kept only to recognise detail-cache entries written before
# council tax was derived from the band (sources/openrent.py).
RENT_COUNCIL_TAX_ESTIMATE = _env("RENT_COUNCIL_TAX_ESTIMATE", 150)
RENT_MIN = _env("RENT_MIN", 1000)   # cheaper "1 bed" lets in zones 1-3 are rooms in shared houses
RENT_MIN_AREA_M2 = _env("RENT_MIN_AREA_M2", 30)  # London Plan 1-bed minimum is 37 m²; smaller = room/bedsit
RENT_DEPOSIT_WEEKS = 5                                  # Tenant Fees Act cap below £50k/yr rent
RENT_SEARCH_MILES = _env("RENT_SEARCH_MILES", 5)       # portals accept 1/3/5/10/15 miles
RENT_REFRESH_HOURS = _env("RENT_REFRESH_HOURS", 2)
RENT_REFRESH_MINUTES = _env("RENT_REFRESH_MINUTES", RENT_REFRESH_HOURS * 60)
RENT_MAX_PAGES = _env("RENT_MAX_PAGES", 20, int)
WATCH_INTERVAL_MIN = _env("WATCH_INTERVAL_MIN", 15)
WATCH_PEAK_INTERVAL_MIN = _env("WATCH_PEAK_INTERVAL_MIN", None)         # Mon-Sat 08:00-19:00 UK; auto ~2/3 of base when unset
WATCH_OFFPEAK_INTERVAL_MIN = _env("WATCH_OFFPEAK_INTERVAL_MIN", None)   # 23:00-07:00 UK; auto ~1.6x base when unset
WATCH_FAILURE_LIMIT = _env("WATCH_FAILURE_LIMIT", 3, int)
WATCH_SOURCES = os.environ.get("WATCH_SOURCES", "rm,otmr,orent")
# VPS deep sweep (sweep.py): a full crawl of Rightmove and OnTheMarket lettings, sliced into price
# bands, run in short resumable slices inside the watcher. DEEP_SWEEP_HOURS=0 disables it.
DEEP_SWEEP_MILES = _env("DEEP_SWEEP_MILES", 10)
DEEP_SWEEP_HOURS = _env("DEEP_SWEEP_HOURS", 12)
DEEP_SWEEP_MAX_REQUESTS = _env("DEEP_SWEEP_MAX_REQUESTS", 150, int)   # portal requests per source per sweep
DEEP_SWEEP_STEP_SECONDS = _env("DEEP_SWEEP_STEP_SECONDS", 120)         # per cycle: half crawling, half judging
DEEP_SWEEP_RENT_MARGIN = 1.10      # sweep up to this multiple of the highest rent cap

# "Best" ranking for the report: each term is scaled 0-1 against its cap, lower is better
RANK_WEIGHTS = {"cost": 0.45, "travel": 0.30, "crime": 0.25}
RANK_DEPOSIT_PENALTY = 0.10     # deposit above PREFERRED_DEPOSIT
RANK_ESTIMATE_PENALTY = 0.05    # some costs were estimated, not published
RANK_EXTRA_BED_BONUS = 0.05     # per bedroom above MIN_BEDROOMS
REPORT_TOP_N = _env("REPORT_TOP_N", 10, int)
REPORT_MAX_PER_DEVELOPMENT = 2  # keep the top 10 varied (no 10 plots of one building)

# Per-person search preferences (users.py PARAMS; a person's /set values override these during their run).
# The defaults are today's behaviour.
STUDIO_MIN_AREA = None      # None: no studios; 0: studios of any size; >0: only with a published area >= this (m2)
FURNISHED = "any"           # any | furnished | unfurnished (applied only when the advert states it)
MAX_WALK_MINUTES = None     # max walk to the first station or stop; None: no limit
MAX_CHANGES = None          # max changes on the commute; None: no limit
AREAS_EXCLUDE = ()          # postcode districts that never match, e.g. ("N7", "SE15")
AREAS_INCLUDE = ()          # if non-empty, only these districts match
# Optional language-model reading of rental adverts (extract.py). Off unless ANTHROPIC_API_KEY is set
# (and STORAGE=local); on any error the keyword rules decide exactly as before.
EXTRACT_MODEL = os.environ.get("EXTRACT_MODEL", "claude-haiku-5-5")
EXTRACT_DAILY_LIMIT = _env("EXTRACT_DAILY_LIMIT", 400, int)   # API requests per UTC day, cached results are free
FLOORPLAN_DAILY_LIMIT = _env("FLOORPLAN_DAILY_LIMIT", 60, int)  # floorplan images read by the model per UTC day (floorplan.py)
FLOORPLAN_DAILY_DOWNLOADS = _env("FLOORPLAN_DAILY_DOWNLOADS", 150, int)  # image downloads attempted for reading, per UTC day
EXTRACT_TIMEOUT_S = _env("EXTRACT_TIMEOUT_S", 20)
EXTRACT_MAX_TOKENS = _env("EXTRACT_MAX_TOKENS", 2500, int)    # includes any thinking at low effort

MAX_ALERTS_PER_RUN = _env("MAX_ALERTS_PER_RUN", 40, int)
PRICE_DROP_ALERT = _env("PRICE_DROP_ALERT", 25)     # re-alert when monthly cost falls by this much

# Warnings shown on listings
HIGH_SERVICE_CHARGE = 250       # £/month; strictly greater triggers a warning
SHORT_LEASE_YEARS = 90

# Notifications between these UK hours are delivered silently
QUIET_HOURS = (22, 7)

# Interactive map published with GitHub Pages from /docs
MAP_URL = os.environ.get("MAP_URL", "" if os.environ.get("STORAGE") == "local"
                        else "https://henrycorn.github.io/PisoBot/")

EXCLUDE_KEYWORDS = [
    "studio", "over 55", "over-55", "over 55s", "older person", "retirement",
    "room in", "flat share", "flatshare", "house share", "houseshare", "auction",
    "coming soon", "under offer", "sold stc", "sstc", "reserved",
    "short let", "short-let", "holiday let", "students only", "student accommodation",
    "room only", "shared house", "shared flat", "multiple occupation", "room to rent", "double room",
    "single room", "sharing with", "shared kitchen", "shared bathroom", "communal bathroom",
    "short term let",
    "sheltered", "care staff", "extra care", "warden", "over 60", "aged 60", "aged 55",
]
# Optional facts about an alerted home (facts.py) are delivered AFTER the alert by a supervised post-cycle step; there is no
# optional work in the alert path. FACTS_STEP_SECONDS (env) bounds one step.
