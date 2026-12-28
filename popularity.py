"""How well known each catalog song is, plus the user's own priority ratings.

Two outside signals, combined into a 0–1 `familiarity` score:
  * Billboard Hot 100 history (every weekly chart since 1958, from the public
    mhollingshead/billboard-hot-100 dataset): peak position and weeks on chart,
    weighted toward ERA_YEARS, the years the user's (Gen X) cohort grew up with.
  * Last.fm listener counts (track.getInfo), which also cover album tracks that
    never charted. Needs a free API key in the LASTFM_API_KEY environment
    variable or in `lastfm_api_key.txt` in the repo root (gitignored).

The score is derived on load from the stored raw data, so its weights can be
changed without fetching again.

Ratings are the user's own priority tiers, set on the "rate songs" page:
    1  everyone knows it        2  my favorite deep track
    3  I know it                4  don't remember it         skip  not for dancing

Files (under music_catalog/, gitignored):
    billboard_hot100.json      the raw dataset (downloaded once, ~45 MB)
    billboard_index.json       per-song peak/weeks/first year, built from it
    popularity.json            catalog path -> {billboard, lastfm, checked}
    popularity_status.json     batch progress
    ratings.json               catalog path -> {tier, rated}

CLI (run from the repo root):
    uv run python popularity.py               # songs not checked yet
    uv run python popularity.py --limit 20
    uv run python popularity.py --refresh-billboard   # re-download the charts first
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import time
from collections import defaultdict
from pathlib import Path

import m4d_lookup as m4d
import music_catalog as mc

BILLBOARD_URL = "https://raw.githubusercontent.com/mhollingshead/billboard-hot-100/main/all.json"
LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"
LASTFM_KEY_FILE = Path("lastfm_api_key.txt")
USER_AGENT = "copperknob-utils music catalog (personal use)"
LASTFM_DELAY_S = 0.25  # Last.fm asks for no more than ~5 requests a second

ERA_YEARS = (1975, 1995)   # full weight for songs that first charted in these years
ERA_FALLOFF_YEARS = 15     # weight falls linearly to ERA_MIN_WEIGHT this far outside
ERA_MIN_WEIGHT = 0.5
LASTFM_LOW, LASTFM_HIGH = 10_000, 3_000_000  # listeners mapped to 0 and 1 (log scale)

BILLBOARD_RAW = mc.CATALOG_DIR / "billboard_hot100.json"
BILLBOARD_INDEX = mc.CATALOG_DIR / "billboard_index.json"
POPULARITY_PATH = mc.CATALOG_DIR / "popularity.json"
STATUS_PATH = mc.CATALOG_DIR / "popularity_status.json"
RATINGS_PATH = mc.CATALOG_DIR / "ratings.json"

TIERS = {
    1: "Everyone knows it",
    2: "My favorite deep track",
    3: "I know it",
    4: "Don't remember it",
    "skip": "Not for dancing",
}

_write_json = m4d._write_json


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _norm_artist(name: str) -> str:
    return m4d._plain(re.sub(r"^the\s+", "", name.lower()))


# ─── Billboard ──────────────────────────────────────────────────────────────

def billboard_index(refresh: bool = False) -> dict[str, list[dict]]:
    """normalized title -> chart runs [{title, artist, peak, weeks, first}] (built once, cached)."""
    if not refresh and BILLBOARD_INDEX.exists():
        return _read_json(BILLBOARD_INDEX, {})
    if refresh or not BILLBOARD_RAW.exists():
        import requests

        print("Downloading Billboard Hot 100 history…", flush=True)
        resp = requests.get(BILLBOARD_URL, timeout=120, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        BILLBOARD_RAW.parent.mkdir(parents=True, exist_ok=True)
        BILLBOARD_RAW.write_bytes(resp.content)
    charts = json.loads(BILLBOARD_RAW.read_text(encoding="utf-8"))
    runs: dict[tuple[str, str], dict] = {}
    for chart in charts:
        for row in chart["data"]:
            key = (row["song"], row["artist"])
            run = runs.setdefault(key, {"title": row["song"], "artist": row["artist"], "peak": 101,
                                        "weeks": 0, "first": chart["date"]})
            run["peak"] = min(run["peak"], int(row["this_week"]))
            run["weeks"] += 1
            run["first"] = min(run["first"], chart["date"])
    index: dict[str, list[dict]] = defaultdict(list)
    for run in runs.values():
        index[m4d.norm_title(run["title"])].append(run)
    _write_json(BILLBOARD_INDEX, index)
    return index


def billboard_match(record: dict, index: dict) -> dict | None:
    """Best Hot 100 run for this song: same normalized title, overlapping artist."""
    runs = index.get(m4d.norm_title(record.get("title") or ""), [])
    if not runs:
        return None
    names = [_norm_artist(a) for a in m4d.artist_candidates(record)]
    names = [n for n in names if len(n) >= 3]
    hits = []
    for run in runs:
        chart_artist = _norm_artist(run["artist"])
        if any(n in chart_artist or chart_artist in n for n in names):
            hits.append(run)
    return min(hits, key=lambda r: r["peak"]) if hits else None


# ─── Last.fm ────────────────────────────────────────────────────────────────

def lastfm_key() -> str:
    key = os.environ.get("LASTFM_API_KEY", "").strip()
    if not key and LASTFM_KEY_FILE.exists():
        key = LASTFM_KEY_FILE.read_text(encoding="utf-8").strip()
    return key


_last_request = 0.0


def lastfm_info(record: dict, key: str) -> dict | None:
    """Listeners and play count for the first artist name Last.fm recognizes. None if unknown."""
    import requests

    global _last_request
    title = record.get("title") or ""
    for artist in m4d.artist_candidates(record)[:3]:
        wait = LASTFM_DELAY_S - (time.time() - _last_request)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = requests.get(LASTFM_URL, timeout=20, headers={"User-Agent": USER_AGENT}, params={
                "method": "track.getInfo", "api_key": key, "artist": artist, "track": title,
                "autocorrect": 1, "format": "json"})
        finally:
            _last_request = time.time()
        data = resp.json()
        if "error" in data:
            if data["error"] in (10, 26, 29):  # bad key, suspended key, rate limit
                raise RuntimeError(f"Last.fm: {data.get('message')}")
            continue
        track = data.get("track") or {}
        listeners = int(track.get("listeners") or 0)
        if listeners:
            return {"listeners": listeners, "playcount": int(track.get("playcount") or 0),
                    "name": track.get("name", ""), "artist": (track.get("artist") or {}).get("name", ""),
                    "url": track.get("url", ""),
                    "tags": [t["name"] for t in ((track.get("toptags") or {}).get("tag") or [])][:5]}
    return None


# ─── scores ─────────────────────────────────────────────────────────────────

def era_weight(year: int) -> float:
    lo, hi = ERA_YEARS
    outside = max(lo - year, year - hi, 0)
    return max(ERA_MIN_WEIGHT, 1 - (1 - ERA_MIN_WEIGHT) * outside / ERA_FALLOFF_YEARS)


def billboard_score(bb: dict | None) -> float:
    """0–1 from peak (a #1 hit scores 1, #100 almost 0), weeks on chart and era."""
    if not bb:
        return 0.0
    peak = (101 - bb["peak"]) / 100
    weeks = min(bb["weeks"], 20) / 20
    return round(era_weight(int(bb["first"][:4])) * (0.7 * peak + 0.3 * weeks), 3)


def lastfm_score(lf: dict | None) -> float:
    if not lf or not lf.get("listeners"):
        return 0.0
    lo, hi = math.log10(LASTFM_LOW), math.log10(LASTFM_HIGH)
    return round(min(1.0, max(0.0, (math.log10(lf["listeners"]) - lo) / (hi - lo))), 3)


def familiarity(entry: dict | None) -> float | None:
    """Whichever signal is stronger, nudged up when both agree. None if never checked."""
    if not entry:
        return None
    b, l = billboard_score(entry.get("billboard")), lastfm_score(entry.get("lastfm"))
    return round(min(1.0, max(b, l) + 0.2 * min(b, l)), 3)


def load_popularity() -> dict[str, dict]:
    return _read_json(POPULARITY_PATH, {})


# ─── ratings ────────────────────────────────────────────────────────────────

def load_ratings() -> dict[str, dict]:
    return _read_json(RATINGS_PATH, {})


def set_rating(path: str, tier: int | str | None) -> None:
    """Save (or with tier=None, clear) the user's tier for one song."""
    ratings = load_ratings()
    if tier is None:
        ratings.pop(path, None)
    else:
        ratings[path] = {"tier": tier, "rated": time.time()}
    _write_json(RATINGS_PATH, ratings)


# ─── batch ──────────────────────────────────────────────────────────────────

def write_status(**fields) -> None:
    _write_json(STATUS_PATH, fields)


def read_status() -> dict:
    return _read_json(STATUS_PATH, {})


def run(limit: int | None = None, refresh_billboard: bool = False) -> None:
    started = time.time()
    write_status(state="running", pid=os.getpid(), started=started, updated=time.time(),
                 total=0, done=0, current="loading Billboard charts…")
    index = billboard_index(refresh=refresh_billboard)
    key = lastfm_key()
    if not key:
        print("No Last.fm API key (LASTFM_API_KEY or lastfm_api_key.txt): Billboard only.", flush=True)
    pop = load_popularity()
    records = [r for r in mc.load_all_records() if Path(r["path"]).exists()]
    # Billboard is local and fast: refresh it for every song. Last.fm only where missing.
    todo = [r for r in records if key and "lastfm" not in pop.get(r["path"], {})]
    if limit:
        todo = todo[:limit]
    for r in records:
        entry = pop.setdefault(r["path"], {})
        entry["billboard"] = billboard_match(r, index)
        entry.setdefault("checked", time.time())
    _write_json(POPULARITY_PATH, pop)
    charted = sum(1 for r in records if pop[r["path"]]["billboard"])
    print(f"{len(records)} songs; {charted} on the Billboard Hot 100. Last.fm lookups: {len(todo)}.", flush=True)

    done = 0
    for r in todo:
        label = f"{r.get('artist')} — {r.get('title')}"
        write_status(state="running", pid=os.getpid(), started=started, updated=time.time(),
                     total=len(todo), done=done, current=label)
        try:
            pop[r["path"]]["lastfm"] = lastfm_info(r, key)
        except RuntimeError as e:  # bad key or rate limited: stop, keep what we have
            print(f"Stopping: {e}", flush=True)
            break
        except Exception as e:  # noqa: BLE001 - network hiccup: try again next run
            print(f"{label}: {e}", flush=True)
        pop[r["path"]]["checked"] = time.time()
        done += 1
        if done % 25 == 0:
            _write_json(POPULARITY_PATH, pop)
        lf = pop[r["path"]].get("lastfm")
        print(f"[{done}/{len(todo)}] {label}: {lf['listeners']:,} listeners" if lf else
              f"[{done}/{len(todo)}] {label}: not on Last.fm", flush=True)
    _write_json(POPULARITY_PATH, pop)
    write_status(state="finished", pid=os.getpid(), started=started, updated=time.time(),
                 total=len(todo), done=done, current="", charted=charted)
    print(f"Done in {(time.time() - started) / 60:.1f} min.", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, help="at most this many Last.fm lookups")
    ap.add_argument("--refresh-billboard", action="store_true", help="re-download the chart history")
    args = ap.parse_args()
    run(limit=args.limit, refresh_billboard=args.refresh_billboard)


if __name__ == "__main__":
    main()
