"""Offline tests for the daily list refresh:  uv run --with pytest --with curl_cffi pytest -q"""
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build_catalog as bc


@pytest.fixture
def site(monkeypatch, tmp_path):
    """Fake BookMyShow: every city has one theatre and one movie; returns the calls made."""
    calls = {"screens": [], "venues": [], "fail_movies": False, "screens_error": None}
    monkeypatch.setattr(bc, "ROOT", tmp_path)
    monkeypatch.setattr(bc.time, "sleep", lambda s: None)

    def venues(session, slug):
        calls["venues"].append(slug)
        return [{"c": f"V-{slug}", "n": slug, "f": []}]

    def movies(session, slug, upcoming):
        if calls["fail_movies"]:
            raise RuntimeError("HTTP 403")
        return [] if upcoming else [{"c": "ET00000001", "s": "m", "t": "Movie", "rel": "20261217", "lang": "Tamil", "img": "x"}]

    def screens(session, slug, code):
        calls["screens"].append(slug)
        if calls["screens_error"]:
            raise calls["screens_error"]
        return {f"V-{slug}": {"LUXON LED"}}

    monkeypatch.setattr(bc, "venues_for", venues)
    monkeypatch.setattr(bc, "movies_for", movies)
    monkeypatch.setattr(bc, "screens_from", screens)
    return calls


def saved(name):
    return json.loads((bc.ROOT / name).read_text())


def test_our_cities_every_day_and_the_rest_in_turn():
    day, seen = date(2026, 12, 15), set()
    for i in range(4):
        cities = bc.screen_cities(day + timedelta(days=i))
        assert cities[:2] == ["chennai", "coimbatore"] and len(cities) == 4
        seen |= set(cities)
    assert seen == set(bc.CITIES)                     # every city at least every 4 days


def test_screens_are_read_only_for_todays_cities(site):
    bc.main()
    assert site["screens"] == bc.screen_cities(date.today())
    assert len(site["venues"]) == len(bc.CITIES)


def test_rate_limit_stops_the_optional_part_but_lists_are_saved(site):
    site["screens_error"] = bc.RateLimited("HTTP 429")
    bc.main()
    assert len(site["screens"]) == bc.RATE_LIMIT_STOP
    assert saved("movies.json")["movies"][0]["seen"] == date.today().isoformat()
    assert len(saved("venues.json")["cities"]) == len(bc.CITIES)


def test_lists_are_already_saved_when_the_optional_part_dies(site):
    site["screens_error"] = KeyboardInterrupt()       # like the job being killed by its time limit
    with pytest.raises(KeyboardInterrupt):
        bc.main()
    assert saved("movies.json")["movies"] and saved("venues.json")["cities"]


def test_known_screen_names_are_kept(site):
    old = [{"slug": s, "name": s, "venues": [{"c": f"V-{s}", "n": s, "f": [], "s": ["EPIQ"]}]} for s in bc.CITIES]
    (bc.ROOT / "venues.json").write_text(json.dumps({"generated": "2026-12-01", "cities": old}))
    bc.main()
    names = {c["slug"]: c["venues"][0]["s"] for c in saved("venues.json")["cities"]}
    assert names["coimbatore"] == ["EPIQ", "LUXON LED"]
    assert all("EPIQ" in n for n in names.values())   # also for cities not read today


def test_no_movies_at_all_fails_the_run_and_keeps_the_old_list(site):
    (bc.ROOT / "movies.json").write_text(json.dumps({"generated": "2026-12-12", "movies": [{"c": "ET9", "t": "Old", "seen": "2026-12-12"}]}))
    site["fail_movies"] = True
    with pytest.raises(SystemExit) as e:
        bc.main()
    assert e.value.code not in (0, None)
    assert saved("movies.json")["movies"][0]["c"] == "ET9"


class Session:
    def __init__(self, *codes):
        self.codes, self.n = list(codes), 0

    def get(self, *a, **k):
        code = self.codes[min(self.n, len(self.codes) - 1)]
        self.n += 1
        return type("R", (), {"status_code": code, "json": lambda self: {"ok": 1}})()


def test_optional_request_gives_up_at_the_first_429(monkeypatch):
    monkeypatch.setattr(bc.time, "sleep", lambda s: None)
    s = Session(429)
    with pytest.raises(bc.RateLimited):
        bc.get_json(s, "u", {}, {})
    assert s.n == 1


def test_essential_request_waits_and_retries_after_a_429(monkeypatch):
    waits = []
    monkeypatch.setattr(bc.time, "sleep", waits.append)
    assert bc.get_json(Session(429, 200), "u", {}, {}, patient=True) == {"ok": 1}
    assert max(waits) >= 20


def test_both_our_cities_get_a_share_before_the_limit(site, monkeypatch):
    monkeypatch.setattr(bc, "movies_for", lambda session, slug, upcoming: [] if upcoming else [
        {"c": f"ET{i:08d}", "s": "m", "t": f"M{i}", "rel": "20261217", "lang": "", "img": "x"} for i in range(28)])
    real = bc.screens_from

    def limited(session, slug, code):                 # BookMyShow allows 8 of these, then blocks
        if len(site["screens"]) >= 8:
            site["screens"].append("blocked")
            raise bc.RateLimited("HTTP 429")
        return real(session, slug, code)
    monkeypatch.setattr(bc, "screens_from", limited)
    bc.main()
    assert site["screens"].count("chennai") == 2 and site["screens"].count("coimbatore") == 2
    assert site["screens"].count("blocked") == 1      # stop at once, don't keep knocking
