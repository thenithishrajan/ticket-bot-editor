"""Refresh the editor's lists from BookMyShow: theatres (venues.json) and movies with posters (movies.json).

    pip install curl_cffi
    python scripts/build_catalog.py

Uses BookMyShow's own JSON APIs (the same ones its website calls), which also work from GitHub's runners:
  /api/v2/mobile/venues                       every theatre in a city, with codes and screen formats
  /api/explore/v1/discover/movies-<city>      movies in cinemas, with portrait posters
  /api/explore/v1/discover/upcoming-movies-<city>   movies coming soon
A city that fails keeps its previous data, so a bad run never empties the editor.

Theatres and movies come first and are saved straight away. Screen names ("LUXON LED") are optional extras read from
show times: our own cities daily, the others in turn, and only until BookMyShow starts rate-limiting (HTTP 429).
"""
import base64
import json
import random
import re
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path

from curl_cffi import requests as cr

ROOT = Path(__file__).resolve().parent.parent
PROFILES = ["safari17_0", "firefox147", "safari184"]  # these pass BookMyShow's Cloudflare from GitHub runners
API = "https://in.bookmyshow.com/api"
POSTER_BASE = "https://assets-in.bmscdn.com/discovery-catalog/events/"
CITIES = {  # slug: (name, region code, lat, lon)
    "chennai": ("Chennai", "CHEN", "13.0560", "80.2060"),
    "coimbatore": ("Coimbatore", "COIM", "11.0168", "76.9558"),
    "madurai": ("Madurai", "MADU", "9.9252", "78.1198"),
    "trichy": ("Trichy", "TRIC", "10.7905", "78.7047"),
    "bengaluru": ("Bengaluru", "BANG", "12.9716", "77.5946"),
    "hyderabad": ("Hyderabad", "HYD", "17.3850", "78.4867"),
    "kochi": ("Kochi", "KOCH", "9.9312", "76.2673"),
    "mumbai": ("Mumbai", "MUMBAI", "19.0760", "72.8777"),
    "national-capital-region-ncr": ("Delhi NCR", "NCR", "28.6139", "77.2090"),
    "pune": ("Pune", "PUNE", "18.5204", "73.8567"),
}
KEEP_DAYS = 30   # keep a movie this long after it was last listed
MAX_REL_LOOKUPS = 150  # per run; a movie's release date is looked up once and then reused
MAX_SCREEN_SCANS = 30  # per city: movies whose shows are read to learn theatres' screen names (e.g. "LUXON LED")
DAILY_SCREEN_CITIES = ("chennai", "coimbatore")  # screen names read every day
ROTATING_SCREEN_CITIES = 2                       # plus this many of the other cities, in turn
OPTIONAL_SECONDS = 5 * 60  # time allowed for release dates + screen names
OPTIONAL_PAUSE = 1.0       # between those lookups
RATE_LIMIT_STOP = 1        # 429s that end the optional part. Show times allow roughly 16 requests, then block for
                           # minutes; going slower or waiting a minute didn't help (measured 14 Dec 2026)
PAUSE = 1.0
BMS_ID = f"1.{random.randint(10**8, 10**9 - 1)}.{int(time.time() * 1000)}"


class RateLimited(RuntimeError):
    """BookMyShow answered HTTP 429 (too many requests)."""


class Optional:
    """Runs the optional lookups, and says when to stop: out of time, or rate-limited."""
    def __init__(self, seconds=OPTIONAL_SECONDS):
        self.end, self.limited = time.monotonic() + seconds, 0

    def ok(self):
        return self.limited < RATE_LIMIT_STOP and time.monotonic() < self.end

    def get(self, label, fn, *args):
        try:
            out = fn(*args)
            self.limited = 0
            return out
        except RateLimited as e:
            self.limited += 1
            print(f"  {label}: {e}, so skipping the other optional lookups today")
        except Exception as e:
            print(f"  {label}: failed ({e})")
        return None


def screen_cities(day):
    """Cities whose screen names are read on this day: ours, plus a couple of the others in turn."""
    rest = [c for c in CITIES if c not in DAILY_SCREEN_CITIES]
    start = day.toordinal() * ROTATING_SCREEN_CITIES
    return [*DAILY_SCREEN_CITIES, *(rest[(start + i) % len(rest)] for i in range(ROTATING_SCREEN_CITIES))]


def get_json(session, url, params, headers, patient=False):
    """JSON from one API call, trying each browser profile. On HTTP 429 give up at once (retrying makes it worse),
    unless patient: then wait and try again, for the lists we can't do without."""
    last = "no response"
    for i, profile in enumerate(PROFILES):
        if i:
            time.sleep(2)
        try:
            r = session.get(url, params=params, headers=headers, impersonate=profile, timeout=25)
        except Exception as e:
            last = type(e).__name__
            continue
        if r.status_code == 200:
            try:
                return r.json()
            except ValueError:
                last = "not JSON"
                continue
        last = f"HTTP {r.status_code}"
        if r.status_code == 429:
            if not patient:
                raise RateLimited(last)
            time.sleep(20)
    raise RuntimeError(last)


def headers(code, lat, lon, referer):
    return {"Accept": "application/json, text/plain, */*", "x-app-code": "WEB", "x-platform-code": "DESKTOP-WEB",
            "x-region-code": code, "x-bms-id": BMS_ID, "x-latitude": lat, "x-longitude": lon,
            "Origin": "https://in.bookmyshow.com", "Referer": referer}


def venues_for(session, slug):
    _, code, lat, lon = CITIES[slug]
    d = get_json(session, f"{API}/v2/mobile/venues",
                 {"regionCode": code, "lat": lat, "lon": lon, "lsId": "", "bmsId": BMS_ID, "isCinemaListPage": "false",
                  "isFromCinemas": "true", "subCode": "", "urlQueryParams": "", "eventType": "MT"},
                 headers(code, lat, lon, f"https://in.bookmyshow.com/{slug}/cinemas"), patient=True)
    vs = (d or {}).get("venues") or []
    if not vs:
        raise RuntimeError("no theatres returned")
    return [{"c": v["VenueCode"], "n": " ".join(v["VenueName"].split()),
             "f": [f for f in (v.get("availableEventFormats") or "").split("|") if f]}
            for v in sorted(vs, key=lambda v: v["VenueName"].lower())]


def overlay_date(image_url):
    """Coming-soon posters carry their release date as caption text, base64 in the image URL ('ie-…')."""
    for m in re.finditer(r"ie-([A-Za-z0-9%=_-]+)", image_url):
        try:
            txt = base64.b64decode(urllib.parse.unquote(m.group(1)) + "==").decode("utf-8", "ignore")
        except ValueError:
            continue
        d = re.search(r"(\d{1,2}),?\s+([A-Za-z]{3})[a-z]*,?\s+(\d{4})", txt)
        if d:
            try:
                return datetime.strptime(f"{d.group(1)} {d.group(2)} {d.group(3)}", "%d %b %Y").strftime("%Y%m%d")
            except ValueError:
                pass
    return ""


def first_show_date(session, slug, code):
    """First open date in the movie's showtimes date strip: its release day, or today once it's running."""
    _, rcode, lat, lon = CITIES[slug]
    d = get_json(session, f"{API}/movies-data/v4/showtimes-by-event/primary-dynamic",
                 {"eventCode": code, "dateCode": "", "isDesktop": "true", "regionCode": rcode, "xLocationShared": "false",
                  "memberId": "", "lsId": "", "subCode": "", "lat": lat, "lon": lon},
                 {**headers(rcode, lat, lon, f"https://in.bookmyshow.com/movies/{slug}/buytickets/{code}/"),
                  "x-region-slug": slug, "x-location-selection": "manual"})
    for w in ((d or {}).get("data") or {}).get("topStickyWidgets") or []:
        if w.get("type") == "horizontal-block-list":
            days = [it.get("id", "") for it in w.get("data") or [] if it.get("styleId") in ("date-selected", "date-default")]
            days = [x for x in days if re.fullmatch(r"\d{8}", x)]
            if days:
                return min(days)
    return ""


def screens_from(session, slug, code):
    """{venue code: {screen names}} from one movie's showtimes. Some theatres label each show's screen (screenAttr)."""
    _, rcode, lat, lon = CITIES[slug]
    d = get_json(session, f"{API}/movies-data/v4/showtimes-by-event/primary-dynamic",
                 {"eventCode": code, "dateCode": "", "isDesktop": "true", "regionCode": rcode, "xLocationShared": "false",
                  "memberId": "", "lsId": "", "subCode": "", "lat": lat, "lon": lon},
                 {**headers(rcode, lat, lon, f"https://in.bookmyshow.com/movies/{slug}/buytickets/{code}/"),
                  "x-region-slug": slug, "x-location-selection": "manual"})
    out = {}
    for w in ((d or {}).get("data") or {}).get("showtimeWidgets") or []:
        if w.get("type") != "groupList":
            continue
        for g in w.get("data") or []:
            for card in g.get("data") or []:
                if card.get("type") != "venue-card":
                    continue
                vc = (card.get("additionalData") or {}).get("venueCode")
                for st in card.get("showtimes") or []:
                    name = st.get("screenAttr") or (st.get("additionalData") or {}).get("attributes") or ""
                    name = " ".join(str(name).split()).upper()
                    if vc and name and len(name) <= 40:
                        out.setdefault(vc, set()).add(name)
    return out


def movies_for(session, slug, upcoming):
    _, code, lat, lon = CITIES[slug]
    page = ("upcoming-movies-" if upcoming else "movies-") + slug
    d = get_json(session, f"{API}/explore/v1/discover/{page}", {"region": code, "embedded": "true", "lat": lat, "lon": lon},
                 headers(code, lat, lon, f"https://in.bookmyshow.com/explore/{page}"), patient=True)
    out = []
    for listing in (d or {}).get("listings") or []:
        for card in listing.get("cards") or []:
            url = card.get("ctaUrl") or ""
            m = re.search(r"/movies/[^/]+/([^/]+)/(ET\d{8,})", url)
            if not m:
                continue
            texts = [" ".join(c.get("text", "") for c in t.get("components", [])) for t in card.get("text") or []]
            img = (card.get("image") or {}).get("url") or ""
            file = img.rsplit("/", 1)[-1] if "discovery-catalog/events/" in img else ""
            out.append({"c": m.group(2).upper(), "s": m.group(1).lower(), "t": texts[0].strip() if texts else "",
                        "rel": overlay_date(img) if upcoming else "",
                        "lang": next((t for t in texts[1:] if "," in t or t in ("English", "Hindi", "Tamil", "Telugu", "Malayalam", "Kannada")), ""),
                        "img": POSTER_BASE + file if file else ""})
    return out


def load(name, default):
    try:
        return json.loads((ROOT / name).read_text())
    except (OSError, ValueError):
        return default


def write_if_changed(name, data, key):
    if load(name, {}).get(key) == data[key]:
        print(f"  {name}: no change")
        return
    (ROOT / name).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    print(f"  {name}: updated")


def main():
    sys.stdout.reconfigure(line_buffering=True)   # real timestamps in the Actions log
    session = cr.Session()
    today = date.today().isoformat()
    old_venues = {c["slug"]: c for c in load("venues.json", {"cities": []}).get("cities", [])}
    old_movies = {m["c"]: m for m in load("movies.json", {"movies": []}).get("movies", [])}
    cities, listed, in_cinemas, failures = [], {}, {}, 0

    # 1. The lists we need: every city's theatres and movies
    for slug, (name, *_rest) in CITIES.items():
        try:
            vs = venues_for(session, slug)
            known = {v["c"]: v["s"] for v in (old_venues.get(slug) or {}).get("venues", []) if v.get("s")}
            for v in vs:
                if v["c"] in known:
                    v["s"] = known[v["c"]]
            cities.append({"slug": slug, "name": name, "venues": vs})
            print(f"  {slug}: {len(vs)} theatres")
        except Exception as e:
            failures += 1
            print(f"  {slug}: theatres failed ({e}), keeping the old list")
            if slug in old_venues:
                cities.append(old_venues[slug])
        time.sleep(PAUSE)
        for upcoming in (False, True):
            try:
                found = movies_for(session, slug, upcoming)
                for it in found:
                    m = listed.setdefault(it["c"], {**it, "up": upcoming, "cities": []})
                    m["up"] = m["up"] and upcoming          # in cinemas anywhere wins over coming soon
                    m["img"] = m["img"] or it["img"]
                    m["rel"] = m.get("rel") or it.get("rel", "")
                    if slug not in m["cities"]:
                        m["cities"].append(slug)
                print(f"  {slug}: {len(found)} movies {'coming soon' if upcoming else 'in cinemas'}")
                if not upcoming:
                    in_cinemas[slug] = [it["c"] for it in found]
            except Exception as e:
                failures += 1
                print(f"  {slug}: {'upcoming' if upcoming else 'current'} movies failed ({e})")
            time.sleep(PAUSE)
    if not listed:
        sys.exit("No movies from any city: BookMyShow is blocking us or changed its API. The old lists are kept.")

    def save():
        movies = {}
        for code, m in listed.items():
            prev = old_movies.get(code, {})
            movies[code] = {"c": code, "t": m["t"], "s": m["s"], "img": m["img"] or prev.get("img", ""), "lang": m["lang"],
                            "up": m["up"], "rel": m.get("rel") or prev.get("rel", ""), "cities": m["cities"], "seen": today}
        cutoff = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
        for code, prev in old_movies.items():       # keep recently listed movies that dropped off the lists
            if code not in movies and prev.get("seen", "") >= cutoff:
                movies[code] = prev
        ordered = sorted(movies.values(), key=lambda m: (m["seen"] != today, m["up"], m["t"].lower()))
        write_if_changed("venues.json", {"generated": today, "cities": cities}, "cities")
        write_if_changed("movies.json", {"generated": today, "movies": ordered}, "movies")
        return ordered

    save()

    # 2. Optional extras, until time runs out or BookMyShow rate-limits us
    optional, looked = Optional(), 0
    for code, m in listed.items():
        if m.get("rel") or old_movies.get(code, {}).get("rel") or m["up"]:
            continue
        if looked >= MAX_REL_LOOKUPS or not optional.ok():
            break
        looked += 1
        m["rel"] = optional.get(f"release date {code}", first_show_date, session, m["cities"][0], code) or ""
        time.sleep(OPTIONAL_PAUSE)
    venues = {c["slug"]: {v["c"]: v for v in c["venues"]} for c in cities}
    today_cities = screen_cities(date.today())
    # a random handful of movies per city, one city after the other, so each gets a share before the limit hits
    picks = {slug: random.sample(in_cinemas.get(slug, []), min(MAX_SCREEN_SCANS, len(in_cinemas.get(slug, [])))) for slug in today_cities}
    scanned = dict.fromkeys(today_cities, 0)
    for turn in range(MAX_SCREEN_SCANS):
        for slug in today_cities:
            if turn >= len(picks[slug]) or not optional.ok():
                continue
            found = optional.get(f"screens {slug}/{picks[slug][turn]}", screens_from, session, slug, picks[slug][turn])
            if found is None:
                continue
            scanned[slug] += 1
            for vc, names in found.items():
                v = venues.get(slug, {}).get(vc)
                if v:
                    v["s"] = sorted({*(v.get("s") or []), *names})
            time.sleep(OPTIONAL_PAUSE)
    for slug in today_cities:
        print(f"  {slug}: {scanned[slug]} movies read for screen names, "
              f"{sum(1 for v in venues.get(slug, {}).values() if v.get('s'))} theatres have some")

    ordered = save()
    print(f"  movies: {len(ordered)} ({sum(1 for m in ordered if m['img'])} with posters, {sum(1 for m in ordered if m.get('rel'))} with "
          f"release dates, {looked} looked up), {failures} failed requests")


if __name__ == "__main__":
    main()
