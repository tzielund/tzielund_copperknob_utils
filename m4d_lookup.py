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
    m4d_matches.json          catalog path -> match result (see lookup_record); manual
                              reviews from pages/m4d review.py add "review" (see set_review)

Lookups run from pages/m4d review.py, one artist at a time (or one song from the
catalog page). There is deliberately no whole-catalog batch run.
"""

from __future__ import annotations

import difflib
import hashlib
import json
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


def cached_artist_songs(artist: str) -> list[dict] | None:
    """The cached artist page's songs, without fetching. None if never fetched."""
    path = _artist_cache_path(artist)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))["songs"]
    except (OSError, ValueError, KeyError):
        return None


def artist_page_url(artist: str) -> str:
    return ARTIST_URL + quote(artist)


# ─── finding and buying new songs (pages/find new songs.py) ─────────────────
# music4dance's own buy buttons carry its Apple and Amazon affiliate tags, so a
# purchase through these links credits the site. Spotify links are listen-only.
ITUNES_AFFILIATE = "11lwtf"
AMAZON_TAG = "msc4dnc-20"
SEARCH_URL = "https://www.music4dance.net/song/filterSearch?filter="
_SONG_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def search_url(dance: str = "", tempo_min: int | None = None, tempo_max: int | None = None) -> str:
    """A music4dance song search for one dance code and tempo range, for the user to
    open in their own browser. (robots.txt keeps this tool itself out of search.)
    Filter cells: v2-action-dances-sort-text-purchase-user-tempoMin-tempoMax."""
    cells = ["v2", "Index", dance, "", "", "", "", str(tempo_min or ""), str(tempo_max or "")]
    return SEARCH_URL + quote("-".join(cells).rstrip("-"))


def song_id_from(text: str) -> str | None:
    """The music4dance song id in a pasted song link (or a bare id)."""
    m = _SONG_ID.search(text or "")
    return m.group(0).lower() if m else None


def song_details(song_id: str) -> dict | None:
    """One song page -> parse_song() fields plus its albums and store ids:
    albums: [{album, track, itunes_song, itunes_album, spotify_track}]. None if not found."""
    html = _get(DETAIL_URL + song_id)
    history = (_page_json(html, "model_") or {}).get("songHistory")
    if not history:
        return None
    song = parse_song(history)
    albums: dict[str, dict] = {}
    keys = {"IS": "itunes_song", "IA": "itunes_album", "SS": "spotify_track"}
    for p in history.get("properties", []):
        name, value = p.get("name") or "", p.get("value") or ""
        m = re.fullmatch(r"(Album|Track|Purchase):(\d+)(?::([A-Z]{2}))?", name)
        if not m:
            continue
        album = albums.setdefault(m.group(2), {})
        field = m.group(1).lower() if m.group(1) != "Purchase" else keys.get(m.group(3))
        if field:
            album[field] = value  # later edits win; an empty value clears
    song["albums"] = [a for a in albums.values() if a.get("album")]
    song["url"] = DETAIL_URL + song["id"]
    return song


def purchase_links(song: dict) -> list[tuple[str, str]]:
    """(label, url) buy/listen links for a song_details() result."""
    links = []
    itunes = next((a for a in song.get("albums", []) if a.get("itunes_song") and a.get("itunes_album")), None)
    if itunes:
        links.append(("Apple / iTunes",
                      f"https://itunes.apple.com/album/id{itunes['itunes_album']}?i={itunes['itunes_song']}"
                      f"&uo=4&at={ITUNES_AFFILIATE}"))
    query = f"{song.get('artist', '')} {song.get('title', '')}".strip()
    if query:
        links.append(("Amazon MP3", f"https://www.amazon.com/s?i=digital-music&k={quote(query)}&tag={AMAZON_TAG}"))
    spotify = next((a["spotify_track"] for a in song.get("albums", []) if a.get("spotify_track")), None)
    if spotify:
        links.append(("Spotify (listen)", f"https://open.spotify.com/track/{spotify}"))
    return links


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


def main_artist(record: dict) -> str:
    """The lead artist, without feat./with credits: groups songs the way music4dance's artist pages do."""
    raw = record.get("artist") or record.get("albumartist") or ""
    return _FEAT_ANY.split(raw)[0].strip(" )]") or raw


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
            result = song_result(song, artist, score)
            break
    if result["status"] != "found" and artist_known:
        result = {"status": "not_found"}
    result.update(artists_tried=tried, checked=time.time())
    return result


def song_result(song: dict, artist: str, score: float | None) -> dict:
    """A "found" match result for one music4dance song."""
    return {"status": "found", "m4d_id": song["id"], "url": DETAIL_URL + song["id"],
            "m4d_title": song["title"], "m4d_artist": song["artist"] or artist,
            "tempo": song["tempo"], "votes": song["votes"], "score": score}


def set_review(path: str, verdict: str | None, song: dict | None = None, artist: str = "") -> None:
    """Record a manual review of one song's match. Reviewed songs are skipped by batch lookups.
        "confirmed"  the automatic match is right
        "manual"     use `song` (from an artist page) instead
        "rejected"   the song isn't on music4dance; drop the automatic match
        None         clear the review (keeps the current match)
    """
    matches = load_matches()
    current = matches.get(path, {})
    kept = {k: current[k] for k in ("artists_tried", "checked") if k in current}
    if verdict == "manual" and song:
        result = {**song_result(song, artist, None), **kept}
    elif verdict == "rejected":
        # keep the automatic result so undoing the review can restore it
        result = {"status": "rejected", **kept, "rejected_id": current.get("m4d_id"),
                  "before_review": {k: v for k, v in current.items() if k not in ("review", "reviewed")}}
    elif verdict is None and current.get("before_review"):
        result = current["before_review"]
    else:
        result = {k: v for k, v in current.items() if k not in ("review", "reviewed")}
    if verdict:
        result.update(review=verdict, reviewed=time.time())
    matches[path] = result
    _write_json(MATCHES_PATH, matches)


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
