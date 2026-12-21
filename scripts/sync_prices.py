"""Keep the website's room prices in line with Nightsbridge.

Reads each room's rate from the same availability service the public
Nightsbridge booking page uses (property 12320). It asks for one-night
stays starting tomorrow and steps forward until every room has a rate,
because a room that is booked on a date has no rate for it. It then works
out the per person per night rate for two people sharing and updates
index.html where the prices differ:

  - the price badge on each room card
  - the "From R..." figure in the facts strip
  - the per room range in the note under the room cards
  - the priceRange in the structured data for search engines

If Nightsbridge does not return every room with a sensible rate, the
script exits with an error and changes nothing, so the site keeps its
current prices.

Usage:
  python scripts/sync_prices.py            update index.html if needed
  python scripts/sync_prices.py --dry-run  only print what would change
  python scripts/sync_prices.py --date 2026-12-20   start looking from another date
"""

import argparse
import datetime as dt
import json
import re
import sys
import urllib.request
from pathlib import Path

BBID = 12320
API = f"https://www.nightsbridge.com/bridge/api/5.0/availability/{BBID}"
STEP_DAYS = 2      # how far to move forward between lookups
LOOKAHEAD_DAYS = 60
INDEX = Path(__file__).resolve().parent.parent / "index.html"

# Nightsbridge room type id -> room name as it appears in the card <h3>
ROOMS = {
    1: "Lagoon View",
    2: "The Heads",
    4: "Thesen Island",
    5: "Loerie",
    6: "Blue Waters",
    7: "Protea",
}

# Rates outside this range (per person per night) are treated as bad data
MIN_PP, MAX_PP = 150, 10000


def fetch_day(checkin):
    """Rates for a one-night stay from checkin, as {room name: {...}}."""
    checkout = checkin + dt.timedelta(days=1)
    body = json.dumps({
        "bbid": BBID,
        "startdate": checkin.isoformat(),
        "enddate": checkout.isoformat(),
        "nightsbridge": True,
        "bbrtid": 0,
        "rtgroupid": 0,
        "nbid": 0,
        "promocode": "",
    }).encode()
    req = urllib.request.Request(API, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "bbid": str(BBID),
        "User-Agent": "kingofkings.co.za price sync (daily)",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.load(resp)
    if not payload.get("success"):
        raise SystemExit(f"Nightsbridge returned an error: {payload.get('error')}")
    data = payload["data"]
    nights = data.get("nights") or 1

    rates = {}
    for room in data.get("roomtypes", []):
        name = ROOMS.get(room.get("rtid"))
        if not name:
            continue
        plan = next((m for m in room.get("mealplans", []) if m.get("defaultmealplan")), None)
        plan = plan or (room.get("mealplans") or [None])[0]
        if not plan or len(plan.get("rates", [])) < 2:
            continue
        # rates[i] is the total for i + 1 adults. When the room has a minimum
        # stay longer than the request, the total covers the minimum stay.
        stay = max(nights, room.get("minlos") or 1)
        per_room_night = plan["rates"][1] / stay
        rates[name] = {
            "pp": round(per_room_night / 2),
            "room": round(per_room_night),
            "date": checkin.isoformat(),
            "minstay": room.get("minlos") or 1,
        }
    return rates


def fetch_rates(start):
    """Earliest available rate for every room, looking up to LOOKAHEAD_DAYS ahead."""
    found = {}
    day = start
    last = start + dt.timedelta(days=LOOKAHEAD_DAYS)
    while day <= last and len(found) < len(ROOMS):
        for name, r in fetch_day(day).items():
            found.setdefault(name, r)
        day += dt.timedelta(days=STEP_DAYS)
    return found


def check(rates):
    missing = [n for n in ROOMS.values() if n not in rates]
    if missing:
        raise SystemExit(f"Not changing anything: no rate in the next {LOOKAHEAD_DAYS} days for {', '.join(missing)}")
    bad = {n: r["pp"] for n, r in rates.items() if not MIN_PP <= r["pp"] <= MAX_PP}
    if bad:
        raise SystemExit(f"Not changing anything: rates look wrong {bad}")


def rand(n):
    # Matches the site's existing style: R800, R1600
    return f"R{n}"


def apply(html, rates):
    changes = []

    for name, r in rates.items():
        heading = f"<h3>{name}</h3>"
        h = html.find(heading)
        if h == -1:
            raise SystemExit(f"Not changing anything: no room card for {name}")
        start = html.rfind('<article class="room-card', 0, h)
        segment = html[start:h]
        m = re.search(r'(<span class="room-price">(?:From )?<strong>)R(\d+)(</strong>)', segment)
        if not m:
            raise SystemExit(f"Not changing anything: no price badge for {name}")
        old = int(m.group(2))
        if old != r["pp"]:
            changes.append(f"{name}: R{old} -> R{r['pp']} pp")
            segment = segment[:m.start()] + f"{m.group(1)}{rand(r['pp'])}{m.group(3)}" + segment[m.end():]
            html = html[:start] + segment + html[h:]

    low_pp = min(r["pp"] for r in rates.values())
    low_room = min(r["room"] for r in rates.values())
    high_room = max(r["room"] for r in rates.values())
    room_range = f"{rand(low_room)} to {rand(high_room)} per room per night"

    replacements = [
        (r'(<span class="fact-value">From )R\d+(</span>)', rf"\g<1>{rand(low_pp)}\g<2>", "From price"),
        (r'("priceRange": ")[^"]*(")', rf"\g<1>{room_range}\g<2>", "priceRange"),
        (r'<p class="rooms-note">[^<]*</p>',
         '<p class="rooms-note">Prices are per person per night, sharing, for each '
         f"room's next available night ({room_range}). Rates rise in peak season, "
         'so check live availability on our booking page.</p>', "rooms note"),
    ]
    for pattern, repl, label in replacements:
        new_html, n = re.subn(pattern, repl, html, count=1)
        if n != 1:
            raise SystemExit(f"Not changing anything: could not find the {label}")
        if new_html != html:
            changes.append(f"{label} updated")
        html = new_html

    return html, changes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--date", help="check-in date YYYY-MM-DD (default: tomorrow)")
    args = ap.parse_args()

    start = dt.date.fromisoformat(args.date) if args.date else dt.date.today() + dt.timedelta(days=1)
    rates = fetch_rates(start)
    check(rates)

    print(f"Nightsbridge rates, earliest bookable night from {start}:")
    for name in ROOMS.values():
        r = rates[name]
        print(f"  {name:<14} R{r['pp']} pp  (R{r['room']} per room per night, "
              f"night of {r['date']}, minimum stay {r['minstay']})")

    html = INDEX.read_text(encoding="utf-8")
    new_html, changes = apply(html, rates)
    if not changes:
        print("Website prices already match. Nothing to change.")
        return
    print("Changes:")
    for c in changes:
        print("  " + c)
    if args.dry_run:
        print("Dry run: index.html not changed.")
        return
    INDEX.write_text(new_html, encoding="utf-8", newline="")
    print("index.html updated.")


if __name__ == "__main__":
    main()
