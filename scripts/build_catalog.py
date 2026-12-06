"""Refresh the editor's lists from BookMyShow: theatres (venues.json) and movies with posters (movies.json).

    pip install curl_cffi
    python scripts/build_catalog.py

Per city it reads three public pages: /<city>/cinemas (every theatre, with codes and screen formats),
/explore/movies-<city> and /explore/upcoming-movies-<city> (top movies, in cinemas and coming soon).
A movie's poster comes from its own page (og:image), fetched once and then reused.
A city that fails keeps its previous data, so a bad run never empties the editor.
"""
import json
import re
import time
from datetime import date, timedelta
from pathlib import Path

from curl_cffi import requests as cr

ROOT = Path(__file__).resolve().parent.parent
PROFILES = ["safari17_0", "firefox147", "safari184"]  # these pass BookMyShow's Cloudflare from GitHub runners
CITIES = {
    "chennai": "Chennai", "coimbatore": "Coimbatore", "madurai": "Madurai", "trichy": "Trichy",
    "bengaluru": "Bengaluru", "hyderabad": "Hyderabad", "kochi": "Kochi", "mumbai": "Mumbai",
    "national-capital-region-ncr": "Delhi NCR", "pune": "Pune",
}
KEEP_DAYS = 30          # keep a movie this long after it was last listed
MAX_NEW_POSTERS = 80    # per run, to stay polite
PAUSE = 1.2


def get(session, url):
    last = "no response"
    for i, profile in enumerate(PROFILES):
        if i:
            time.sleep(2)
        try:
            r = session.get(url, impersonate=profile, timeout=25)
        except Exception as e:
            last = type(e).__name__
            continue
        if r.status_code == 200:
            return r.text
        last = f"HTTP {r.status_code}"
    raise RuntimeError(last)


def venues_for(session, city):
    html = get(session, f"https://in.bookmyshow.com/{city}/cinemas")
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not m:
        raise RuntimeError("no page state")
    state, _ = json.JSONDecoder().raw_decode(html[m.end():])
    found = {}

    def walk(o):
        if isinstance(o, dict):
            if "VenueCode" in o and "VenueName" in o:
                found[o["VenueCode"]] = o
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(state)
    if not found:
        raise RuntimeError("no theatres on the page")
    return [{"c": v["VenueCode"], "n": " ".join(v["VenueName"].split()),
             "f": [f for f in (v.get("availableEventFormats") or "").split("|") if f]}
            for v in sorted(found.values(), key=lambda v: v["VenueName"].lower())]


def item_list(html):
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        if d.get("@type") == "ItemList":
            out = []
            for it in d.get("itemListElement", []):
                code = re.search(r"(ET\d{8,})", it.get("url", ""))
                parts = it.get("url", "").rstrip("/").split("/")
                if code and len(parts) >= 2:
                    out.append({"c": code.group(1).upper(), "t": it.get("name", "").strip(), "s": parts[-2].lower()})
            return out
    return []


def poster(session, city, slug, code):
    html = get(session, f"https://in.bookmyshow.com/{city}/movies/{slug}/{code}")
    m = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html) or \
        re.search(r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', html)
    return m.group(1) if m and "discovery-catalog" in m.group(1) else ""


def load(name, default):
    try:
        return json.loads((ROOT / name).read_text())
    except (OSError, ValueError):
        return default


def write_if_changed(name, data, key):
    old = load(name, {})
    if old.get(key) == data[key]:
        print(f"  {name}: no change")
        return
    (ROOT / name).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    print(f"  {name}: updated")


def main():
    session = cr.Session()
    today = date.today().isoformat()
    old_venues = {c["slug"]: c for c in load("venues.json", {"cities": []}).get("cities", [])}
    old_movies = {m["c"]: m for m in load("movies.json", {"movies": []}).get("movies", [])}

    cities, listed = [], {}
    for slug, name in CITIES.items():
        try:
            vs = venues_for(session, slug)
            cities.append({"slug": slug, "name": name, "venues": vs})
            print(f"  {slug}: {len(vs)} theatres")
        except Exception as e:
            print(f"  {slug}: theatres failed ({e}), keeping the old list")
            if slug in old_venues:
                cities.append(old_venues[slug])
        time.sleep(PAUSE)
        for upcoming, page in ((False, f"explore/movies-{slug}"), (True, f"explore/upcoming-movies-{slug}")):
            try:
                for it in item_list(get(session, f"https://in.bookmyshow.com/{page}")):
                    m = listed.setdefault(it["c"], {**it, "up": upcoming, "cities": []})
                    m["up"] = m["up"] and upcoming          # in cinemas anywhere wins over coming soon
                    if slug not in m["cities"]:
                        m["cities"].append(slug)
            except Exception as e:
                print(f"  {page}: failed ({e})")
            time.sleep(PAUSE)

    movies, fetched = {}, 0
    for code, m in listed.items():
        prev = old_movies.get(code, {})
        img = prev.get("img", "")
        if not img and fetched < MAX_NEW_POSTERS:
            try:
                img = poster(session, m["cities"][0], m["s"], code)
            except Exception as e:
                print(f"  poster {code}: failed ({e})")
            fetched += 1
            time.sleep(PAUSE)
        movies[code] = {"c": code, "t": m["t"] or prev.get("t", ""), "s": m["s"], "img": img, "up": m["up"],
                        "cities": m["cities"], "seen": today}
    cutoff = (date.today() - timedelta(days=KEEP_DAYS)).isoformat()
    for code, prev in old_movies.items():           # keep recently listed movies that dropped off the top lists
        if code not in movies and prev.get("seen", "") >= cutoff:
            movies[code] = prev
    ordered = sorted(movies.values(), key=lambda m: (m["seen"] != today, m["up"], m["t"].lower()))
    print(f"  movies: {len(ordered)} ({fetched} posters fetched)")

    write_if_changed("venues.json", {"generated": today, "cities": cities}, "cities")
    write_if_changed("movies.json", {"generated": today, "movies": ordered}, "movies")


if __name__ == "__main__":
    main()
