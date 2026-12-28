"""Look up music catalog songs on music4dance.net and record their dance-style votes.

music4dance's robots.txt asks automated clients to stay out of search
(/song/filterSearch) and the JSON API (/api/), but keeps artist and song pages
open. So this fetches one *artist* page (/song/artist?name=...) per catalog
artist, which lists that artist's songs with their dance votes, and matches
catalog titles against it locally. Requests are spaced REQUEST_DELAY_S apart and
artist pages are cached for ARTIST_CACHE_DAYS, so re-runs only fetch new artists.

Files (all under music_catalog/, gitignored):
    m4d_artists/{hash}.json   parsed artist page: songs, votes, tempo; empty list if unknown
    m4d_dances.json           dance code -> name (e.g. NC2 -> Night Club Two Step)
    m4d_matches.json          catalog path -> match result (see lookup_record)
    m4d_status.json           batch progress, polled by the catalog page

CLI (run from the repo root):
    uv run python m4d_lookup.py              # look up songs not checked yet
    uv run python m4d_lookup.py --limit 20   # just the first 20
    uv run python m4d_lookup.py --retry      # re-check songs previously not found
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import music_catalog as mc

ARTIST_URL = "https://www.music4dance.net/song/artist?name="
DETAIL_URL = "https://www.music4dance.net/song/details/"
USER_AGENT = "copperknob-utils music catalog lookup (personal use; follows robots.txt)"
REQUEST_DELAY_S = 2.0
ARTIST_CACHE_DAYS = 30
TITLE_MATCH_MIN = 0.88  # difflib ratio for a fuzzy title match

ARTIST_DIR = mc.CATALOG_DIR / "m4d_artists"
DANCES_PATH = mc.CATALOG_DIR / "m4d_dances.json"
MATCHES_PATH = mc.CATALOG_DIR / "m4d_matches.json"
STATUS_PATH = mc.CATALOG_DIR / "m4d_status.json"

_last_request = 0.0


# ─── fetching and parsing ───────────────────────────────────────────────────

def _get(url: str) -> str:
    """GET with a polite gap between requests."""
    import requests

    global _last_request
    wait = REQUEST_DELAY_S - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    try:
        resp = requests.get(url, timeout=20, headers={"User-Agent": USER_AGENT})
    finally:
        _last_request = time.time()
    resp.raise_for_status()
    return resp.text


def _page_json(html: str, var: str) -> dict | None:
    """Decode the JSON object assigned to `var <var> = {...}` in a page script."""
    i = html.find(f"var {var}")
    if i < 0:
        return None
    j = html.find("{", i)
    try:
        obj, _ = json.JSONDecoder().raw_decode(html[j:])
        return obj
    except ValueError:
        return None


def parse_song(history: dict) -> dict:
    """One music4dance song history -> title, artist, tempo and net votes per dance code.

    A history is the song's edit log, so a property can appear many times: the
    last Title/Artist/Tempo wins and DanceRating deltas (e.g. "ECS+1") add up.
    """
    song = {"id": history.get("id", ""), "title": "", "artist": "", "tempo": None, "votes": {}}
    for p in history.get("properties", []):
        name, value = p.get("name"), p.get("value") or ""
        if name == "Title":
            song["title"] = value
        elif name == "Artist":
            song["artist"] = value
        elif name == "Tempo":
            try:
                song["tempo"] = round(float(value), 1)
            except ValueError:
                pass
        elif name == "DanceRating":
            m = re.fullmatch(r"([A-Z0-9]+)([+-]\d+)", value)
            if m:
                song["votes"][m.group(1)] = song["votes"].get(m.group(1), 0) + int(m.group(2))
    song["votes"] = {k: v for k, v in sorted(song["votes"].items(), key=lambda kv: -kv[1]) if v > 0}
    return song


def _artist_cache_path(artist: str) -> Path:
    return ARTIST_DIR / f"{hashlib.sha1(artist.lower().encode('utf-8')).hexdigest()}.json"


def artist_songs(artist: str, refresh: bool = False) -> list[dict]:
    """Songs on music4dance for this exact artist name (cached). [] if none."""
    path = _artist_cache_path(artist)
    if not refresh and path.exists():
        cached = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - cached["fetched"] < ARTIST_CACHE_DAYS * 86400:
            return cached["songs"]
    html = _get(ARTIST_URL + quote(artist))
    model = _page_json(html, "model_") or {}
    songs = [parse_song(h) for h in model.get("histories", [])]
    if not DANCES_PATH.exists():
        db = _page_json(html, "danceDatabaseJson") or {}
        names = {d["id"]: d["name"] for d in db.get("dances", [])}
        if names:
            _write_json(DANCES_PATH, names)
    _write_json(path, {"artist": artist, "fetched": time.time(), "songs": songs})
    return songs


def dance_names() -> dict[str, str]:
    try:
        return json.loads(DANCES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ─── matching ───────────────────────────────────────────────────────────────

def norm_title(title: str) -> str:
    """Lowercase, drop (…)/[…] parts, " - 2005 Remaster" style suffixes, feat. credits, punctuation."""
    t = title.lower()
    t = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", t)
    t = re.sub(r"\s+-\s+.*$", "", t)
    t = re.sub(r"\s+(feat\.?|ft\.?|featuring)\s+.*$", "", t)
    t = t.replace("&", " and ")
    t = re.sub(r"[^\w\s]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _plain(title: str) -> str:
    """Like norm_title but keeps parenthesized words, for titles like 'Gimme! (A Man After Midnight)'."""
    t = title.lower().replace("&", " and ")
    t = re.sub(r"[^\w\s]", "", t)
    return re.sub(r"\s+", " ", t).strip()


_FEAT_ANY = re.compile(r"\s*[\(\[]?\s*\b(?:feat\.?|ft\.?|featuring|with)\s+", re.I)
_ARTIST_SPLIT = re.compile(r"\s*(?:;|,|&|\bx\b|\band\b|\bvs\.?)\s*", re.I)


def artist_candidates(record: dict) -> list[str]:
    """Artist names to try, most specific first: as tagged, then each credited
    artist separately (main, featured, '&' partners), then the album artist.
    'Mark Ronson feat. Bruno Mars' -> Mark Ronson feat. Bruno Mars, Mark Ronson, Bruno Mars."""
    out: list[str] = []
    for raw in (record.get("artist") or "", record.get("albumartist") or ""):
        names = [raw]
        for part in _FEAT_ANY.split(raw):
            part = part.strip(" )]")
            names.append(part)
            names.extend(_ARTIST_SPLIT.split(part))
        for name in names:
            name = name.strip(" )]")
            if name and name.lower() not in ("various artists", "various") \
                    and name.lower() not in (o.lower() for o in out):
                out.append(name)
    return out


def _the_toggled(name: str) -> str:
    return name[4:] if name.lower().startswith("the ") else f"The {name}"


def best_match(title: str, songs: list[dict]) -> tuple[dict | None, float]:
    keys = (norm_title(title), _plain(title))
    best, best_score = None, 0.0
    for s in songs:
        cand = (norm_title(s["title"]), _plain(s["title"]))
        if any(a and a == b for a in keys for b in cand):
            return s, 1.0
        score = max(difflib.SequenceMatcher(None, a, b).ratio() for a in keys for b in cand)
        if score > best_score:
            best, best_score = s, score
    return (best, round(best_score, 3)) if best_score >= TITLE_MATCH_MIN else (None, round(best_score, 3))


def lookup_record(record: dict, refresh: bool = False) -> dict:
    """Find one catalog song on music4dance. Returns a match result:
        status    "found", "not_found" (artist known, title not), "no_artist"
        m4d_id, url, m4d_title, m4d_artist, tempo, votes {code: net votes}, score
        artists_tried, checked (timestamp)
    """
    title = record.get("title") or Path(record["path"]).stem
    tried, artist_known = [], False
    result: dict = {"status": "no_artist"}
    for artist in artist_candidates(record):
        tried.append(artist)
        songs = artist_songs(artist, refresh=refresh)
        if not songs:  # only when the name is unknown, try it with/without "The"
            artist = _the_toggled(artist)
            tried.append(artist)
            songs = artist_songs(artist, refresh=refresh)
        if not songs:
            continue
        artist_known = True
        song, score = best_match(title, songs)
        if song:
            result = {"status": "found", "m4d_id": song["id"], "url": DETAIL_URL + song["id"],
                      "m4d_title": song["title"], "m4d_artist": song["artist"] or artist,
                      "tempo": song["tempo"], "votes": song["votes"], "score": score}
            break
    if result["status"] != "found" and artist_known:
        result = {"status": "not_found"}
    result.update(artists_tried=tried, checked=time.time())
    return result


# ─── storage ────────────────────────────────────────────────────────────────

def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    tmp.replace(path)


def load_matches() -> dict[str, dict]:
    try:
        return json.loads(MATCHES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_match(path: str, result: dict) -> None:
    """Merge one result into m4d_matches.json (re-read first so concurrent page lookups aren't lost)."""
    matches = load_matches()
    matches[path] = result
    _write_json(MATCHES_PATH, matches)


def styles_text(votes: dict, names: dict | None = None, limit: int = 4) -> str:
    """{'WCS': 12, 'NC2': 4} -> 'West Coast Swing 12 · Night Club Two Step 4'."""
    names = names if names is not None else dance_names()
    return " · ".join(f"{names.get(k, k)} {v}" for k, v in list(votes.items())[:limit])


def write_status(**fields) -> None:
    _write_json(STATUS_PATH, fields)


def read_status() -> dict:
    try:
        return json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ─── batch ──────────────────────────────────────────────────────────────────

def run(limit: int | None = None, retry: bool = False) -> None:
    started = time.time()
    matches = load_matches()
    records = [r for r in mc.load_all_records()
               if Path(r["path"]).exists() and (r.get("artist") or r.get("albumartist"))]
    todo = [r for r in records
            if r["path"] not in matches or (retry and matches[r["path"]]["status"] != "found")]
    # Group by artist so each artist page is fetched once, back to back.
    todo.sort(key=lambda r: (str(r.get("artist", "")).lower(), str(r.get("title", "")).lower()))
    if limit:
        todo = todo[:limit]
    found = done = 0
    print(f"{len(records)} catalog songs; looking up {len(todo)}.", flush=True)

    def status(state: str, current: str = "") -> None:
        write_status(state=state, pid=os.getpid(), started=started, updated=time.time(),
                     total=len(todo), done=done, found=found, current=current)

    status("running")
    for r in todo:
        label = f"{r.get('artist')} — {r.get('title')}"
        status("running", label)
        try:
            result = lookup_record(r)
        except Exception as e:  # noqa: BLE001 - network hiccup: record and move on
            result = {"status": "error", "error": str(e), "checked": time.time()}
        save_match(r["path"], result)
        done += 1
        found += result["status"] == "found"
        votes = styles_text(result.get("votes", {})) if result["status"] == "found" else ""
        print(f"[{done}/{len(todo)}] {label}: {result['status']} {votes}", flush=True)
    status("finished")
    print(f"Done in {(time.time() - started) / 60:.1f} min; {found} of {done} found.", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, help="look up at most this many songs")
    ap.add_argument("--retry", action="store_true", help="re-check songs not found before")
    args = ap.parse_args()
    run(limit=args.limit, retry=args.retry)


if __name__ == "__main__":
    main()
