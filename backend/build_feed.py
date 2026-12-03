#!/usr/bin/env python3
"""Builds site/tee-times-<region>.json from clubs' public guest timesheet pages.

Polite by design: checks robots.txt, identifies itself, max 1 request/second per
host, and skips any course marked enabled=false in data/courses.json.

Usage:
  python backend/build_feed.py                      # build the feed for the next 7 days
  python backend/build_feed.py --calendar page.html     # test the calendar parser on a saved page
  python backend/build_feed.py --timesheet page.html --course moore-park --date 2026-11-07
"""
import argparse, collections, json, os, sys, threading, time, datetime as dt
import urllib.request, urllib.robotparser, urllib.error
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from urllib.parse import urlencode, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UA = os.environ.get("TEE_UA") or "TeeSheetBot/0.1 (+mailto:YOUR_EMAIL_HERE)"
DAYS = int(os.environ.get("TEE_DAYS", "7"))
MIN_GAP = 1.0  # seconds between requests to the same host
# Hosts that ask for more room. TeeItUp's API answers "too many requests" at one a second over three weeks of dates.
HOST_GAP = {"phx-api-be-east-1b.kenna.io": 3.0}
WORKERS = 24  # clubs read at the same time; each club's own site still gets at most one request per MIN_GAP
CAL_STEP = 6  # days shown on one MiClub calendar page
FAR_FEED = "tee-times-far.json"  # before the split by region; read once for carry-over, then removed
NEAR_FEED = "tee-times.json"
# Each region gets its own pair of feeds, so a visitor only downloads the times near them.
# A course without a "region" is in NSW & ACT.
REGIONS = ("nsw", "vic", "qld", "wa", "sa", "tas", "act", "nt")
def region_of(c):
    return c.get("region", "nsw")
def feed_name(region, far=False):
    return f"tee-times-far-{region}.json" if far else f"tee-times-{region}.json"
FAR_DAYS = int(os.environ.get("TEE_FAR_DAYS", "28"))  # how far ahead the far feed goes
FAR_HOURS = float(os.environ.get("TEE_FAR_HOURS", "6"))  # a club's later dates are read again once they're this old
KEEP_HOURS = 12  # how long a club's last good times stand in when its refresh fails
FAR_KEEP_HOURS = 36  # the same for dates more than a week ahead, which change slowly and are only rebuilt every few hours
# Time each run spends on later dates. The far feeds aren't rebuilt all at once: each run reads the
# clubs whose later dates are oldest, until this runs out, and the rest keep their last far times
# (for FAR_KEEP_HOURS). That spreads the work over many runs, so no single run gets near the job's
# time limit, and a new club or region just goes to the front of the queue.
FAR_MINUTES = float(os.environ.get("TEE_FAR_MINUTES", "8"))
# Platforms whose week ahead is read less often than every run, in minutes. TeeItUp's API allows
# only so many requests an hour, then asks us to stay away for an hour; reading it every 15 minutes
# kept it cutting us off. Its clubs are read once they're this old, oldest first.
NEAR_EVERY = {"teeitup": 60}
# When a host asks us to wait longer than a run can sit out, the wait is saved here and published
# with the feeds, so the next runs leave that host alone until the wait is over.
RESTING_FILE = "tee-times-resting.json"
# When clubs put up new times: each batch of RELEASE_MIN or more new times on one date, seen
# between two reads of that date, is logged here (site/releases.html shows each club's pattern).
RELEASES_FILE = "tee-times-releases.json"
RELEASE_MIN = 4  # fewer than this is usually a cancellation, not a release
RELEASE_KEEP_DAYS = 120
PEAKS_FILE = "tee-times-peaks.json"  # the most times each date had lately (see find_releases); losing it is harmless
PEAK_HOURS = 24  # times back within this long of being seen (a sheet that hid some for a while) aren't a release
# Some clubs' times already reach the end of the 4 weeks we read, so the day they put up a new date
# is past what we see. For those, each run also peeks at the few days just past their furthest
# date, up to BEYOND_DAYS ahead, so that day can be timed. What a peek finds isn't shown on the
# site; it's kept in BEYOND_FILE for the release log.
BEYOND_FILE = "tee-times-beyond.json"
BEYOND_DAYS = int(os.environ.get("TEE_BEYOND_DAYS", "60"))
PEEK_SPAN = 3  # days read past a club's furthest date
PEEK_MINUTES = float(os.environ.get("TEE_PEEK_MINUTES", "3"))  # time each run spends peeking
PEEK_PLATFORMS = ("miclub", "quick18", "golfnow")  # not TeeItUp, whose API already limits us

class OutOfTime(Exception):
    pass

_robots, _last = {}, {}
_stop_at = None  # set during the far rebuild: no new requests after this time

def load_robots(host):
    """Fetch robots.txt with our own identifying user agent. Returns (parser or None, reason, text)."""
    url = f"https://{host}/robots.txt"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            text = r.read().decode("utf-8", "replace")
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(text.splitlines())
        return rp, f"robots.txt read ({len(text)} bytes)", text
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            rp = urllib.robotparser.RobotFileParser()
            rp.parse([])
            return rp, f"no robots.txt (HTTP {e.code}), so nothing is disallowed", ""
        return None, f"robots.txt request returned HTTP {e.code}", ""
    except Exception as e:
        return None, f"could not read robots.txt ({type(e).__name__}: {e})", ""

def allowed(url):
    """Returns (ok, reason). When robots.txt can't be read we stay out, to be safe."""
    host = urlparse(url).netloc
    if host not in _robots:
        _robots[host] = load_robots(host)
    rp, reason, _ = _robots[host]
    if rp is None:
        return False, reason
    if rp.can_fetch(UA, url):
        return True, reason
    return False, "robots.txt disallows this path for our user agent"

_resting = {}  # host -> when its Retry-After ends, for waits longer than a run can sit out

def load_resting(now=None):
    """The waits still running from earlier runs (see RESTING_FILE)."""
    now = now or time.time()
    try:
        with open(os.path.join(ROOT, "site", RESTING_FILE)) as fh:
            saved = json.load(fh).get("until", {})
    except (OSError, ValueError, AttributeError):
        return
    for host, until in saved.items():
        if isinstance(until, (int, float)) and until > now:
            _resting[host] = max(_resting.get(host, 0), until)
            print(f"RESTING {host} until {time.strftime('%H:%M UTC', time.gmtime(until))}, as it asked", file=sys.stderr)

def save_resting(now=None):
    now = now or time.time()
    until = {h: t for h, t in _resting.items() if t > now}
    path = os.path.join(ROOT, "site", RESTING_FILE)
    with open(path + ".tmp", "w") as fh:
        json.dump({"until": until}, fh)
    os.replace(path + ".tmp", path)

def fetch(url, headers=None, data=None):
    if "@" not in UA or "YOUR_EMAIL_HERE" in UA:
        raise PermissionError("TEE_UA has no contact email, so not fetching")
    if _stop_at and time.time() > _stop_at:
        raise OutOfTime("out of time for this run; keeping the last times read")
    ok, reason = allowed(url)
    if not ok:
        raise PermissionError(f"{reason}")
    host = urlparse(url).netloc
    if time.time() < _resting.get(host, 0):
        # The server asked us to stay away for longer than a run can wait, so don't ask again until then.
        raise urllib.error.HTTPError(url, 429, f"Too Many Requests (asked to wait until {time.strftime('%H:%M UTC', time.gmtime(_resting[host]))})", {}, None)
    wait = HOST_GAP.get(host, MIN_GAP) - (time.time() - _last.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, data=data, headers={**(headers or {}), "User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            # "Too many requests" or "busy": back off for as long as the server asks (within reason), then try again
            if e.code not in (429, 503) or attempt == 2:
                raise
            try:
                pause = float(e.headers.get("Retry-After") or 0)
            except ValueError:
                pause = 0
            if pause > 90:
                _resting[host] = time.time() + pause
                raise
            time.sleep(min(max(pause, 20 * (attempt + 1)), 90))
        finally:
            _last[host] = time.time()

import re

class CaptchaRequired(Exception):
    pass

def miclub_calendar_url(c, date):
    q = urlencode({"bookingResourceId": c["resource_id"], "selectedDate": date})
    return f"https://{c['host']}/guests/bookings/ViewPublicCalendar.msp?{q}"

def miclub_timesheet_url(c, date, fee_group_id):
    q = urlencode({"bookingResourceId": c["resource_id"], "selectedDate": date, "feeGroupId": fee_group_id})
    return f"https://{c['host']}/guests/bookings/ViewPublicTimesheet.msp?{q}"

_ROW = re.compile(r'<div class="row feeGroupRow[^"]*" data-feeid="(\d+)">(.*?)(?=<div class="row feeGroupRow|\Z)', re.S)
_CELL = re.compile(r'<div class="[^"]*\bcell\b[^"]*"[^>]*?redirectToTimesheet\(\'(\d+)\',\'([^\']+)\'\)[^>]*>(.*?)</div>', re.S)
def norm_date(s):
    """MiClub prints dates either as 2026-11-04 or 'Wed Nov 04 00:00:00 AEDT 2026' (some clubs
    write the zone as 'GMT+11:00'). Return ISO."""
    s = s.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    m = re.match(r"\w{3} (\w{3}) (\d{1,2}) [\d:]+ \S+ (\d{4})", s)
    if m:
        return dt.datetime.strptime(f"{m.group(2)} {m.group(1)} {m.group(3)}", "%d %b %Y").date().isoformat()
    raise ValueError(f"unrecognised MiClub date: {s!r}")

_PRICE = re.compile(r'<p class="price">\$([\d.,]+)</p>')

def parse_miclub_calendar(html):
    """Parse a MiClub public calendar page into fee groups.

    Returns [{"fee_group_id", "label", "holes", "prices": {"YYYY-MM-DD": price}}].
    Verified against Moore Park's page. Raises CaptchaRequired when the club has the
    public captcha switched on, because those pages can't be read without a human.
    """
    if re.search(r"publicCaptchaEnabled\s*=\s*true", html):
        raise CaptchaRequired("club has public captcha enabled")
    groups = []
    for fee_id, body in _ROW.findall(html):
        h3 = re.search(r"<h3>([^<]+)</h3>", body)
        label = h3.group(1).strip() if h3 else ""
        m = re.search(r"(\d+)\s*-?\s*holes?", label, re.I)
        prices = {}
        for _, day, inner in _CELL.findall(body):
            pm = _PRICE.search(inner)
            if pm:
                prices[norm_date(day)] = float(pm.group(1).replace(",", ""))
        groups.append({"fee_group_id": fee_id, "label": label,
                       "holes": int(m.group(1)) if m else None, "prices": prices})
    return groups

_TROW = re.compile(r'<div id="row-(\d+)" class="row row-time[^"]*"[^>]*>(.*?)(?=<div id="row-\d+" class="row row-time|<div id="no-rows"|\Z)', re.S)
_FEE = re.compile(r'<span class="price">\s*\$([\d.,]+)\s*</span>\s*([^<]*?)\s*</li>', re.S)
_FEE_POPOVER = re.compile(r'class="fee-applied[^>]*?data-content="([^"]*)"', re.S)
_POPOVER_LI = re.compile(r'<li>\s*([^<]*?)\s*\$([\d.,]+)\s*</li>', re.S)

def miclub_fees(body):
    """A row's fees. MiClub lists a few on the row, but tucks longer lists into a "Fees" popover."""
    found = [(p, l) for p, l in _FEE.findall(body)]
    if not found:
        pop = _FEE_POPOVER.search(body)
        if pop:
            found = [(p, l) for l, p in _POPOVER_LI.findall(unescape(pop.group(1)))]
    # Some clubs (such as Tanilba Bay) leave every fee at $0 and charge at the counter, so $0 means "not shown".
    return [{"price": float(p.replace(",", "")) or None, "label": unescape(l).strip()} for p, l in found]

_DISC = re.compile(r"\bdisc golf\b", re.I)
_NOT_A_ROUND = re.compile(r"\bdriving range\b|\brange balls?\b|\bbuckets?\b", re.I)
_LIMITED = {"Juniors": re.compile(r"\bjuniors?\b|\bjnr\b|\bunder\s*\d|\bu\d\d\b|\bchild|\bschool\b|\b\d{1,2}\s*-\s*1[0-8]\s*y(?:ea)?rs?\b", re.I),
            "Seniors": re.compile(r"\bseniors?\b|\bpension|\bover\s*(?:5[5-9]|[6-9]\d)'?s?\b", re.I),
            "Students": re.compile(r"\bstudents?\b", re.I),
            "Concession": re.compile(r"\bconcession", re.I),
            "Members' guests": re.compile(r"\bmembers?'?s?\s+guests?\b", re.I),
            # rates for members of a partner club, such as "Wests Member 18 Holes" at Port Kembla, "DLC Member" at The Grange or
            # "RACV Member" at Torquay, but not the public rate beside it, "Non RACV Member"
            "Partner club members": re.compile(r"(?<!non )(?<!non-)\b(?:wests|dlc|rsl|leagues|racv)\s+members?\b", re.I)}

def limited_to(label):
    """Who a rate is limited to, by its name. Empty means anyone can book it."""
    return {who for who, pat in _LIMITED.items() if pat.search(label)}

def headline_fee(fees):
    """The price to show for a tee time, and who it is limited to when nobody else has a rate.

    MiClub lists rates in the club's own order, which sometimes starts with juniors or seniors.
    Returns (fee or None, "" or a label like "Juniors only").
    """
    if not fees:
        return None, ""
    golf = [f for f in fees if not _DISC.search(f["label"])]
    if not golf:
        return fees[0], "Disc golf only"
    for f in golf:
        if not limited_to(f["label"]):
            return f, ""
    who = set().union(*(limited_to(f["label"]) for f in golf))
    return golf[0], f"{who.pop()} only" if len(who) == 1 else "Concession only"

def parse_miclub_timesheet(html, course, date, group=None):
    """Parse a MiClub public timesheet page into tee times.

    Verified against Moore Park's 12-hole timesheet. Each row is one tee time with four
    slots; spots = slots marked available. Fully taken rows are left out.
    Returns [{course, date, time 'HH:MM', holes, price, spots, label, tee, min_players, fees}].
    """
    shown = re.search(r'<span class="fixtureDay">([^<]+)</span>', html)
    if shown:
        txt = shown.group(1).strip()
        try:
            page_date = dt.datetime.strptime(txt, "%d-%b-%Y").date().isoformat()
        except ValueError:
            page_date = norm_date(txt)
        if page_date != date:
            raise ValueError(f"page shows {page_date}, expected {date}")
    name = re.search(r'<h1 class="feeName">([^<]+)</h1>', html)
    hm = re.search(r"(\d+)\s*-?\s*holes?", name.group(1) if name else "", re.I)
    holes = int(hm.group(1)) if hm else (group or {}).get("holes")
    limits = {}
    lm = re.search(r"minimumBookingLimitJson\s*=\s*JSON\.parse\('([^']*)'\)", html)
    if lm:
        limits = json.loads(lm.group(1))
    rows = []
    for row_id, body in _TROW.findall(html):
        t = re.search(r"<h3>\s*([^<]+?)\s*</h3>", body)
        if not t:
            continue
        time24 = dt.datetime.strptime(t.group(1).strip(), "%I:%M %p").strftime("%H:%M")
        tee = re.search(r"<h4>\s*([^<]*?)\s*</h4>", body)
        fees = miclub_fees(body)
        spots = body.count("cell-available")
        if spots == 0:
            continue
        first, only = headline_fee(fees)
        first = first or {"price": None, "label": ""}
        rows.append({"course": course["id"], "date": date, "time": time24, "holes": holes,
                     "price": first["price"], "spots": spots, "label": first["label"], "only": only,
                     "group": (group or {}).get("label", ""),  # often the only place a group size or limit is named
                     "tee": tee.group(1) if tee else "", "min_players": int(limits.get(row_id, 1)),
                     "fees": fees})
    return rows

def collect_miclub(c, today, first=0, last=DAYS):
    """Collect tee times from first to last days ahead. A calendar page only shows about CAL_STEP days, so walk several."""
    rows, seen, groups = [], set(), 0
    start, end = (today + dt.timedelta(days=first)).isoformat(), (today + dt.timedelta(days=last)).isoformat()
    for ahead in range(first, last + 1, CAL_STEP):
        page = (today + dt.timedelta(days=ahead)).isoformat()
        cal = parse_miclub_calendar(fetch(miclub_calendar_url(c, page)))
        groups += len(cal)
        for g in cal:
            if _NOT_A_ROUND.search(g.get("label") or ""):
                continue  # range buckets booked on the same sheet, as at Alice Springs
            for d in g["prices"]:
                if not start <= d <= end or (g["fee_group_id"], d) in seen:
                    continue
                seen.add((g["fee_group_id"], d))
                url = miclub_timesheet_url(c, d, g["fee_group_id"])
                for r in parse_miclub_timesheet(fetch(url), c, d, g):
                    r.setdefault("url", url)
                    rows.append(r)
    if not groups:
        # A fully booked club still lists its booking sheets. None at all usually means the club has moved
        # its bookings, as Bayview did when its old address started showing another club's empty page.
        print(f"EMPTY {c['id']}: no booking sheets on {c['host']}; has the club moved its bookings?", file=sys.stderr)
    return rows

def quick18_url(c, date):
    return f"https://{c['host']}/teetimes/searchmatrix?teedate={date.replace('-', '')}"

_PASS = re.compile(r"\b(?:annual|season|yearly)\s+pass|\bpass\s*holders?\b", re.I)  # $0 bookings for pass holders
_Q_ROW = re.compile(r"<tr>(.*?)</tr>", re.S)
_Q_CELL = re.compile(r'<td class="matrixsched[^"]*">(.*?)</td>', re.S)

def parse_quick18(html, course, date):
    """Parse a Quick18 tee sheet page into tee times, with one row per public rate at each time.

    Verified against Lane Cove's pages. Member and pass-holder rates are left out, and rates for seniors,
    juniors or concessions are only listed in fees. Returns [] when the page has no tee sheet or shows a different date.
    """
    table = re.search(r'<table class="matrixTable".*?</table>', html, re.S)
    if not table:
        return []
    shown = re.search(r'class="matrixToday">.*?teedate=(\d{8})', html, re.S)
    if not shown:
        raise ValueError("Quick18 page doesn't show which date is selected")
    if shown.group(1) != date.replace("-", ""):
        return []
    rates = [r.strip() for r in re.findall(r'<th class="matrixHdrSched">(.*?)</th>', table.group(0), re.S)]
    rows = []
    for body in _Q_ROW.findall(table.group(0)[table.group(0).find("<tbody>"):]):
        t = re.search(r'class="mtrxTeeTimes">\s*(\d{1,2}:\d{2})\s*<div[^>]*>\s*(AM|PM)', body)
        players = re.search(r'class="matrixPlayers">(.*?)</td>', body, re.S)
        if not t or not players:
            continue
        time24 = dt.datetime.strptime(f"{t.group(1)} {t.group(2)}", "%I:%M %p").strftime("%H:%M")
        counts = [int(n) for n in re.findall(r"\d+", players.group(1))]
        fees = []
        for rate, cell in zip(rates, _Q_CELL.findall(body)):
            price = re.search(r'class="mtrxPrice">\$([\d.,]+)', cell)
            link = re.search(r'<a class="[^"]*teebutton[^"]*" href="([^"]+)"', cell)
            if price and link and not re.search(r"member", rate, re.I) and not _PASS.search(rate) \
                    and float(price.group(1).replace(",", "")) > 0:
                fees.append({"price": float(price.group(1).replace(",", "")), "label": rate,
                             "url": f"https://{course['host']}{unescape(link.group(1))}"})
        for fee in fees:
            if limited_to(fee["label"]):  # seniors, juniors and the like stay in fees but get no row of their own
                continue
            hm = re.search(r"(\d+)\s*-?\s*holes?", fee["label"], re.I)
            rows.append({"course": course["id"], "date": date, "time": time24, "holes": int(hm.group(1)) if hm else None,
                         "price": fee["price"], "spots": max(counts), "label": fee["label"], "tee": "",
                         "min_players": min(counts), "url": fee["url"],
                         "fees": [{"price": f["price"], "label": f["label"]} for f in fees]})
    return rows

def collect_quick18(c, today, first=0, last=DAYS):
    """Collect tee times from first to last days ahead. Each date is its own page."""
    rows = []
    for ahead in range(first, last + 1):
        d = (today + dt.timedelta(days=ahead)).isoformat()
        rows.extend(parse_quick18(fetch(quick18_url(c, d)), c, d))
    return rows

TEEITUP_API = "https://phx-api-be-east-1b.kenna.io"
_teeitup_lock = threading.Lock()  # every TeeItUp club shares one host, so they take turns

def sydney_time(utc):
    """Sydney local time for a UTC datetime. Daylight saving runs from the first Sunday of October to the first Sunday of April."""
    def change(month):  # both changes happen at 16:00 UTC on the Saturday before
        first = dt.date(utc.year, month, 1)
        sunday = first + dt.timedelta(days=(6 - first.weekday()) % 7)
        return dt.datetime(sunday.year, sunday.month, sunday.day, tzinfo=dt.timezone.utc) - dt.timedelta(hours=8)
    standard = change(4) <= utc < change(10)
    return (utc + dt.timedelta(hours=10 if standard else 11)).replace(tzinfo=None)

def local_time(utc, region="nsw"):
    """A course's local time for a UTC datetime. Queensland stays on UTC+10, Western Australia on
    UTC+8 and the Northern Territory on UTC+9:30 all year; NSW, the ACT, Victoria and Tasmania share Sydney's daylight saving. South Australia keeps the
    same daylight saving dates half an hour behind Sydney (its clocks change half an hour later in UTC,
    which only matters for that half hour twice a year, in the middle of the night)."""
    fixed = {"qld": 10, "wa": 8, "nt": 9.5}
    if region in fixed:
        return (utc + dt.timedelta(hours=fixed[region])).replace(tzinfo=None)
    if region == "sa":
        return sydney_time(utc) - dt.timedelta(minutes=30)
    return sydney_time(utc)

def parse_teeitup(text, course, date):
    """Parse a TeeItUp tee time response. Each rate at a time becomes one row, as with Quick18.

    TeeItUp prices are per player. A rate for a set group, such as "2 Player Promotion",
    is stored as the group's total, because that's how the site reads package rates.
    """
    alias = course["host"].split(".")[0]
    url = f"https://{course['host']}/?" + urlencode({"course": course["facility_id"], "date": date})
    rows = []
    for day in json.loads(text):
        for t in day.get("teetimes", []):
            when = local_time(dt.datetime.fromisoformat(t["teetime"].replace("Z", "+00:00")), region_of(course))
            if when.date().isoformat() != date or not t.get("maxPlayers"):
                continue
            fees = []
            for r in t.get("rates", []):
                each = r.get("greenFeeWalking", r.get("greenFeeCart"))
                promo = r.get("promotion") or {}  # a hot deal's real price; its listed fee is a made-up "was" price
                each = promo.get("greenFeeWalking", promo.get("greenFeeCart", each))
                if each is None or re.search(r"member", r["name"], re.I):
                    continue
                party = min(r.get("allowedPlayers") or [1])
                if party > t["maxPlayers"]:
                    continue
                label = r["name"] + (" with cart" if "greenFeeWalking" not in r else "")
                if party > 1 and not re.search(rf"{party}\s*players?", label, re.I):
                    label += f" ({party} players)"
                fees.append({"price": each / 100 * party, "label": label, "holes": r.get("holes")})
            rate_list = [{"price": f["price"], "label": f["label"]} for f in fees]
            for f in fees:
                rows.append({"course": course["id"], "date": date, "time": when.strftime("%H:%M"), "holes": f["holes"],
                             "price": f["price"], "spots": t["maxPlayers"], "label": f["label"], "only": "", "group": "",
                             "tee": "Back 9" if t.get("backNine") else "", "min_players": t.get("minPlayers", 1),
                             "url": url, "fees": rate_list})
    return rows

def collect_teeitup(c, today, first=0, last=DAYS):
    """Collect tee times from first to last days ahead. Each date is one request."""
    rows = []
    for ahead in range(first, last + 1):
        d = (today + dt.timedelta(days=ahead)).isoformat()
        q = urlencode({"date": d, "facilityIds": c["facility_id"]})
        try:
            with _teeitup_lock:
                text = fetch(f"{TEEITUP_API}/v2/tee-times?{q}", {"x-be-alias": c["host"].split(".")[0]})
        except urllib.error.HTTPError as e:
            # TeeItUp's API sometimes stops answering partway ("too many requests"). Fail the club,
            # so it keeps all its earlier times rather than only the days read so far, and stays at
            # the front of the queue for when the wait is over.
            if e.code == 429:
                raise urllib.error.HTTPError(e.url, e.code, f"{e.msg} (Retry-After {e.headers.get('Retry-After')!r})", e.headers, None)
            raise
        rows.extend(parse_teeitup(text, c, d))
    return rows

GOLFNOW_SEARCH = "https://www.golfnow.com.au/api/tee-times/tee-time-search-results"
_golfnow_lock = threading.Lock()  # every GolfNow club shares one host, so they take turns
_PLAYER_WORDS = {"One": 1, "Two": 2, "Three": 3, "Four": 4}

def golfnow_players(rule):
    """Group sizes a GolfNow player rule allows, such as OneTwo -> [1, 2] or TwoFour -> [2, 4]."""
    if rule == "Any":
        return [1, 2, 3, 4]
    sizes = [_PLAYER_WORDS[w] for w in re.findall(r"[A-Z][a-z]+", rule or "") if w in _PLAYER_WORDS]
    if not sizes:
        raise ValueError(f"unrecognised GolfNow player rule: {rule!r}")
    return sizes

def parse_golfnow(text, course, date):
    """Parse a GolfNow search response. Each rate at a time becomes one row.

    Prices are per player and leave out any booking fee. A rate for a set group is
    stored as the group's total, because that's how the site reads package rates.
    """
    results = json.loads(text).get("ttResults")
    if results is None:
        raise ValueError("GolfNow response has no results section")
    rows = []
    for t in results.get("teeTimes") or []:
        when = t["time"]["date"]  # already local time, despite the +00:00
        if when[:10] != date:
            continue
        for r in t.get("teeTimeRates") or []:
            name = r.get("rateName") or ""
            each = r["singlePlayerPrice"]["greensFees"]["value"]
            if not each or r.get("isHotDealHidden") or re.search(r"member", name, re.I):
                continue
            sizes = golfnow_players(r.get("playerRule") or t.get("playerRule"))
            party = min(sizes)
            label = name + (" with cart" if r.get("isCartIncluded") else "")
            if party > 1 and not re.search(rf"{party}\s*players?", label, re.I):
                label += f" ({party} players)"
            _, only = headline_fee([{"price": each, "label": label}])
            rows.append({"course": course["id"], "date": date, "time": when[11:16], "holes": r.get("holeCount"),
                         "price": each * party, "spots": max(sizes), "label": label, "only": only, "group": "", "tee": "",
                         "min_players": party, "url": "https://www.golfnow.com.au" + r["detailUrl"],
                         "fees": [{"price": each, "label": label}]})
    return rows

def collect_golfnow(c, today, first=0, last=DAYS):
    """Collect tee times from first to last days ahead. A search only returns one length of round, so each date takes two."""
    rows, seen = [], set()
    for ahead in range(first, last + 1):
        day = today + dt.timedelta(days=ahead)
        for holes in ("Eighteen", "Nine"):
            body = {"pageSize": 30, "teeTimeCount": 10, "pageNumber": 0, "date": day.strftime("%b %d %Y"), "sortBy": "Date",
                    "sortByRollup": "Date.MinDate", "sortDirection": 0, "priceMin": 0, "priceMax": 10000, "players": 0, "timePeriod": "Any",
                    "timeMin": 10, "timeMax": 42, "holes": holes, "facilityType": "GolfCourse", "radius": 100,
                    "facilityId": c["facility_id"], "facilityIds": [], "searchType": "Facility", "view": "Grouping", "rateType": "all"}
            with _golfnow_lock:
                text = fetch(GOLFNOW_SEARCH, {"Content-Type": "application/json", "Accept": "application/json"}, json.dumps(body).encode())
            for r in parse_golfnow(text, c, day.isoformat()):
                key = (r["date"], r["time"], r["holes"], r["price"], r["label"])
                if key not in seen:
                    seen.add(key)
                    rows.append(r)
    return rows

CHRONOGOLF = "https://www.chronogolf.com"
# NOT IN USE: Chronogolf's terms (chronogolf.com/page/terms_and_conditions, section IV) limit its services to
# personal, non-commercial use and forbid building them into a product for others. Its courses stay
# enabled=false, as booking links, unless Lightspeed (legal@lightspeedhq.com) gives written permission.

def chronogolf_url(c, date, players, holes):
    """The tee times Chronogolf's booking widget shows for a party of this size at the public rate.
    The rate is sent once for each player, as the widget does."""
    q = [("date", date), ("course_id", c["resource_id"])] + [("affiliation_type_ids[]", c["rate_id"])] * players + [("nb_holes", holes)]
    return f"{CHRONOGOLF}/marketplace/clubs/{c['facility_id']}/teetimes?{urlencode(q)}"

def parse_chronogolf(text, date):
    """The bookable times in one Chronogolf answer, as {"HH:MM": price per player}. Left out: times
    already full for this party, times this rate can't book (restrictions), and frozen times."""
    open_times = {}
    for t in json.loads(text):
        fees = t.get("green_fees") or []
        if t.get("date") != date or t.get("out_of_capacity") or t.get("restrictions") or t.get("frozen") or not fees:
            continue
        open_times[t["start_time"][:5]] = float(fees[0]["green_fee"])
    return open_times

def collect_chronogolf(c, today, first=0, last=DAYS):
    """Collect tee times from first to last days ahead. Chronogolf answers for one party size at a time,
    so each date asks for 1 player, then 4, and only asks for 2 and 3 when some times take fewer than 4."""
    rows = []
    label = c.get("rate_label", "Public")
    for ahead in range(first, last + 1):
        d = (today + dt.timedelta(days=ahead)).isoformat()
        for holes in c.get("holes_options", [18]):
            one = parse_chronogolf(fetch(chronogolf_url(c, d, 1, holes)), d)
            if not one:
                continue
            spots = dict.fromkeys(one, 1)
            for n in (4, 2, 3):
                if all(s == 4 for s in spots.values()):
                    break
                if n == 3 and not any(s == 2 for s in spots.values()):
                    continue
                for tm in parse_chronogolf(fetch(chronogolf_url(c, d, n, holes)), d):
                    if tm in spots:
                        spots[tm] = max(spots[tm], n)
            url = (f"{CHRONOGOLF}/en/club/{c['facility_id']}/widget?medium=widget&source=club"
                   f"#?course_id={c['resource_id']}&nb_holes={holes}&date={d}")
            for tm, price in sorted(one.items()):
                rows.append({"course": c["id"], "date": d, "time": tm, "holes": holes, "price": price, "spots": spots[tm],
                             "label": label, "only": "", "group": "", "tee": "", "min_players": 1, "url": url,
                             "fees": [{"price": price, "label": label}]})
    return rows

COLLECTORS = {"miclub": collect_miclub, "quick18": collect_quick18, "teeitup": collect_teeitup, "golfnow": collect_golfnow,
              "chronogolf": collect_chronogolf}

def apply_splits(rows, courses):
    """Some clubs book more than one course on one site. Such a club lists "split" rules,
    {"match": regex, "to": course id or null}, tried in order against each time's "group | tee".
    The first match moves the time to that course (its entry has "part_of" the club), or drops
    it when "to" is null, as for simulator bookings. Times that match no rule stay with the club."""
    rules = {c["id"]: [(re.compile(s["match"], re.I), s.get("to")) for s in c["split"]]
             for c in courses if c.get("split")}
    out = []
    for r in rows:
        for rx, to in rules.get(r["course"], ()):
            if rx.search(f'{r.get("group", "")} | {r.get("tee", "")}'):
                if to:
                    out.append({**r, "course": to})
                break
        else:
            out.append(r)
    return out

def with_parts(failed, courses):
    """Failed club IDs plus the courses split off from them, which fail along with the club."""
    parts = {}
    for c in courses:
        if c.get("part_of"):
            parts.setdefault(c["part_of"], []).append(c["id"])
    return [x for cid in failed for x in [cid, *parts.get(cid, [])]]

def live_clubs(courses):
    """The clubs that are read: enabled, on a platform we collect from, and not split off another
    club's site (those are read with that club)."""
    return [c for c in courses if c.get("enabled") and c["platform"] in COLLECTORS and not c.get("part_of")]

def build(courses, today, first, last, only=None, skip=(), read=None, ranges=None):
    """Collect every live club for this date range except those in `skip`, or just the clubs in
    `only`, in that order. With `read` (club -> when last read), TeeItUp clubs go oldest first.
    `ranges` (club -> (first, last)) gives some clubs a date range of their own.
    Returns (rows, failures, clubs tried)."""
    out, failures, tried = [], [], 0
    live = [c for c in live_clubs(courses) if c["id"] not in set(skip)]
    if only is not None:
        pos = {cid: i for i, cid in enumerate(only)}
        live = sorted((c for c in live if c["id"] in pos), key=lambda c: pos[c["id"]])
    else:
        # TeeItUp's API cuts us off partway through a long run, so a different club goes first each hour.
        for p in ("teeitup", "golfnow"):
            q = [c for c in live if c["platform"] == p]
            if q:
                k = int(time.time() // 3600) % len(q)
                live = [c for c in live if c["platform"] != p] + q[k:] + q[:k]
        if read is not None:
            # Oldest first, so the clubs left waiting when TeeItUp last cut us off go first.
            q = sorted((c for c in live if c["platform"] == "teeitup"), key=lambda c: read.get(c["id"]) or "")
            live = [c for c in live if c["platform"] != "teeitup"] + q
    # Each worker handles one club, so a club still gets at most one request per MIN_GAP.
    # GolfNow clubs do share a host, and take turns through _golfnow_lock instead.
    assert len({(c["host"], c.get("facility_id"), c.get("resource_id")) for c in live}) == len(live), "two courses share a booking sheet"
    # GolfNow and TeeItUp clubs share one host each, so they queue on a worker of their own and
    # don't hold up the pool while they wait their turn. Courses that share any other host (two
    # courses on one MiClub site) also queue together, so that host still gets one request at a time.
    hosts = collections.Counter(c["host"] for c in live)
    def queue(c):
        if c["platform"] in ("golfnow", "teeitup"):
            return c["platform"]
        return c["host"] if hosts[c["host"]] > 1 else None
    shared = {q: ThreadPoolExecutor(max_workers=1) for q in {queue(c) for c in live} if q}
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = [(c, shared.get(queue(c), pool).submit(COLLECTORS[c["platform"]], c, today, *(ranges or {}).get(c["id"], (first, last)))) for c in live]
        for c, job in jobs:
            job.exception()  # wait for every club, shared queues included
    for p in shared.values():
        p.shutdown()
    for c, job in jobs:
        tried += 1
        try:
            out.extend(job.result())
        except CaptchaRequired as e:
            print(f"SKIP {c['id']}: {e}", file=sys.stderr); tried -= 1
        except Exception as e:
            failures.append((c["id"], e))
    for cid, e in failures[:20]:
        print(f"FAIL {cid}: {e}", file=sys.stderr)
    return apply_splits(out, courses), failures, tried

def carry_over(name, rows, failed, now=None, keep_hours=KEEP_HOURS, region="nsw"):
    """Add each failed club's times from the last published feed, so one bad refresh doesn't
    make it vanish. Only times not yet passed are kept, and only for KEEP_HOURS after they were
    last read. Returns {course id: when its times were read} for the clubs carried over."""
    now = now or dt.datetime.now().astimezone()
    prev = None
    for n in ([name] if isinstance(name, str) else name):  # the first one that's there
        try:
            with open(os.path.join(ROOT, "site", n)) as fh:
                prev = json.load(fh)
            break
        except (OSError, ValueError):
            pass
    if prev is None:
        return {}
    here = local_time(now.astimezone(dt.timezone.utc), region)  # "passed" means passed at the course
    today, clock = here.date().isoformat(), here.strftime("%H:%M")
    kept = {}
    for cid in failed:
        read_at = prev.get("read", {}).get(cid) or prev.get("kept", {}).get(cid, prev.get("generated_at"))
        try:
            if (now - dt.datetime.fromisoformat(read_at)).total_seconds() > keep_hours * 3600:
                continue
        except (TypeError, ValueError):
            continue
        old = [r for r in unpack(prev) if r.get("course") == cid
               and (r["date"] > today or (r["date"] == today and r["time"] >= clock))]
        if old:
            rows.extend(old)
            kept[cid] = read_at
            print(f"KEPT {len(old)} earlier times for {cid}, read {read_at}", file=sys.stderr)
    return kept

# Feed format 2 keeps the files small: fields at their usual value are left out, and each
# booking link and list of rates is stored once, with times pointing to it by number.
_USUAL = {"only": "", "group": "", "tee": "", "min_players": 1}

def pack(rows):
    """Rows to the compact feed fields {"urls", "fees", "times"}."""
    urls, fees, ui, fi, times = [], [], {}, {}, []
    for r in rows:
        r = dict(r)
        u, f = r.pop("url", None), r.pop("fees", None)
        fk = json.dumps(f, sort_keys=True)
        if u not in ui:
            ui[u] = len(urls); urls.append(u)
        if fk not in fi:
            fi[fk] = len(fees); fees.append(f)
        for k, v in _USUAL.items():
            if r.get(k) == v:
                del r[k]
        r["u"], r["f"] = ui[u], fi[fk]
        times.append(r)
    return {"v": 2, "urls": urls, "fees": fees, "times": times}

def unpack(feed):
    """A feed's rows in full, from either format."""
    if feed.get("v") != 2:
        return feed.get("times", [])
    urls, fees = feed["urls"], feed["fees"]
    out = []
    for r in feed["times"]:
        r = {**_USUAL, **r}
        r["url"], r["fees"] = urls[r.pop("u")], fees[r.pop("f")]
        if r["url"] is None:
            del r["url"]
        if r["fees"] is None:
            del r["fees"]
        out.append(r)
    return out

def write_feed(name, rows, kept=None, read=None):
    path = os.path.join(ROOT, "site", name)
    feed = {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(), **pack(rows)}
    if kept:
        feed["kept"] = kept
    if read is not None:
        feed["read"] = read
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(feed, fh, separators=(",", ":"))
    os.replace(tmp, path)

def read_times(far=True):
    """When each club's times were last read, from the published feeds (the far ones, or with
    far=False the week ahead): the feed's "read" list, or for feeds from before it had one, the time
    its times were kept from or the feed was made. A club in no feed isn't in the result."""
    read = {}
    for r in REGIONS:
        for n in ((feed_name(r, True), FAR_FEED) if far else (feed_name(r), NEAR_FEED)):
            try:
                with open(os.path.join(ROOT, "site", n)) as fh:
                    prev = json.load(fh)
            except (OSError, ValueError):
                continue
            if "read" in prev:
                read.update(prev["read"])
            else:
                for cid in {x["course"] for x in prev.get("times", [])}:
                    read.setdefault(cid, prev.get("kept", {}).get(cid, prev.get("generated_at")))
            break
    return read

far_read_times = read_times

def near_skip(courses, read, now=None):
    """The clubs on a NEAR_EVERY platform whose week ahead was read too recently to read again."""
    now = now or dt.datetime.now(dt.timezone.utc)
    skip = []
    for c in live_clubs(courses):
        every = NEAR_EVERY.get(c["platform"])
        try:
            if every and (now - dt.datetime.fromisoformat(read[c["id"]])).total_seconds() < every * 60:
                skip.append(c["id"])
        except (KeyError, TypeError, ValueError):
            pass
    return skip

def far_queue(courses, read, now=None):
    """The clubs whose later dates are due to be read again (never read, or FAR_HOURS old), oldest first."""
    now = now or dt.datetime.now(dt.timezone.utc)
    def age(c):
        try:
            return (now - dt.datetime.fromisoformat(read[c["id"]])).total_seconds() / 3600
        except (KeyError, TypeError, ValueError):
            return float("inf")
    due = [c for c in live_clubs(courses) if age(c) >= FAR_HOURS]
    return [c["id"] for c in sorted(due, key=age, reverse=True)]

def write_regions(rows, failed, courses, far=False, read=None, today=None):
    """Write one feed per region, each carrying over its own clubs' times after a failed read.
    For the far feeds, `failed` is every club not read this time, and `read` says when each club's
    later dates were read; the clubs read just now are the ones with rows or not in `failed`."""
    region = {c["id"]: region_of(c) for c in courses}
    failed = with_parts(failed, courses)
    now = dt.datetime.now(dt.timezone.utc)
    for r in REGIONS:
        mine = [x for x in rows if region.get(x["course"], "nsw") == r]
        name = feed_name(r, far)
        missed = [cid for cid in failed if region.get(cid, "nsw") == r]
        kept = carry_over([name, FAR_FEED if far else NEAR_FEED], mine, missed,
                          keep_hours=FAR_KEEP_HOURS if far else KEEP_HOURS, region=r)
        if far:
            # Dates that have come into the near feed's week since they were read are dropped.
            cutoff = (today + dt.timedelta(days=DAYS)).isoformat()
            mine = [x for x in mine if x["date"] > cutoff]
        if read is None:
            write_feed(name, mine, kept)
        else:
            stamp = {}
            for c in courses:
                cid = c["id"]
                if region.get(cid, "nsw") != r or not c.get("enabled"):
                    continue
                if cid not in failed:
                    stamp[cid] = now.isoformat()
                elif cid in kept:
                    stamp[cid] = kept[cid]
                elif cid in read:
                    try:
                        if (now - dt.datetime.fromisoformat(read[cid])).total_seconds() <= (FAR_KEEP_HOURS if far else KEEP_HOURS) * 3600:
                            stamp[cid] = read[cid]  # read before with no times, and not due again yet
                    except (TypeError, ValueError):
                        pass
            write_feed(name, mine, kept, read=stamp)
        print(f"  {name}: {len(mine)} times")

def _slot(x):
    return (x["time"], x.get("tee", ""), x.get("group", ""))

def previous_times():
    """Every time in the published feeds, near and far: {(course, date): {(time, tee, group)}}."""
    seen = collections.defaultdict(set)
    for r in REGIONS:
        for far in (False, True):
            try:
                with open(os.path.join(ROOT, "site", feed_name(r, far))) as fh:
                    feed = json.load(fh)
            except (OSError, ValueError):
                continue
            for x in unpack(feed):
                seen[(x["course"], x["date"])].add(_slot(x))
    return seen

def find_releases(rows, read_ids, prev, near_read, far_read, courses, peak=None, now=None, peek_read=None):
    """The dates where a club just read has RELEASE_MIN or more new times since it was last read.
    `since` is the last read that covered that date, so the release happened between `since` and
    `at`. A date no earlier read covered (it has just come into the 4 weeks we look at, or the
    club is new) isn't a release we can time, so it's left out.
    `peak` ({club: {date: [most times seen, when]}}, updated here) is the most times each date had
    in the last PEAK_HOURS: a date must also have RELEASE_MIN more than that, so times that only
    come back after a sheet hid them for a while aren't counted as a release.
    `peek_read` ({club: [when, first date, last date]}) is each club's last peek past the 4 weeks."""
    now = now or dt.datetime.now(dt.timezone.utc)
    peak = {} if peak is None else peak
    parent = {c["id"]: c["part_of"] for c in courses if c.get("part_of")}
    read_ids = set(with_parts(list(read_ids), courses))
    cur = collections.defaultdict(set)
    for x in rows:
        if x["course"] in read_ids:
            cur[(x["course"], x["date"])].add(_slot(x))
    out = []
    for (cid, d), slots in sorted(cur.items()):
        before = prev.get((cid, d), set())
        had = {s[0] for s in before}
        n, count = len({s[0] for s in slots} - had), len({s[0] for s in slots})
        top = peak.setdefault(cid, {}).get(d)
        try:
            fresh = top and (now - dt.datetime.fromisoformat(top[1])).total_seconds() < PEAK_HOURS * 3600
        except (TypeError, ValueError, IndexError):
            fresh = False
        most = max(len(had), top[0] if fresh else 0)
        if not fresh or count >= top[0]:
            peak[cid][d] = [count, now.isoformat(timespec="minutes")]
        if n < RELEASE_MIN or count - most < RELEASE_MIN:
            continue
        since = None
        for read, lo, hi in ((near_read, 0, DAYS), (far_read, DAYS + 1, FAR_DAYS)):
            when = read.get(cid) or read.get(parent.get(cid))
            try:
                t = dt.datetime.fromisoformat(when)
            except (TypeError, ValueError):
                continue
            # A run reads dates from the runner's date (UTC on GitHub), as build() is given it.
            day = t.astimezone(dt.timezone.utc).date()
            if (day + dt.timedelta(days=lo)).isoformat() <= d <= (day + dt.timedelta(days=hi)).isoformat():
                if since is None or t > since:
                    since = t
        w = (peek_read or {}).get(cid) or (peek_read or {}).get(parent.get(cid))
        try:
            t = dt.datetime.fromisoformat(w[0])
            if w[1] <= d <= w[2] and (since is None or t > since):
                since = t
        except (TypeError, ValueError, IndexError):
            pass
        if since is None or since >= now:
            continue
        out.append({"c": cid, "d": d, "n": n, "new": not before,
                    "since": since.astimezone(dt.timezone.utc).isoformat(timespec="minutes"),
                    "at": now.isoformat(timespec="minutes")})
    return out

def _load_site(name):
    try:
        with open(os.path.join(ROOT, "site", name)) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}

def _save_site(name, d):
    path = os.path.join(ROOT, "site", name)
    with open(path + ".tmp", "w") as fh:
        json.dump(d, fh, separators=(",", ":"))
    os.replace(path + ".tmp", path)

def load_beyond():
    b = _load_site(BEYOND_FILE)
    times = {k: {d: v if isinstance(v, str) else " ".join(sorted({x[0] for x in v})) for d, v in ds.items()}
             for k, ds in (b.get("times") or {}).items()}  # the first version kept [time, tee, group] lists
    return {"read": b.get("read") or {}, "times": times}

def beyond_slots(beyond):
    """What the peeks found, as {(course, date): {(time, tee, group)}}, like previous_times()."""
    # Stored as one string of times per date ("06:00 06:08"); only the times matter to find_releases.
    return {(cid, d): {(t, "", "") for t in ss.split()} for cid, ds in beyond["times"].items() for d, ss in ds.items()}

def peek_plan(courses, today, seen, beyond):
    """The clubs whose times reach the end of the 4 weeks we read (from `seen`, every time we know
    of), each with the days past its furthest date to peek at: ({club: (first, last)}, the clubs
    peeked at longest ago first). A club whose times already go out BEYOND_DAYS is left alone."""
    parent = {c["id"]: c["part_of"] for c in courses if c.get("part_of")}
    top = {}
    for cid, d in seen:
        p = parent.get(cid, cid)
        if d > top.get(p, ""):
            top[p] = d
    edge = (today + dt.timedelta(days=FAR_DAYS - 1)).isoformat()
    plan = {}
    for c in live_clubs(courses):
        far = top.get(c["id"])
        if c["platform"] not in PEEK_PLATFORMS or not far or far < edge:
            continue
        first = (dt.date.fromisoformat(far) - today).days + 1
        if first <= BEYOND_DAYS:
            plan[c["id"]] = (first, min(first + PEEK_SPAN - 1, BEYOND_DAYS))
    return plan, sorted(plan, key=lambda cid: (beyond["read"].get(cid) or [""])[0])

def keep_peeks(beyond, rows, got, plan, courses, today, now=None):
    """Put what this run's peeks found into `beyond`, and drop what's no longer needed: dates back
    inside the 4 weeks (the far feeds have them by then), and clubs no longer read."""
    now = now or dt.datetime.now(dt.timezone.utc)
    parts = collections.defaultdict(list)
    for c in courses:
        if c.get("part_of"):
            parts[c["part_of"]].append(c["id"])
    found = collections.defaultdict(lambda: collections.defaultdict(set))
    for x in rows:
        found[x["course"]][x["date"]].add(_slot(x))
    for cid in got:
        lo, hi = ((today + dt.timedelta(days=n)).isoformat() for n in plan[cid])
        for k in [cid, *parts[cid]]:
            ds = {d: v for d, v in beyond["times"].get(k, {}).items() if not lo <= d <= hi}
            ds.update({d: " ".join(sorted({s[0] for s in v})) for d, v in found[k].items()})
            beyond["times"][k] = ds
        beyond["read"][cid] = [now.isoformat(timespec="minutes"), lo, hi]
    live = {c["id"] for c in courses if c.get("enabled")}
    old = (today + dt.timedelta(days=FAR_DAYS - 1)).isoformat()
    stale = (now - dt.timedelta(days=3)).isoformat()
    beyond["times"] = {k: v for k, v in ((k, {d: s for d, s in ds.items() if d >= old}) for k, ds in beyond["times"].items()) if v and k in live}
    beyond["read"] = {k: w for k, w in beyond["read"].items() if k in live and w[0] >= stale}

def save_releases(found, peak, now=None, beyond=None):
    """Add to the release log, dropping entries older than RELEASE_KEEP_DAYS, and save the peaks
    for dates not yet past."""
    now = now or dt.datetime.now(dt.timezone.utc)
    old = (now - dt.timedelta(days=1)).date().isoformat()
    _save_site(PEAKS_FILE, {c: k for c, k in ((c, {d: v for d, v in ds.items() if d >= old}) for c, ds in peak.items()) if k})
    log = _load_site(RELEASES_FILE)
    events = log.get("events", [])
    if not log.get("since"):
        log["since"] = now.isoformat(timespec="minutes")
    for e in found:
        print(f"RELEASED {e['c']} {e['d']}: {e['n']} new times between {e['since'][11:16]} and {e['at'][11:16]} UTC", file=sys.stderr)
    cutoff = (now - dt.timedelta(days=RELEASE_KEEP_DAYS)).isoformat()
    log["events"] = [e for e in events + found if e.get("at", "") >= cutoff]
    # The furthest date each club has times for now, so the page can say whether a day is out yet.
    out = {}
    seen = previous_times()
    seen.update(beyond_slots(beyond or {"times": {}}))
    for cid, d in seen:
        if d > out.get(cid, ""):
            out[cid] = d
    log["out"] = out
    log["looks"] = FAR_DAYS  # how many days ahead we read
    # For the clubs we peek past that, the furthest date the last peek covered.
    log["looked"] = {cid: w[2] for cid, w in (beyond or {}).get("read", {}).items()}
    _save_site(RELEASES_FILE, log)

def split_old_far(courses):
    """Once, at the switch: share the single far feed out to the regions, keeping its age,
    so later dates keep showing until the next far rebuild."""
    try:
        with open(os.path.join(ROOT, "site", FAR_FEED)) as fh:
            old = json.load(fh)
    except (OSError, ValueError):
        return
    region = {c["id"]: region_of(c) for c in courses}
    rows = unpack(old)
    for r in REGIONS:
        path = os.path.join(ROOT, "site", feed_name(r, True))
        if os.path.exists(path):
            continue
        mine = [x for x in rows if region.get(x["course"], "nsw") == r]
        kept = {k: v for k, v in old.get("kept", {}).items() if region.get(k, "nsw") == r}
        feed = {"generated_at": old["generated_at"], **pack(mine)}
        if kept:
            feed["kept"] = kept
        with open(path, "w") as fh:
            json.dump(feed, fh, separators=(",", ":"))

def drop_old_feeds():
    """Remove the feeds from before the split, so they aren't published again."""
    for n in (NEAR_FEED, FAR_FEED):
        try:
            os.remove(os.path.join(ROOT, "site", n))
        except OSError:
            pass

def drop_paused(courses):
    """Take paused clubs (see pause.py) out of every published file, so their earlier times,
    release log and peeks go at the next refresh even if it then fails."""
    off = {c["id"] for c in courses if c.get("paused")}
    if not off:
        return
    for r in REGIONS:
        for far in (False, True):
            feed = _load_site(feed_name(r, far))
            rows = unpack(feed) if feed else []
            mine = [x for x in rows if x["course"] not in off]
            if not feed or (len(mine) == len(rows) and not off & ({*feed.get("read", {})} | {*feed.get("kept", {})})):
                continue
            out = {"generated_at": feed["generated_at"], **pack(mine)}
            for k in ("kept", "read"):
                if k in feed:
                    out[k] = {c: v for c, v in feed[k].items() if c not in off}
            _save_site(feed_name(r, far), out)
    log = _load_site(RELEASES_FILE)
    if log:
        log["events"] = [e for e in log.get("events", []) if e.get("c") not in off]
        for k in ("out", "looked"):
            if k in log:
                log[k] = {c: v for c, v in log[k].items() if c not in off}
        _save_site(RELEASES_FILE, log)
    peak = _load_site(PEAKS_FILE)
    if off & set(peak):
        _save_site(PEAKS_FILE, {c: v for c, v in peak.items() if c not in off})
    b = load_beyond()
    if off & (set(b["read"]) | set(b["times"])):
        _save_site(BEYOND_FILE, {k: {c: v for c, v in d.items() if c not in off} for k, d in b.items()})

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--calendar", help="test the calendar parser on a saved page")
    ap.add_argument("--timesheet"); ap.add_argument("--course"); ap.add_argument("--date")
    ap.add_argument("--check-robots", metavar="HOST", help="show what a host's robots.txt says about us")
    a = ap.parse_args()
    if a.check_robots:
        rp, reason, text = load_robots(a.check_robots)
        print("User agent:", UA)
        print("Result:", reason)
        if text:
            print("--- robots.txt ---"); print("\n".join(text.splitlines()[:60])); print("--- end ---")
        if rp:
            for path in ("/guests/bookings/ViewPublicCalendar.msp?bookingResourceId=1&selectedDate=2026-11-03",
                         "/guests/bookings/ViewPublicTimesheet.msp?bookingResourceId=1&selectedDate=2026-11-03&feeGroupId=1"):
                print("allowed" if rp.can_fetch(UA, f"https://{a.check_robots}{path}") else "NOT allowed", path.split("?")[0])
        return
    courses = json.load(open(os.path.join(ROOT, "data", "courses.json")))
    by = {c["id"]: c for c in courses}

    if a.calendar:
        print(json.dumps(parse_miclub_calendar(open(a.calendar, encoding="utf-8").read()), indent=1)); return
    if a.timesheet:
        g = {"fee_group_id": "", "label": "", "holes": None, "prices": {}}
        print(json.dumps(parse_miclub_timesheet(open(a.timesheet, encoding="utf-8").read(), by[a.course], a.date, g), indent=1)); return

    today = dt.date.today()
    drop_paused(courses)
    load_resting()
    try:
        run(courses, today)
    finally:
        save_resting()

def run(courses, today):
    near = read_times(far=False)
    prev, far_before, released, peak = previous_times(), read_times(far=True), [], _load_site(PEAKS_FILE)  # for the release log
    beyond = load_beyond()
    for k, v in beyond_slots(beyond).items():
        prev[k] = prev[k] | v  # so a date a peek already saw isn't taken for a release once it's inside the 4 weeks
    skip = near_skip(courses, near)
    if skip:
        print(f"Not due yet (TeeItUp clubs read in the last {NEAR_EVERY['teeitup']} minutes): {', '.join(skip)}", file=sys.stderr)
    out, failures, tried = build(courses, today, 0, DAYS, skip=skip, read=near)
    if not out or len(failures) > tried * 0.5:
        print("Too little data or too many failures. Keeping the previous feed.", file=sys.stderr)
        sys.exit(1)
    print(f"Writing {len(out)} tee times from {tried - len(failures)} clubs.")
    read_now = {c["id"] for c in live_clubs(courses)} - set(skip) - {cid for cid, _ in failures}
    released += find_releases(out, read_now, prev, near, far_before, courses, peak)
    write_regions(out, [cid for cid, _ in failures] + skip, courses, read=near)
    split_old_far(courses)
    read = read_times(far=True)
    due = far_queue(courses, read)
    if due:
        global _stop_at
        _stop_at = time.time() + FAR_MINUTES * 60
        out, failures, tried = build(courses, today, DAYS + 1, FAR_DAYS, only=due)
        _stop_at = None
        late = [cid for cid, e in failures if isinstance(e, OutOfTime)]
        if late:
            print(f"Out of time for {len(late)} clubs' later dates; they go first next run: {', '.join(late)}", file=sys.stderr)
        got = {cid for cid in due} - {cid for cid, _ in failures}
        print(f"Read later dates for {len(got)} of {len(due)} clubs due ({len(out)} times).")
        released += find_releases(out, got, prev, near, far_before, courses, peak)
        not_read = [c["id"] for c in live_clubs(courses) if c["id"] not in got]
        write_regions(out, not_read, courses, far=True, read=read, today=today)
    drop_old_feeds()
    released += peek(courses, today, beyond, prev, near, far_before, peak)
    save_releases(released, peak, beyond=beyond)
    _save_site(BEYOND_FILE, beyond)

def peek(courses, today, beyond, prev, near, far_before, peak):
    """Peek past the 4 weeks for the clubs whose times reach that far (see BEYOND_DAYS), and
    return the releases seen there."""
    global _stop_at
    seen = previous_times()
    seen.update({k: seen[k] | v for k, v in beyond_slots(beyond).items()})
    plan, order = peek_plan(courses, today, seen, beyond)
    if not plan:
        keep_peeks(beyond, [], [], plan, courses, today)
        return []
    _stop_at = time.time() + PEEK_MINUTES * 60
    try:
        out, failures, tried = build(courses, today, 0, 0, only=order, ranges=plan)
    finally:
        _stop_at = None
    got = set(plan) - {cid for cid, _ in failures}
    print(f"Peeked past the 4 weeks for {len(got)} of {len(plan)} clubs ({len(out)} times).")
    found = find_releases(out, got, prev, near, far_before, courses, peak, peek_read=beyond["read"])
    keep_peeks(beyond, out, got, plan, courses, today)
    return found

if __name__ == "__main__":
    main()
