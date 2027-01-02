"""30-second song previews from Apple's iTunes Search API, analyzed like catalog songs.

Lets you judge a song you don't own (BPM, meter, feel, key) from Apple's public
preview clip, without buying it first. Spotify stopped serving previews (and audio
features) to new and development-mode apps in November 2024; iTunes still serves
them with no key.

Only numbers are kept: the clip is downloaded to a temp file, decoded with the
bundled ffmpeg, run through music_catalog.analyze_audio, and deleted. A 30 s clip
is enough for BPM, meter, feel and key, but not tempo drift (which needs 64+ beats).
Lookups and analyses are cached in music_catalog/previews.json. Apple asks Search
API users to stay around 20 calls a minute, so uncached searches are spaced
SEARCH_DELAY_S apart.

CLI: uv run python song_previews.py "Title" "Artist"
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

import music_catalog as mc

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
USER_AGENT = "copperknob-utils (personal use)"
SEARCH_DELAY_S = 3.1
CACHE_PATH = mc.CATALOG_DIR / "previews.json"
PREVIEW_ANALYSIS_VERSION = 2  # 2: keep the raw rhythm measurements (onset_profile, meter_scores)
# Words that mark a cover, karaoke or alternate version rather than the original recording.
NOT_ORIGINAL = re.compile(r"karaoke|tribute|made famous|originally performed|in the style of|cover|"
                          r"instrumental|backing track|sound-?alike|workout|remix|live\b|acoustic|"
                          r"re-?recorded|sped up|slowed|8-bit|lullaby", re.I)
KEEP_FIELDS = ("bpm", "beat_count", "first_beat_s", "tempo_variation", "key", "key_confidence",
               "meter", "meter_confidence", "feel", "swing_8th", "swing_16th", "rms_db",
               "onset_profile", "meter_scores")  # ~100 numbers: beat-phase accents, bar grouping

_last_search = 0.0


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("$", "s")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def clean_title(t: str) -> str:
    """Drop bracketed parts: 'Whoomp! (There It Is)' -> 'Whoomp!', 'Song (feat. X)' -> 'Song'."""
    return re.sub(r"\s*[\(\[].*?[\)\]]", "", t or "").strip() or (t or "")


def main_artist(a: str) -> str:
    """'X Featuring Y', 'X & Y', 'X With Y', 'X (Featuring Y)' -> normalized X, without a leading 'the'."""
    a = re.sub(r"\s*\(.*?\)", "", a or "")
    a = re.split(r"\s+(?:featuring|feat\.?|ft\.?|with|x|duet with|a duet with)\s+|\s*[,&/]\s*", a, flags=re.I)[0]
    return norm(re.sub(r"^the\s+", "", a, flags=re.I))


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s)


def _artist_ok(want: str, got: str) -> bool:
    w, g = _squash(main_artist(want)), _squash(norm(got))
    if not w or not g:
        return False
    return w in g or (g in w and len(g) > 4) or SequenceMatcher(None, w, g[:len(w) + 3]).ratio() >= 0.85


def _load_cache() -> dict:
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_cache(cache: dict) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, indent=0), encoding="utf-8")
    tmp.replace(CACHE_PATH)


def cache_key(title: str, artist: str) -> str:
    return f"{norm(clean_title(title))}|{main_artist(artist)}"


def _itunes_get(url: str, params: dict) -> list[dict]:
    """Search and Lookup share Apple's rate guidance, so they share one throttle."""
    import requests

    global _last_search
    wait = SEARCH_DELAY_S - (time.time() - _last_search)
    if wait > 0:
        time.sleep(wait)
    _last_search = time.time()
    resp = requests.get(url, timeout=20, headers={"User-Agent": USER_AGENT}, params=params)
    resp.raise_for_status()
    return resp.json().get("results", [])


def _search(term: str, attribute: str = "") -> list[dict]:
    return _itunes_get(ITUNES_SEARCH_URL, {"term": term, "media": "music", "entity": "song",
                                           "limit": 50 if attribute else 25, "country": "US",
                                           **({"attribute": attribute} if attribute else {})})


def track_id_from(itunes_url: str) -> int | None:
    """An iTunes/Apple Music song link ('...album/id422304289?i=422304322...') -> its track id."""
    m = re.search(r"[?&]i=(\d+)", itunes_url or "")
    return int(m.group(1)) if m else None


def _track_info(r: dict) -> dict:
    return {"track_id": r.get("trackId"), "title": r.get("trackName", ""), "artist": r.get("artistName", ""),
            "album": r.get("collectionName", ""), "year": (r.get("releaseDate") or "")[:4],
            "preview_url": r["previewUrl"], "store_url": r.get("trackViewUrl", "")}


def lookup_track(track_id: int) -> dict | None:
    """The exact iTunes track for a known track id (e.g. from a music4dance export), or None."""
    for r in _itunes_get(ITUNES_LOOKUP_URL, {"id": track_id, "country": "US"}):
        if r.get("kind") == "song" and r.get("previewUrl"):
            return _track_info(r)
    return None


def pick_track(results: list[dict], title: str, artist: str) -> dict | None:
    """The result most likely to be the original recording of title by artist."""
    want_titles = {norm(clean_title(part)) for part in title.split("/")} | {norm(clean_title(title))}
    best, best_score = None, -1e9
    for r in results:
        if not r.get("previewUrl") or r.get("kind") != "song":
            continue
        name = r.get("trackName", "")
        if norm(clean_title(name)) not in want_titles or not _artist_ok(artist, r.get("artistName", "")):
            continue
        score = 0.0
        if NOT_ORIGINAL.search(name) or NOT_ORIGINAL.search(r.get("collectionName", "")):
            score -= 10
        if _squash(main_artist(artist)) == _squash(main_artist(r.get("artistName", ""))):
            score += 2
        score -= 0.02 * int((r.get("releaseDate") or "9999")[:4])  # earlier release: more likely the original
        if score > best_score:
            best, best_score = r, score
    return best


def lookup(title: str, artist: str) -> dict | None:
    """iTunes track for a song: {track_id, title, artist, album, year, preview_url, store_url}, or None."""
    first = clean_title(title.split('/')[0])
    r = pick_track(_search(f"{first} {main_artist(artist)}"), title, artist)
    if r is None:  # Apple's combined search sometimes buries the original; try the title alone
        r = pick_track(_search(first, attribute="songTerm"), title, artist)
    return _track_info(r) if r is not None else None


def analyze_preview(preview_url: str) -> dict:
    """Download a preview clip, analyze it with music_catalog, delete it; return the numbers."""
    import requests
    import tempo_ramp

    resp = requests.get(preview_url, timeout=30, headers={"User-Agent": USER_AGENT})
    resp.raise_for_status()
    with tempfile.TemporaryDirectory() as tmp:
        clip, wav = Path(tmp) / "preview.m4a", Path(tmp) / "preview.wav"
        clip.write_bytes(resp.content)
        cmd = [tempo_ramp.ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(clip),
               "-ac", "1", "-ar", str(mc.ANALYSIS_SR), str(wav)]
        done = subprocess.run(cmd, capture_output=True, text=True)
        if done.returncode != 0:
            raise RuntimeError(f"ffmpeg could not decode the preview: {done.stderr.strip()[:300]}")
        record = mc.add_derived(mc.analyze_audio(wav))
    return {k: record.get(k) for k in KEEP_FIELDS}


def preview_features(title: str, artist: str, refresh: bool = False, track_id: int | None = None) -> dict:
    """Look a song up on iTunes and analyze its preview, cached. With track_id, use that
    exact recording (falling back to a title/artist search if the id no longer resolves).

    Returns {"status": "found", "track": {...}, "features": {...}} or
    {"status": "not found"} or {"status": "error", "error": "..."}."""
    key = cache_key(title, artist)
    cache = _load_cache()
    hit = cache.get(key)
    if hit and not refresh and hit.get("version") == PREVIEW_ANALYSIS_VERSION and hit["status"] != "error":
        return hit
    try:
        track = (lookup_track(track_id) if track_id else None) or lookup(title, artist)
        if track is None:
            entry = {"status": "not found"}
        else:
            entry = {"status": "found", "track": track, "features": analyze_preview(track["preview_url"])}
    except Exception as e:  # noqa: BLE001 - network or decode trouble; cache nothing lasting
        entry = {"status": "error", "error": str(e)[:300]}
    entry.update({"version": PREVIEW_ANALYSIS_VERSION, "title": title, "artist": artist, "checked": int(time.time())})
    cache = _load_cache()  # re-read: another caller may have written meanwhile
    cache[key] = entry
    _save_cache(cache)
    return entry


def cached(title: str, artist: str) -> dict | None:
    return _load_cache().get(cache_key(title, artist))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    print(json.dumps(preview_features(sys.argv[1], sys.argv[2], refresh=True), indent=1))
