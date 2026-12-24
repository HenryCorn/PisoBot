"""On-demand London rental reports. Read only this person's decisions and pipeline."""
from collections import Counter, defaultdict
import datetime as dt
import html
import json
import statistics

from . import factsdb, localdb, models, opportunity, prefs, tracker, users
from .sources import affordable_scheme, restore


def _matches(person, now):
    from .main import settings_key
    cutoff = (now - dt.timedelta(days=14)).isoformat()
    path = localdb.state_dir() / "pisobot.db"
    if not path.exists():
        return []
    choices = prefs.load()
    matches = []
    with factsdb.read_only(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='verdicts'").fetchone():
            return []
        rows = db.execute(
            "SELECT a.key,a.data,a.first_seen,a.last_seen,v.rent,v.travel_minutes,v.all_in FROM adverts a "
            "JOIN verdicts v ON a.key=v.key WHERE v.chat_id=? AND v.settings=? AND v.outcome='matched' "
            "AND a.status='active' AND a.last_seen>=? AND v.updated_at>=? AND v.rent>0 AND v.travel_minutes IS NOT NULL "
            "ORDER BY a.first_seen DESC LIMIT 1000", (person.chat_id, settings_key(person), cutoff, cutoff))
        for row in rows:
            listing = restore(json.loads(row["data"]))
            if prefs.is_hidden(choices, listing):
                continue
            events = db.execute("SELECT at,status,rent FROM observations WHERE key=? ORDER BY id DESC LIMIT 12",
                                (row["key"],)).fetchall()
            returned = next((a["at"] for a, b in zip(events, events[1:])
                             if a["status"] == "active" and b["status"] == "unseen" and a["at"] >= cutoff), None)
            cut = (events[0]["at"] if len(events) > 1 and events[0]["at"] >= cutoff
                   and (events[1]["rent"] or 0) > row["rent"] else None)
            matches.append({"home": listing, "first": row["first_seen"],
                            "rent": row["rent"], "minutes": row["travel_minutes"], "total": row["all_in"],
                            "returned": returned, "cut": cut})
    return matches


def _booked(row):
    return bool(row and (row["viewing_at"] or row["stage"] in ("viewed", "offer", "won")))


def _edge(rows, pipeline, now):
    from .main import load_seen
    cutoff = (now.astimezone(tracker.LONDON) - dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M")
    leads = {k: item["lead"] for k, item in load_seen().items() if item.get("lead") and item["first"] >= cutoff}
    booked = sum(_booked(pipeline.get(k)) for k in leads)
    lines = ["<b>Your viewing results · 30 days</b>"]
    if leads:
        top = [k for k, lead in leads.items() if lead["priority"]]
        contacted = sum(k in pipeline and (pipeline[k]["stage"] != "lost" or _booked(pipeline[k])) for k in leads)
        lines.append(f"{len(leads)} new alerts → {contacted} in progress or viewed → {booked} booked or viewed "
                     f"· {booked * 10 / len(leads):.1f} per 10 alerts")
        lines.append(f"Priority: {sum(_booked(pipeline.get(k)) for k in top)} booked from {len(top)}"
                     f" · wide radar: {sum(lead['via'] == 'radar' for lead in leads.values())} alerts")
    else:
        lines.append("New alerts will appear here. Record bookings in /pipeline.")
    lines.append("\n<b>Where your search works · 14 days</b>")
    districts = defaultdict(list)
    for row in rows:
        code = row["home"].outcode
        if code:
            districts[code].append(row)
    areas = []
    for code, group in districts.items():
        if len(group) < 2:
            continue
        rent = statistics.median(r["rent"] for r in group)
        travel = statistics.median(r["minutes"] for r in group)
        costs = [r["total"] for r in group if r["total"]]
        total = statistics.median(costs) if costs else None
        areas.append(((total or rent) + 8 * travel, code, rent, total, travel, len(group)))
    for _, code, rent, total, travel, count in sorted(areas)[:7]:
        name = models.LONDON_AREAS.get(code, "")
        bills = f" (~£{total:,.0f} with bills)" if total else ""
        group = districts[code]
        example = min(group, key=lambda r: (r["total"] or r["rent"]) + 8 * r["minutes"])
        url = example["home"].url
        label = html.escape(f"{code} {name}".strip())
        if url and url.startswith("https://"):
            label = f'<a href="{html.escape(url, quote=True)}">{label}</a>'
        stops = Counter(leads.get(r["home"].key, {}).get("station") for r in group)
        stops.pop(None, None)
        stop = f" · via {html.escape(stops.most_common(1)[0][0][:40])}" if stops else ""
        lines.append(f"• <b>{label}</b> · £{rent:,.0f}{bills} · {travel:.0f} min · {count} ads{stop}")
    if not areas:
        lines.append("Waiting for at least two matches in a district.")
    lines.append("<i>Medians of matching ads, ranked by monthly cost + £8 per commute minute. "
                 "Links open example ads; stops are from recent alerts. Check availability.</i>\n/agents · /leads · /ready")
    return "\n".join(lines)


def _agents(rows, pipeline):
    offices = defaultdict(list)
    syndications = defaultdict(list)
    for row in rows:
        home = row["home"]
        if home.agent:
            offices[" ".join(home.agent.split())[:80]].append(row)
        if home.lat is not None and home.lng is not None:
            for token in opportunity.identities(home.address, home.lat, home.lng, row["rent"], home.image):
                syndications[(token, home.bedrooms)].append(row)
    first = set()
    for group in syndications.values():
        if len({r["home"].source for r in group}) < 2:
            continue
        ordered = sorted(group, key=lambda r: r["first"])
        if ordered[0]["first"] < ordered[1]["first"]:
            first.add(ordered[0]["home"].key)
    ranked = []
    for office, group in offices.items():
        keys = {row["home"].key for row in group}
        bookings = sum(_booked(pipeline.get(k)) for k in keys)
        early = len(keys & first)
        returns = sum(bool(row["returned"]) for row in group)
        ranked.append((-bookings, -early, -len(keys), office, returns))
    lines = ["<b>Letting offices · your matching ads, 14 days</b>"]
    for bookings, early, count, office, returns in sorted(ranked)[:10]:
        lines.append(f"• <b>{html.escape(office)}</b> · {-count} matches · {-bookings} viewings"
                     f" · {-early} first seen · {returns} relisted")
    if not ranked:
        lines.append("No matching adverts naming an agent yet.")
    lines.append("\n<i>First seen = we saw this office before a likely cross-portal copy, not proof of first publication. "
                 "Relisted means seen again after two missed sweeps.</i>\n"
                 "Ask the leading offices about new instructions and cancelled viewing slots before they advertise.")
    return "\n".join(lines)


def _leads(rows):
    lines = ["<b>Second chances and affordable rents · 14 days</b>"]
    candidates = []
    for row in rows:
        home = row["home"]
        label = ("Seen again" if row["returned"] else "Price cut" if row["cut"] else
                 home.scheme if affordable_scheme(home) else
                 "Sneak Peek" if home.source == "fx" and "Sneak Peek" in home.description else None)
        if label and home.url.startswith("https://"):
            when = row["returned"] or row["cut"] or row["first"]
            candidates.append((when, f'• {label}: <a href="{html.escape(home.url, quote=True)}">'
                                     f'{html.escape(home.address[:55])}</a> · £{row["rent"]:,.0f} · {row["minutes"]} min'))
    lines.extend(text for _, text in sorted(candidates, reverse=True)[:8])
    if not candidates:
        lines.append("No matching returns, cuts or scheme homes in the recent archive.")
    lines.append("<i>Seen again after two missed sweeps does not confirm a cancelled tenancy. Check availability.</i>")
    lines.append('\n<b>Register for new releases</b>\n'
                 '• <a href="https://www.london.gov.uk/programmes-strategies/housing-and-land/buying-and-owning-home/'
                 'london-living-rent">London Living Rent and Homes for Londoners</a>\n'
                 '• <a href="https://www.westminstercommunityhomes.org.uk/affordable-rent">Homes for Westminster</a>'
                 ' · check live/work priority\n'
                 '• <a href="https://www.peabodynewhomes.co.uk/">Peabody New Homes</a> · London Living Rent\n'
                 'Check income, ownership, household and local connection rules with the provider. '
                 'PisoBot never registers or applies for you.')
    return "\n".join(lines)


def report(command, person, now=None):
    now = now or tracker.now()
    with users.use(person):
        rows = _matches(person, now)
        if command == "/leads":
            return _leads(rows)
        pipeline = {r["key"]: r for r in tracker.rows()}
        return _agents(rows, pipeline) if command == "/agents" else _edge(rows, pipeline, now)
