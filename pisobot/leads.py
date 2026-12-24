"""First-look leads from user-supplied text or a dedicated, read-only Maildir.

No links, subject, sender name, message contents or attachments are forwarded. An email
is a reason to check the inbox, never a verified portal match or a change to seen state.
"""
import hashlib
import json
import os
import re
import stat
import time
from email import policy
from email.parser import BytesParser
from pathlib import Path

from . import models, rental_text, tracker, users
from .sources import money, text as plain_text

MAX_BYTES = 256 * 1024
PRICE = re.compile(r"£\s*(\d[\d,]*(?:\.\d{1,2})?)\s*(pcm|per (?:calendar )?month|/month|pw|per week|/week)\b", re.I)
BED = re.compile(r"\b([1-9]|one|two|three|four|five)[\s-]*bed(?:room)?s?\b", re.I)
WORDS = ("zero", "one", "two", "three", "four", "five")
SCHEME = re.compile(r"\b(?:(?:London|key worker) Living Rent|intermediate rent|rent to buy|discount(?:ed)? market rent)\b", re.I)
DOMAINS = ("lqhomes.com", "peabodynewhomes.co.uk", "homesforwestminster.co.uk", "sharetobuy.com", "mtvh.co.uk",
           "foxtons.co.uk", "dexters.co.uk", "zoopla.co.uk")


def screen(text, person):
    """Return only unambiguous amounts and a London district. No URL following or geocoding."""
    text = " ".join(text.split())
    amounts = [(money(amount), rate.lower()) for amount, rate in PRICE.findall(text)]
    monthly = {p for p, unit in amounts if p and unit in ("pcm", "/month", "per month", "per calendar month")}
    prices = monthly or {round(p * 52 / 12, 2) for p, unit in amounts if p}
    beds = {int(b) if b.isdigit() else WORDS.index(b.lower()) for b in BED.findall(text)}
    districts = {code for code in re.findall(r"\b([A-Z]{1,2}\d[A-Z\d]?)(?:\s*\d[A-Z]{2})?\b", text.upper())
                 if code in models.LONDON_AREAS}
    if len(prices) != 1 or len(beds) != 1 or len(districts) != 1:
        return None
    rent, bedrooms, district = prices.pop(), beds.pop(), districts.pop()
    values = users.effective(person)
    scheme = SCHEME.search(text)
    if (not 0 < rent <= values["rent"] or bedrooms < values["beds"]
            or (rent < values["minrent"] and not (scheme and values["minrent"] == 1000))
            or (values["budget"] and rent > values["budget"])
            or rental_text.explicit_room_let(text) or rental_text.is_studio(text)
            or re.search(r"\b(?:short[- ]let|students? only|room only|let agreed)\b", text, re.I)):
        return None
    areas = values["areas"]
    if (models.in_districts(district, areas["exclude"])
            or areas["include"] and not models.in_districts(district, areas["include"])):
        return None
    kind = ("Scheme" if scheme else "Cancellation" if re.search(r"\bcancell?ation\b", text, re.I)
            else "Pre-market" if re.search(r"\b(?:off[- ]market|pre[- ]market|coming soon)\b", text, re.I) else "Rental")
    return (f"<b>{kind} lead · {district}</b> · {bedrooms} bed · £{rent:,.2f}/mo\n"
            "<i>Unverified. Check the original for bills, eligibility, commute and availability.</i>")


def _parse(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    addresses = message["From"].addresses
    if len(addresses) != 1:
        return None
    domain = addresses[0].domain.lower()
    allowed = DOMAINS + tuple(d.strip().lower() for d in os.environ.get("LEAD_DOMAINS", "").split(",") if d.strip())
    if not re.fullmatch(r"[a-z0-9.-]{3,100}", domain) or not any(domain == d or domain.endswith("." + d) for d in allowed):
        return None
    part = message.get_body(preferencelist=("plain", "html"))
    if not part or part.is_attachment():
        return None
    if part.get_content_charset():
        body = part.get_content()
    else:
        # Small plain-text alerts sometimes omit the charset. ASCII replacement loses the £.
        content = part.get_payload(decode=True)
        try:
            body = content.decode("utf-8")
        except UnicodeDecodeError:
            body = content.decode("cp1252", errors="replace")
    if part.get_content_type() == "text/html":
        body = plain_text(body)
    return domain, f"{message.get('Subject', '')} {body}"


def check(person, send, now=None):
    root = os.environ.get("LEAD_MAILDIR")
    if not root or not os.path.isabs(root) or not person.owner or users.current_chat() != users.owner_chat():
        return
    now = time.time() if now is None else now
    seen = json.loads(tracker.value("mail.leads", "[]"))
    entries = []
    with os.scandir(Path(root) / "new") as directory:
        for entry in directory:
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_BYTES and 0 <= now - info.st_mtime < 48 * 3600:
                entries.append((info.st_mtime_ns, entry.path))
    sent = 0
    for _, path in sorted(entries, reverse=True)[:30]:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                continue
            parsed = _parse(raw)
            if parsed is None:
                continue
            domain, text = parsed
            identity = hashlib.sha256((domain + "\n" + text).encode()).hexdigest()
            if identity in seen:
                continue
            summary = screen(text, person)
        except (OSError, ValueError, AttributeError, TypeError, LookupError, RecursionError):
            continue
        if summary:
            send(f"{summary}\nCheck the inbox · sender claims {domain}")
            seen.append(identity)
            tracker.put("mail.leads", json.dumps(seen[-128:]))
            sent += 1
            if sent >= 3:
                break
